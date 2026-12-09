"""Запуск автоматизованих тестів із контролем ізоляції та формуванням JSON-звіту.

GuardedTestRunner розширює стандартний DiscoverRunner Django:
- створює тимчасову MEDIA_ROOT та видаляє її після завершення тестування;
- перевіряє відмінність назв тестової та робочої БД до створення тестової БД;
- блокує зовнішні мережеві з'єднання через socket.socket.connect і socket.create_connection,
  дозволяючи лише локальні з'єднання;
- порівнює кількість записів 11 основних таблиць робочої БД та перелік файлів media
  (шлях, розмір, час зміни) до та після тестування;
- повертає ненульовий код завершення в разі порушення або неможливості перевірки ізоляції.

Обмеження: блокування мережі не охоплює нативний код бібліотек, окремі процеси та UDP.
Додатковий захист забезпечують автономний режим Hugging Face та порожній ключ Gemini.
Збіг лічильників записів і характеристик файлів не гарантує незмінності їхнього вмісту.

За наявності SHAFOLAD_TEST_REPORT формується JSON-звіт зі статусами й тривалістю тестів,
помилками підготовки, результатами subTest, причинами пропусків та результатом контролю ізоляції.
Паралельний запуск (--parallel) не підтримується.
"""
import json
import os
import shutil
import socket
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.db import connections
from django.test.runner import DiscoverRunner
from django.test.utils import override_settings

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
TEST_MEDIA_PREFIX = "shafolad-test-media-"
WORK_DB_TABLES = ("accounts_user", "wardrobe_item", "outfits_itemembedding", "outfits_wearrecord",
                  "outfits_outfitrating", "capsules_capsule", "capsules_capsulerating", "planner_plannerevent",
                  "planner_plannedoutfit", "outfit_genai_generatedoutfitimage", "administration_systemevent")

ATTEMPTS = []
_orig_connect = socket.socket.connect
_orig_create_connection = socket.create_connection


def _check(address):
    host = address[0] if isinstance(address, tuple) else str(address)
    if host not in LOCAL_HOSTS:
        ATTEMPTS.append(str(address))
        raise OSError(f"Зовнішнє з'єднання заблоковано під час тестів: {address}")


def _guarded_connect(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        _check(address)
    return _orig_connect(sock, address)


def _guarded_create_connection(address, *args, **kwargs):
    _check(address)
    return _orig_create_connection(address, *args, **kwargs)


def media_state(root):
    """Відсортований перелік (відносний шлях, розмір, час зміни) файлів папки або None, якщо її немає.
    Вміст файлів і контрольні суми не порівнюються."""
    root = Path(root)
    if not root.exists():
        return None
    return sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
                  for p in root.rglob("*") if p.is_file())


def work_db_counts():
    """{таблиця: кількість записів} робочої БД; None замість числа - таблицю не вдалося прочитати."""
    counts = {}
    with connections["default"].cursor() as cursor:
        for table in WORK_DB_TABLES:
            try:
                cursor.execute(f"SELECT count(*) FROM {table}")
                counts[table] = cursor.fetchone()[0]
            except Exception:  # noqa: BLE001
                counts[table] = None
    return counts


class RecordingResult(unittest.TextTestResult):
    """Розширення TextTestResult для збереження статусу та тривалості кожного тесту.

        Статус із нижчим пріоритетом (RANK) не замінює статус із вищим.
        Подробиці накопичуються для прийнятих результатів.
        Тривалість вимірюється від startTest до stopTest.

        Помилки setUpClass і setUpModule реєструються окремо (_ErrorHolder).
        Невдалий subTest визначає статус тесту як failure або error, подробиці зберігаються в detail.
        """
    RANK = {"success": 0, "skipped": 1, "expected_failure": 1, "unexpected_success": 2, "failure": 3, "error": 4}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = {}
        self._started = {}

    def _record(self, test, status, detail=""):
        test_id = test.id()
        old = self.records.get(test_id)
        if old is not None and self.RANK[status] < self.RANK[old["status"]]:
            return
        details = (old["details"] if old else []) + ([detail[:2000]] if detail else [])
        self.records[test_id] = {"id": test_id, "status": status, "details": details,
                                 "duration_s": old["duration_s"] if old else None}

    def startTest(self, test):
        self._started[test.id()] = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        started = self._started.pop(test.id(), None)
        if started is not None and test.id() in self.records:
            self.records[test.id()]["duration_s"] = round(time.perf_counter() - started, 3)

    def addSuccess(self, test):
        super().addSuccess(test)
        self._record(test, "success")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._record(test, "failure", self._exc_info_to_string(err, test))

    def addError(self, test, err):
        super().addError(test, err)
        self._record(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._record(test, "skipped", reason)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._record(test, "expected_failure")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._record(test, "unexpected_success")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            status = "failure" if issubclass(err[0], test.failureException) else "error"
            self._record(test, status, f"{subtest.id()}: {self._exc_info_to_string(err, test)}")


class IsolationError(Exception):
    pass


class GuardedTestRunner(DiscoverRunner):
    def get_resultclass(self):
        return super().get_resultclass() or RecordingResult

    def build_suite(self, *args, **kwargs):
        suite = super().build_suite(*args, **kwargs)
        self.found_count = suite.countTestCases()
        return suite

    def run_suite(self, suite, **kwargs):
        self.result = super().run_suite(suite, **kwargs)
        return self.result

    # ---------------------------------------------------------------- тимчасова MEDIA_ROOT
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self.test_media_root = tempfile.mkdtemp(prefix=TEST_MEDIA_PREFIX)
        self._media_override = override_settings(MEDIA_ROOT=self.test_media_root)
        self._media_override.enable()
        print(f"Тимчасова MEDIA_ROOT: {self.test_media_root}")

    def teardown_test_environment(self, **kwargs):
        self._cleanup_test_media()
        super().teardown_test_environment(**kwargs)

    def _cleanup_test_media(self):
        """Безпечне повторне очищення тимчасової папки, навіть якщо Django не виконав teardown."""
        override = getattr(self, "_media_override", None)
        if override is not None:
            override.disable()
            self._media_override = None
        root = getattr(self, "test_media_root", None)
        if root:
            path = Path(root)
            # Прибирається лише папка, створена цим запуском: у системній тимчасовій папці й з префіксом запуску.
            if path.parent == Path(tempfile.gettempdir()) and path.name.startswith(TEST_MEDIA_PREFIX):
                shutil.rmtree(path, ignore_errors=True)
            self.test_media_root = None

    # ---------------------------------------------------------------- окрема тестова БД
    def check_test_db_name(self):
        """Перевірка перед створенням тестової БД"""
        test_name = connections["default"].creation._get_test_db_name()
        if not test_name or test_name == self.work_db_name:
            raise IsolationError(f"Тестова БД має ту саму назву, що й робоча ({self.work_db_name}); "
                                 "тести не запускалися.")
        print(f"Робоча БД: {self.work_db_name}; тестова БД: {test_name}")
        return test_name

    # ---------------------------------------------------------------- запуск і контроль ізоляції
    def run_tests(self, *args, **kwargs):
        self.started_at = datetime.now().astimezone()
        t0 = time.perf_counter()
        self.work_db_name = settings.DATABASES["default"]["NAME"]
        self.test_db_name = self.check_test_db_name()
        work_media_root = settings.MEDIA_ROOT
        media_before = media_state(work_media_root)
        db_before = work_db_counts()
        socket.socket.connect = _guarded_connect
        socket.create_connection = _guarded_create_connection
        failures = None
        try:
            failures = super().run_tests(*args, **kwargs)
        finally:
            self._cleanup_test_media()
            socket.socket.connect = _orig_connect
            socket.create_connection = _orig_create_connection
            connections["default"].close()
            db_after = work_db_counts()
            unreadable = sorted(t for t in WORK_DB_TABLES if db_before.get(t) is None or db_after.get(t) is None)
            counts_ok = not unreadable and db_before == db_after
            media_ok = media_before == media_state(work_media_root)
            isolation = {
                "work_db": self.work_db_name,
                "test_db": self.test_db_name,
                "work_db_counts_match": counts_ok,
                "work_db_unreadable_tables": unreadable,
                "work_db_counts_before": db_before,
                "work_db_counts_after": db_after,
                "work_media_root": str(work_media_root),
                "work_media_files_match": media_ok,
                "work_media_files": None if media_before is None else len(media_before),
                "blocked_external_connections": len(ATTEMPTS),
                "blocked_addresses": ATTEMPTS[:20],
            }
            isolation["passed"] = counts_ok and media_ok and not ATTEMPTS
            print("\n=== КОНТРОЛЬ ІЗОЛЯЦІЇ ТЕСТІВ ===")
            print(f"Робоча БД {self.work_db_name}: лічильники записів 11 таблиць до й після збігаються - {counts_ok}"
                  + (f"; не вдалося прочитати: {', '.join(unreadable)}" if unreadable else ""))
            print(f"Реальна папка media {work_media_root}: перелік файлів, розміри й час зміни збігаються - {media_ok} "
                  f"(файлів: {isolation['work_media_files']})")
            print(f"Заблоковано спроб зовнішніх з'єднань (Python-сокети): {len(ATTEMPTS)} {ATTEMPTS[:5]}")
            print("Контроль ізоляції пройдено." if isolation["passed"] else "КОНТРОЛЬ ІЗОЛЯЦІЇ НЕ ПРОЙДЕНО.")
            self._write_report(isolation, time.perf_counter() - t0, failures)
        if not isolation["passed"]:
            return (failures or 0) + 1          # ненульовий код завершення команди test
        return failures

    def _write_report(self, isolation, seconds, failures):
        """JSON-звіт лише за заданої SHAFOLAD_TEST_REPORT. found - тести, знайдені build_suite; ran - фактично
        виконані (testsRun); tests_by_status - статуси окремих тестів; unittest_counts - лічильники unittest."""
        path = os.environ.get("SHAFOLAD_TEST_REPORT")
        result = getattr(self, "result", None)
        if not path or result is None:
            return
        records = sorted(getattr(result, "records", {}).values(), key=lambda r: r["id"])
        by_status = {}
        for r in records:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        fixture_errors = [r["id"] for r in records if r["id"].startswith(("setUpClass", "tearDownClass",
                                                                           "setUpModule", "tearDownModule"))]
        report = {
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "duration_total_s": round(seconds, 1),
            "settings_module": os.environ.get("DJANGO_SETTINGS_MODULE"),
            "run_model_tests": os.environ.get("RUN_MODEL_TESTS") == "1",
            "found": getattr(self, "found_count", None),
            "ran": result.testsRun,
            "tests_by_status": by_status,
            "unittest_counts": {"failures": len(result.failures), "errors": len(result.errors),
                                "skipped": len(result.skipped), "expected_failures": len(result.expectedFailures),
                                "unexpected_successes": len(result.unexpectedSuccesses)},
            "fixture_errors": fixture_errors,
            "tests_successful": result.wasSuccessful(),
            "isolation": isolation,
            "exit_code_nonzero": bool(failures) or not isolation["passed"],
            "notes": ("tests_by_status - один запис на тест (невдалі subTest позначають свій тест); unittest_counts - "
                      "лічильники unittest, де кожен невдалий subTest і кожна помилка setUpClass рахуються окремо."),
            "tests": records,
        }
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"Звіт про тести: {path}")
