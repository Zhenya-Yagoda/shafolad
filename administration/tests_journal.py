"""Тестування журналу системних подій.

Перевіряються модель даних і міграція, псевдонімізація, активація журналу, реєстрація операцій,
часові межі, відсутність дублювання та приватних даних, оброблення помилок і очищення журналу.

Синтетичні дані використовуються лише в тестах. Інтеграційні перевірки виконуються
з реальною моделлю C за умови її доступності (MODEL_READY).
Звернення до Gemini (client.generate) підмінено.
"""
import hashlib
import hmac
import io
import re
import shutil
import tempfile
import time
import unittest
from datetime import date, time as dtime, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from administration import journal
from administration import models as m
from administration.models import SystemEvent, SystemEventJournal

try:
    from outfits.tests import MODEL_READY
except Exception:  # noqa: BLE001
    MODEL_READY = False

User = get_user_model()
KEY = "k" * 40
OTHER_KEY = "z" * 40
PASSWORD = "S3cure-pass-123"
TMP_MEDIA = tempfile.mkdtemp(prefix="journal-test-media-")
HEX64 = re.compile(r"\b[0-9a-f]{64}\b")
NEED_MODEL = unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")


def start_journal(key=KEY):
    SystemEventJournal.objects.update_or_create(
        pk=1, defaults={"started_at": timezone.now(), "key_fingerprint": journal.key_fingerprint(key.encode())})
    journal.reset_state()


@override_settings(SYSTEM_EVENT_HMAC_KEY=KEY, MEDIA_ROOT=TMP_MEDIA)
class JournalBase(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        journal.reset_state()
        self.addCleanup(journal.reset_state)
        start_journal()

    def events(self, action=None):
        qs = SystemEvent.objects.order_by("pk")
        return list(qs.filter(action_type=action) if action else qs)

    def ref(self, user):
        return hmac.new(KEY.encode(), f"user:{user.pk}".encode(), hashlib.sha256).hexdigest()

    def go(self, method, *args, **kwargs):
        """Запит із виконанням колбеків on_commit (TestCase обгортає тест у транзакцію)."""
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, method)(*args, **kwargs)


# ==================================================================== модель, міграція, обмеження
class ModelTests(JournalBase):
    def test_table_structure_and_indexes(self):
        with connection.cursor() as cur:
            cols = {c.name for c in connection.introspection.get_table_description(cur, SystemEvent._meta.db_table)}
            cons = connection.introspection.get_constraints(cur, SystemEvent._meta.db_table)
        self.assertEqual(cols, {"id", "user_ref", "action_type", "occurred_at", "outcome", "requested_count",
                                "returned_count", "duration_ms", "batch_id", "requirements_met", "key_fingerprint",
                                "details"})                      # details - аналітика контекстних правил (0002)
        self.assertIn("sysevent_action_time", cons)
        self.assertEqual(cons["sysevent_action_time"]["columns"], ["action_type", "occurred_at"])
        self.assertEqual(cons["sysevent_user_time"]["columns"], ["user_ref", "occurred_at"])
        for name in ("sysevent_outcome_matches_action", "sysevent_measures_only_for_runs",
                     "sysevent_returned_le_requested", "sysevent_batch_only_calendar", "sysevent_user_ref_hex",
                     "sysevent_key_fingerprint_hex", "sysevent_requirements_met_only_capsule_result",
                     "sysevent_requirements_met_full"):
            self.assertIn(name, cons)

    def test_migration_creates_no_rows(self):
        from django.db.migrations.loader import MigrationLoader
        mig = MigrationLoader(connection).get_migration("administration", "0001_initial")
        self.assertFalse([op for op in mig.operations if type(op).__name__ in ("RunPython", "RunSQL")])

    def bad(self, **fields):
        base = {"user_ref": "a" * 64, "action_type": m.ITEM_ADDED, "occurred_at": timezone.now(),
                "key_fingerprint": "f" * 16}
        base.update(fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SystemEvent.objects.create(**base)

    def test_constraints(self):
        ok = {"user_ref": "a" * 64, "occurred_at": timezone.now(), "key_fingerprint": "f" * 16}
        SystemEvent.objects.create(action_type=m.ITEM_ADDED, **ok)
        # коректні результати капсул проходять: повне, часткове, порожнє, відхилене, помилка
        for outcome, req, ret, met in ((m.SUCCESS, 3, 3, True), (m.SUCCESS, 3, 3, False), (m.SUCCESS, 3, 1, False),
                                       (m.EMPTY, 3, 0, False), (m.REJECTED, None, None, None),
                                       (m.ERROR, None, None, None)):
            SystemEvent.objects.create(action_type=m.CAPSULE_RUN, outcome=outcome, requested_count=req,
                                       returned_count=ret, requirements_met=met, **ok)
        self.bad(action_type=m.CAPSULE_RUN, outcome=m.SUCCESS, requested_count=3, returned_count=2,
                 requirements_met=True)                                          # «повне» без N образів
        self.bad(action_type=m.CAPSULE_RUN, outcome=m.EMPTY, requested_count=3, returned_count=0,
                 requirements_met=True)
        self.bad(action_type=m.CAPSULE_RUN, outcome=m.SUCCESS, requested_count=3, returned_count=3)   # не задано
        self.bad(action_type=m.CAPSULE_RUN, outcome=m.ERROR, requirements_met=False)
        self.bad(action_type=m.OUTFITS_RUN, outcome=m.SUCCESS, requested_count=8, returned_count=8,
                 requirements_met=True)                                          # лише для капсул
        self.bad(key_fingerprint="olena")
        self.bad(outcome=m.SUCCESS)                                              # проста дія без результату
        self.bad(action_type=m.OUTFITS_RUN, outcome=m.REUSED)                    # чужий результат
        self.bad(action_type=m.GENAI_REQUESTED, outcome=m.EMPTY)
        self.bad(action_type=m.OUTFIT_RATING_SAVED, outcome=m.REPLACED)
        self.bad(action_type=m.OUTFITS_RUN, outcome=m.SUCCESS, requested_count=8, returned_count=9)
        self.bad(action_type=m.WEAR_RECORDED, duration_ms=5)                     # вимірювання лише для запусків
        self.bad(action_type=m.OUTFITS_RUN, outcome=m.SUCCESS, batch_id="a" * 32)
        self.bad(action_type=m.CALENDAR_RUN, outcome=m.SUCCESS, batch_id="not-hex")
        self.bad(user_ref="olena@example.net")
        self.bad(action_type="page_view")
        with self.assertRaises(IntegrityError), transaction.atomic():
            SystemEventJournal.objects.create(pk=2, started_at=timezone.now(), key_fingerprint="x")


# ==================================================================== псевдонімізація й запуск журналу
class KeyAndStartTests(JournalBase):
    def setUp(self):
        super().setUp()
        self.u1 = User.objects.create_user(email="u1@example.net", password=PASSWORD)
        self.u2 = User.objects.create_user(email="u2@example.net", password=PASSWORD)

    def test_user_ref_is_stable_hmac(self):
        a = journal.user_ref(self.u1.pk)
        journal.reset_state()
        self.assertEqual(journal.user_ref(self.u1.pk), a)                       # той самий між «перезапусками»
        self.assertEqual(a, self.ref(self.u1))                                  # HMAC-SHA-256(ключ, "user:<pk>")
        self.assertRegex(a, r"^[0-9a-f]{64}$")
        self.assertNotEqual(a, journal.user_ref(self.u2.pk))
        self.assertNotEqual(a, journal.user_ref(self.u1.pk, OTHER_KEY.encode()))

    def test_record_writes_one_event_per_call_for_each_user(self):
        with self.captureOnCommitCallbacks(execute=True):
            journal.record(self.u1, m.ITEM_ADDED)
            journal.record(self.u2, m.ITEM_ADDED)
            journal.record(self.u1, m.WEAR_RECORDED)
        ev = self.events()
        self.assertEqual([(e.user_ref, e.action_type) for e in ev],
                         [(self.ref(self.u1), m.ITEM_ADDED), (self.ref(self.u2), m.ITEM_ADDED),
                          (self.ref(self.u1), m.WEAR_RECORDED)])
        self.assertTrue(all(e.outcome is None and e.duration_ms is None and e.batch_id is None for e in ev))

    def test_no_key_short_key_not_started_or_changed_key_write_nothing(self):
        cases = [dict(SYSTEM_EVENT_HMAC_KEY=""), dict(SYSTEM_EVENT_HMAC_KEY="short"),
                 dict(SYSTEM_EVENT_HMAC_KEY=OTHER_KEY)]
        for case in cases:
            with self.subTest(case=case), override_settings(**case):
                journal.reset_state()
                with self.assertLogs("shafolad.journal", "WARNING") as logs, \
                        self.captureOnCommitCallbacks(execute=True):
                    self.assertFalse(journal.record(self.u1, m.ITEM_ADDED))
                    self.assertFalse(journal.record(self.u1, m.ITEM_ADDED))
                self.assertEqual(len(logs.output), 1)                            # одне повідомлення, без даних
                self.assertNotIn("u1@example.net", logs.output[0])
        SystemEventJournal.objects.all().delete()
        journal.reset_state()
        with self.captureOnCommitCallbacks(execute=True), self.assertLogs("shafolad.journal", "WARNING"):
            self.assertFalse(journal.record(self.u1, m.ITEM_ADDED))
        self.assertEqual(SystemEvent.objects.count(), 0)

    def test_start_command(self):
        SystemEventJournal.objects.all().delete()
        out = io.StringIO()
        call_command("system_events", "start", stdout=out)
        meta = SystemEventJournal.objects.get()
        self.assertEqual(meta.key_fingerprint, journal.key_fingerprint(KEY.encode()))
        self.assertNotIn(KEY, out.getvalue())
        started = meta.started_at
        call_command("system_events", "start", stdout=io.StringIO())             # повторно - без змін
        self.assertEqual(SystemEventJournal.objects.get().started_at, started)
        self.assertEqual(SystemEvent.objects.count(), 0)                         # жодної «службової» події
        with override_settings(SYSTEM_EVENT_HMAC_KEY=OTHER_KEY):
            with self.assertRaises(CommandError):
                call_command("system_events", "start", stdout=io.StringIO())
            call_command("system_events", "start", "--restart", stdout=io.StringIO())
            self.assertEqual(SystemEventJournal.objects.get().key_fingerprint,
                             journal.key_fingerprint(OTHER_KEY.encode()))
        with override_settings(SYSTEM_EVENT_HMAC_KEY=""), self.assertRaises(CommandError):
            call_command("system_events", "start", stdout=io.StringIO())

    def test_write_failure_is_logged_without_data_and_operation_continues(self):
        with mock.patch.object(SystemEvent.objects, "create", side_effect=DatabaseError("boom u1@example.net")):
            with self.assertLogs("shafolad.journal", "ERROR") as logs, self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(journal.record(self.u1, m.ITEM_ADDED))
        self.assertIn("item_added", logs.output[0])
        self.assertNotIn("u1@example.net", logs.output[0])
        self.assertNotIn(self.ref(self.u1), logs.output[0])
        with mock.patch.object(journal, "journal_state", side_effect=RuntimeError("x")), \
                self.assertLogs("shafolad.journal", "ERROR"):
            self.assertFalse(journal.record(self.u1, m.ITEM_ADDED))

    def test_events_of_other_key_are_outside_observation(self):
        with self.captureOnCommitCallbacks(execute=True):
            journal.record(self.u1, m.ITEM_ADDED)
        self.assertEqual(SystemEvent.objects.get().key_fingerprint, journal.key_fingerprint(KEY.encode()))
        # ключ змінено й журнал перезапущено, а працюючий процес ще має старий ключ і кешований стан «активний»
        with override_settings(SYSTEM_EVENT_HMAC_KEY=OTHER_KEY):
            call_command("system_events", "start", "--restart", stdout=io.StringIO())
        _ = journal.journal_state()
        journal._state.update(checked=time.monotonic(), active=True, reason="")   # кеш процесу ще «активний»
        with self.captureOnCommitCallbacks(execute=True):
            journal.record(self.u1, m.ITEM_ADDED)                               # старий процес, старий ключ
        with override_settings(SYSTEM_EVENT_HMAC_KEY=OTHER_KEY):
            journal.reset_state()
            with self.captureOnCommitCallbacks(execute=True):
                journal.record(self.u1, m.ITEM_ADDED)                           # новий ключ
            observed, meta = journal.observed_events()
            self.assertEqual(SystemEvent.objects.count(), 3)
            self.assertEqual([e.user_ref for e in observed], [journal.user_ref(self.u1.pk, OTHER_KEY.encode())])
            self.assertEqual(meta.key_fingerprint, journal.key_fingerprint(OTHER_KEY.encode()))
            out = io.StringIO()
            call_command("system_events", "status", stdout=out)
        self.assertIn("Поза періодом спостереження (інший ключ або раніше початку): 2", out.getvalue())

    def test_event_only_after_commit_not_on_rollback(self):
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            try:
                with transaction.atomic():
                    journal.record(self.u1, m.ITEM_ADDED)
                    raise RuntimeError("відкат")
            except RuntimeError:
                pass
        self.assertEqual(callbacks, [])
        self.assertEqual(SystemEvent.objects.count(), 0)


# ==================================================================== «Образи»
class OutfitsRunMockTests(JournalBase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(email="o@example.net", password=PASSWORD)
        self.client.force_login(self.user)
        self.url = reverse("outfits:recommendations")
        self.params = {"event": "walk", "day": "2026-10-20", "t_min": "8", "t_max": "14"}

    def test_empty_error_exception_and_no_event_without_run(self):
        from outfits.services.recommendation import RecommendationResult
        with mock.patch("outfits.views.run", return_value=RecommendationResult()):
            self.go("get", self.url, self.params)
        with mock.patch("outfits.views.run", return_value=RecommendationResult(error="Модуль недоступний")):
            self.go("get", self.url, self.params)
        with mock.patch("outfits.views.run", side_effect=RuntimeError("збій")), self.assertRaises(RuntimeError):
            self.go("get", self.url, self.params)
        ev = self.events(m.OUTFITS_RUN)
        self.assertEqual([(e.outcome, e.requested_count, e.returned_count) for e in ev],
                         [(m.EMPTY, 8, 0), (m.ERROR, 8, None), (m.ERROR, 8, None)])
        self.assertTrue(all(e.duration_ms is not None and e.batch_id is None for e in ev))
        with mock.patch("outfits.views.run") as run:
            self.go("get", self.url)                                              # відкриття сторінки
            self.go("get", self.url, {**self.params, "t_min": "20", "t_max": "5"})   # некоректна форма
        run.assert_not_called()
        self.assertEqual(len(self.events()), 3)

    def test_duration_is_measured_around_run_including_cold_start(self):
        from outfits.services.recommendation import RecommendationResult
        calls = []

        def slow_run(profile, req):
            calls.append(1)
            time.sleep(0.25 if len(calls) == 1 else 0.02)                       # перший виклик - «завантаження»
            return RecommendationResult()

        with mock.patch("outfits.views.run", side_effect=slow_run), \
                mock.patch("outfits.services.engine.get_engine") as get_engine:
            t0 = time.perf_counter()
            self.go("get", self.url, self.params)
            first_wall = (time.perf_counter() - t0) * 1000
            self.go("get", self.url, self.params)                                  # оновлення сторінки = новий запуск
        get_engine.assert_not_called()                                              
        first, second = self.events(m.OUTFITS_RUN)
        self.assertGreaterEqual(first.duration_ms, 250)
        self.assertLessEqual(first.duration_ms, first_wall + 1)
        self.assertGreaterEqual(second.duration_ms, 20)
        self.assertLess(second.duration_ms, first.duration_ms)


@NEED_MODEL
class OutfitsRunEngineTests(JournalBase):
    def setUp(self):
        super().setUp()
        from outfits.tests_day_outfits import Base
        Base.init_wardrobe(self)
        self.other = User.objects.create_user(email="empty@example.net", password=PASSWORD)
        self.url = reverse("outfits:recommendations")
        self.params = {"event": "walk", "day": "2026-10-20", "t_min": "8", "t_max": "14"}

    @staticmethod
    def signature(result):
        return [[(p.item.pk, p.role) for p in o.items] for o in result.outfits]

    def test_success_counts_one_run_and_identical_result(self):
        from outfits import views as outfit_views
        self.client.force_login(self.user)
        SystemEventJournal.objects.all().delete()
        journal.reset_state()
        with self.assertLogs("shafolad.journal", "WARNING"):
            off = self.client.get(self.url, self.params).context["result"]            # журнал неактивний
        self.assertEqual(SystemEvent.objects.count(), 0)
        start_journal()
        with mock.patch("outfits.views.run", wraps=outfit_views.run) as spy, \
                mock.patch("outfits.services.engine.get_engine", wraps=__import__(
                    "outfits.services.engine", fromlist=["get_engine"]).get_engine):
            t0 = time.perf_counter()
            on = self.go("get", self.url, self.params).context["result"]
            wall = (time.perf_counter() - t0) * 1000
        self.assertEqual(spy.call_count, 1)                                           # один фактичний запуск
        self.assertEqual(self.signature(on), self.signature(off))                     # журнал не змінює результат
        self.assertTrue(on.outfits)
        (e,) = self.events(m.OUTFITS_RUN)
        self.assertEqual((e.user_ref, e.outcome, e.requested_count, e.returned_count),
                         (self.ref(self.user), m.SUCCESS, 8, len(on.outfits)))
        self.assertLessEqual(e.duration_ms, wall + 1)
        self.assertGreaterEqual(e.duration_ms, int(on.seconds * 1000) - 1)
        # оцінка образу з картки (fetch) не запускає підбір і не дає outfits_run
        r = self.go("post", reverse("outfits:rating_save"), {"token": on.outfits[0].rating_token, "overall": "4"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.events(m.OUTFITS_RUN)), 1)
        self.assertEqual([x.outcome for x in self.events(m.OUTFIT_RATING_SAVED)], [m.CREATED])
        self.go("post", reverse("outfits:rating_save"), {"token": on.outfits[0].rating_token, "overall": "2"})
        self.assertEqual([x.outcome for x in self.events(m.OUTFIT_RATING_SAVED)], [m.CREATED, m.UPDATED])
        self.go("post", reverse("outfits:rating_save"), {"token": "broken", "overall": "2"})
        self.assertEqual(len(self.events(m.OUTFIT_RATING_SAVED)), 2)

    def test_empty_wardrobe_is_empty_outcome_for_that_user(self):
        self.client.force_login(self.other)
        r = self.go("get", self.url, self.params)
        self.assertFalse(r.context["result"].outfits)
        (e,) = self.events(m.OUTFITS_RUN)
        self.assertEqual((e.user_ref, e.outcome, e.returned_count), (self.ref(self.other), m.EMPTY, 0))


# ==================================================================== календар
def make_events(profile, day):
    from planner.models import PlannerEvent
    for title, kind, venue, start, sep in (("Робота", "work", "indoor_commute", 9, False),
                                           ("Вечірка", "party", "indoor", 20, True)):
        PlannerEvent.objects.create(profile=profile, title=title, day=day, event_type=kind, start_time=dtime(start),
                                    end_time=dtime(start + 2), venue=venue, t_min=2, t_max=6, separate_outfit=sep)


class CalendarMockTests(JournalBase):
    """Без моделі C: run_group підмінено, перевіряється облік викликів, пакети й результати."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(email="c@example.net", password=PASSWORD)
        self.client.force_login(self.user)
        self.day = timezone.localdate() + timedelta(days=3)
        self.day2 = self.day + timedelta(days=1)
        make_events(self.user.profile, self.day)
        make_events(self.user.profile, self.day2)

    def group_result(self, status="ok", n=2):
        from outfits.services.day_outfits import GroupResult
        from outfits.services.recommendation import OutfitView
        outfits = [OutfitView(k, 0.5, [], ["пояснення"], {}, 0.0) for k in range(1, n + 1)] if status == "ok" else []
        return GroupResult(status=status, outfits=outfits)

    def test_day_page_one_event_per_run_group_call_one_batch(self):
        with mock.patch("outfits.services.day_outfits.run_group", return_value=self.group_result()) as rg:
            self.go("get", reverse("planner:calendar_day", args=[self.day.isoformat()]))
            self.assertEqual(rg.call_count, 0)                                        # без run=1 - без підбору
            self.assertEqual(SystemEvent.objects.count(), 0)
            self.go("get", reverse("planner:calendar_day", args=[self.day.isoformat()]), {"run": "1"})
        ev = self.events(m.CALENDAR_RUN)
        self.assertEqual(len(ev), rg.call_count)
        self.assertEqual(len(ev), 2)                                                  # дві групи: основна й окрема
        self.assertEqual({e.batch_id for e in ev}.__len__(), 1)
        self.assertRegex(ev[0].batch_id, r"^[0-9a-f]{32}$")
        self.assertEqual({(e.outcome, e.requested_count, e.returned_count) for e in ev}, {(m.SUCCESS, 8, 2)})

    def test_statuses_map_to_outcomes(self):
        for status, expected in (("impossible", (m.EMPTY, 0)), ("not_found", (m.EMPTY, 0)), ("error", (m.ERROR, None))):
            SystemEvent.objects.all().delete()
            with self.subTest(status=status), \
                    mock.patch("outfits.services.day_outfits.run_group", return_value=self.group_result(status)):
                self.go("get", reverse("planner:calendar_day", args=[self.day.isoformat()]), {"run": "1"})
                self.assertEqual({(e.outcome, e.returned_count) for e in self.events()}, {expected})
        SystemEvent.objects.all().delete()
        with mock.patch("outfits.services.day_outfits.run_group", side_effect=RuntimeError("збій")), \
                self.assertRaises(RuntimeError):
            self.go("get", reverse("planner:calendar_day", args=[self.day.isoformat()]), {"run": "1"})
        (e,) = self.events()                                                          # перша група впала - друга не запускалась
        self.assertEqual((e.outcome, e.returned_count), (m.ERROR, None))

    def test_multi_day_batch_created_once_and_passed_to_every_day(self):
        url = reverse("planner:calendar_plan") + f"?day={self.day.isoformat()}&day={self.day2.isoformat()}"
        page = self.go("get", url + "&run=1").content.decode()
        found = re.findall(r'data-url="([^"]+)"', page)
        self.assertEqual(len(found), 2)
        batches = {re.search(r"batch=([0-9a-f]{32})", u).group(1) for u in found}
        self.assertEqual(len(batches), 1)                                             # один пакет на натискання
        batch = batches.pop()
        self.assertEqual(SystemEvent.objects.count(), 0)                              # сторінка сама не підбирає
        with mock.patch("outfits.services.day_outfits.run_group", return_value=self.group_result()) as rg:
            for u in found:
                self.go("get", u.replace("&amp;", "&"))
        ev = self.events(m.CALENDAR_RUN)
        self.assertEqual(len(ev), rg.call_count)
        self.assertEqual(len(ev), 4)
        self.assertEqual({e.batch_id for e in ev}, {batch})
        page2 = self.go("get", url + "&run=1").content.decode()                     # нове натискання - новий пакет
        self.assertNotIn(batch, page2)
        self.assertNotIn("batch=", self.go("get", url).content.decode())             # без run пакета немає

    def test_refine_and_replace_have_no_batch_and_forged_batch_ignored(self):
        frag = reverse("planner:calendar_day_fragment", args=[self.day.isoformat()])
        with mock.patch("outfits.services.day_outfits.run_group", return_value=self.group_result()) as rg:
            self.go("get", frag, {"refine": "main", "batch": "a" * 32})
            self.go("get", frag, {"run": "1", "batch": "../../etc"})
        ev = self.events(m.CALENDAR_RUN)
        self.assertEqual(len(ev), rg.call_count)
        self.assertEqual(len(ev), 3)                                                  # refine - 1 група, run - 2 групи
        self.assertTrue(all(e.batch_id is None for e in ev))

    def test_confirmed_slot_is_not_run_and_not_counted(self):
        from planner.models import PlannedOutfit
        PlannedOutfit.objects.create(profile=self.user.profile, day=self.day, slot="main", group_key="x",
                                     source="recommended", shown_position=1, rank=1, confirmed_at=timezone.now())
        frag = reverse("planner:calendar_day_fragment", args=[self.day.isoformat()])
        with mock.patch("outfits.services.day_outfits.run_group", return_value=self.group_result()) as rg:
            self.go("get", frag, {"run": "1"})
        self.assertEqual(rg.call_count, 1)
        self.assertEqual(len(self.events(m.CALENDAR_RUN)), 1)


@NEED_MODEL
class CalendarEngineTests(JournalBase):
    def setUp(self):
        super().setUp()
        from outfits.tests_day_outfits import Base
        Base.init_wardrobe(self)
        self.client.force_login(self.user)
        self.day = timezone.localdate() + timedelta(days=2)
        make_events(self.user.profile, self.day)

    @staticmethod
    def signature(ctx):
        return [[[(p.item.pk, p.role) for p in o.items] for o in g.result.outfits] for g in ctx["plan"].groups]

    def test_real_run_group_counts_durations_and_unchanged_result(self):
        from outfits.services import day_outfits
        url = reverse("planner:calendar_day", args=[self.day.isoformat()])
        SystemEventJournal.objects.all().delete()
        journal.reset_state()
        with self.assertLogs("shafolad.journal", "WARNING"):
            off = self.client.get(url, {"run": "1"}).context
        start_journal()
        with mock.patch("outfits.services.day_outfits.run_group", wraps=day_outfits.run_group) as spy:
            t0 = time.perf_counter()
            on = self.go("get", url, {"run": "1"}).context
            wall = (time.perf_counter() - t0) * 1000
        self.assertEqual(self.signature(on), self.signature(off))
        ev = self.events(m.CALENDAR_RUN)
        self.assertEqual(len(ev), spy.call_count)
        groups = on["plan"].groups
        self.assertEqual(len(ev), len(groups))
        self.assertEqual(len({e.batch_id for e in ev}), 1)
        for e, g in zip(ev, groups):
            self.assertEqual(e.requested_count, 8)
            self.assertEqual(e.returned_count, len(g.result.outfits))
            self.assertEqual(e.outcome, m.SUCCESS if g.result.outfits else m.EMPTY)
            self.assertGreaterEqual(e.duration_ms, int(g.result.seconds * 1000) - 1)   # охоплює весь run_group
        self.assertLessEqual(sum(e.duration_ms for e in ev), wall + 1)

        # підтвердження плану: подія після збереження; повторне надсилання - без нової події
        main = next(g for g in groups if not g.separate)
        token = main.result.outfits[0].confirm_token
        self.go("post", reverse("planner:calendar_plan_confirm"), {"token": token})
        self.go("post", reverse("planner:calendar_plan_confirm"), {"token": token})
        self.assertEqual([e.outcome for e in self.events(m.PLAN_CONFIRMED)], [m.CREATED])


# ==================================================================== капсули
class CapsuleTests(JournalBase):
    def setUp(self):
        super().setUp()
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="cap@example.net", password=PASSWORD)
        self.client.force_login(self.user)
        self.profile = self.user.profile

    def view(self, required=3, achieved=2, seconds=0.123456, full=False):
        from capsules.services_v3 import RequirementView
        reqs = [RequirementView("Різних образів", "total", required, achieved),
                RequirementView("Погода", "weather", 1, 1)]
        return mock.MagicMock(requirements=reqs, coverage=achieved + 1, target=required + 1, journal_seconds=seconds,
                              fully_covered=full)

    def post_builder(self):
        from capsules.tests_v3 import form_data
        return self.go("post", reverse("capsules:builder"), form_data(outfits="3", dressy=None))

    def test_outcomes_counts_and_duration_source(self):
        from capsules.services_v3 import CapsuleInputError
        from capsules.tests_ratings import make_draft, make_items
        draft = make_draft(make_items(self.profile))
        with mock.patch("capsules.services_v3.form_universal", return_value=(self.view(3, 3, full=True), draft)):
            self.post_builder()
        with mock.patch("capsules.services_v3.form_universal", return_value=(self.view(3, 3), draft)):
            self.post_builder()                                         # N образів, але не всі вимоги
        with mock.patch("capsules.services_v3.form_universal", return_value=(self.view(3, 2), draft)):
            self.post_builder()
        with mock.patch("capsules.services_v3.form_universal", return_value=(self.view(3, 0), draft)):
            self.post_builder()
        with mock.patch("capsules.services_v3.form_universal", side_effect=CapsuleInputError("параметри")):
            self.post_builder()
        from outfits.services.engine import EngineUnavailable
        with mock.patch("capsules.services_v3.form_universal", side_effect=EngineUnavailable("недоступно")):
            self.post_builder()
        ev = self.events(m.CAPSULE_RUN)
        self.assertEqual([(e.outcome, e.requested_count, e.returned_count, e.requirements_met, e.duration_ms)
                          for e in ev],
                         [(m.SUCCESS, 3, 3, True, 123), (m.SUCCESS, 3, 3, False, 123), (m.SUCCESS, 3, 2, False, 123),
                          (m.EMPTY, 3, 0, False, 123), (m.REJECTED, None, None, None, None),
                          (m.ERROR, None, None, None, None)])

    def test_get_and_invalid_form_do_not_run(self):
        from capsules.tests_v3 import form_data
        with mock.patch("capsules.services_v3.form_universal") as fu:
            self.go("get", reverse("capsules:builder"))
            self.go("post", reverse("capsules:builder"), form_data(outfits="3", dressy_outfits="4"))
        fu.assert_not_called()
        self.assertEqual(SystemEvent.objects.count(), 0)

    def test_save_and_rating_events_only_after_real_save(self):
        from capsules.models import Capsule
        from capsules.storage import put_draft
        from capsules.tests_ratings import make_draft, make_items
        session = self.client.session
        token = put_draft(session, make_draft(make_items(self.profile)))
        session.save()
        h = {"HTTP_X_REQUESTED_WITH": "fetch"}
        self.go("post", reverse("capsules:rating_save"), {"token": token, "overall": "4"}, **h)
        self.go("post", reverse("capsules:rating_save"), {"token": token, "overall": "5"}, **h)
        self.go("post", reverse("capsules:rating_save"), {"token": token, "overall": "9"}, **h)      # невалідно
        self.go("post", reverse("capsules:save"), {"token": token, "title": "К", "mode": "new"})
        cap = Capsule.objects.get(profile=self.profile)
        self.go("post", reverse("capsules:save"), {"token": "missing", "title": "К", "mode": "new"})  # немає чернетки
        self.go("post", reverse("capsules:save"), {"token": token, "title": "К2", "mode": "replace",
                                                   "replace_id": cap.pk})
        self.assertEqual([e.outcome for e in self.events(m.CAPSULE_RATING_SAVED)], [m.CREATED, m.UPDATED])
        self.assertEqual([e.outcome for e in self.events(m.CAPSULE_SAVED)], [m.CREATED, m.REPLACED])
        with mock.patch("capsules.views.save_draft", side_effect=__import__(
                "capsules.storage", fromlist=["CapsuleSaveError"]).CapsuleSaveError("не вдалося")):
            self.go("post", reverse("capsules:save"), {"token": token, "title": "К3", "mode": "new"})
        self.assertEqual(len(self.events(m.CAPSULE_SAVED)), 2)


@NEED_MODEL
class CapsuleEngineTests(JournalBase):
    def setUp(self):
        super().setUp()
        from outfits.tests_day_outfits import Base
        Base.init_wardrobe(self)
        self.client.force_login(self.user)

    def test_real_formation_one_event_with_total_requirement(self):
        from capsules import services_v3
        from capsules.tests_v3 import form_data
        with mock.patch("capsules.services_v3.form_universal", wraps=services_v3.form_universal) as spy:
            t0 = time.perf_counter()
            r = self.go("post", reverse("capsules:builder"), form_data(outfits="3", dressy=None))
            wall = (time.perf_counter() - t0) * 1000
        self.assertEqual(spy.call_count, 1)
        view = r.context["result"]
        total = next(q for q in view.requirements if q.kind == "total")
        (e,) = self.events(m.CAPSULE_RUN)
        self.assertEqual((e.requested_count, e.returned_count), (3, total.achieved))
        self.assertEqual(e.outcome, m.SUCCESS if total.achieved else m.EMPTY)
        self.assertIs(e.requirements_met, view.fully_covered)                  # фактичне значення алгоритму
        if view.fully_covered:
            self.assertTrue(all(q.achieved >= q.required for q in view.requirements))
        self.assertEqual(e.duration_ms, round(view.journal_seconds * 1000))
        self.assertLessEqual(e.duration_ms, wall + 1)
        forecast_ms = view.timing["forecast"] * 1000
        self.assertLessEqual(abs(e.duration_ms - (view.seconds * 1000 - forecast_ms)), 25)   # той самий проміжок без прогнозу


# ==================================================================== речі, використання, ШІ
class SimpleSaveTests(JournalBase):
    def setUp(self):
        super().setUp()
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="s@example.net", password=PASSWORD)
        self.client.force_login(self.user)

    def test_item_added_only_after_successful_create(self):
        from PIL import Image

        from wardrobe.models import Color, Subcategory
        buf = io.BytesIO()
        Image.new("RGB", (120, 90), (30, 70, 160)).save(buf, "JPEG")
        data = {"original_image": SimpleUploadedFile("photo-secret.jpg", buf.getvalue(), content_type="image/jpeg"),
                "subcategory": Subcategory.objects.get(name="Футболка").pk, "color": Color.objects.get(name="Синій").pk,
                "season_summer": "on", "formality_min": 1, "formality_max": 1, "cost": ""}
        with mock.patch("wardrobe.views._compute_embedding"):
            self.assertEqual(self.go("post", reverse("wardrobe:item_create"), data).status_code, 302)
            self.go("post", reverse("wardrobe:item_create"), {"subcategory": ""})           # невалідна форма
            self.go("get", reverse("wardrobe:item_create"))
        (e,) = self.events()
        self.assertEqual((e.action_type, e.outcome, e.user_ref), (m.ITEM_ADDED, None, self.ref(self.user)))

    def test_wear_recorded_on_create_only(self):
        from outfits.models import WearRecord
        from wardrobe.models import Color, Item, Subcategory
        item = Item.objects.create(profile=self.user.profile, subcategory=Subcategory.objects.first(),
                                   color=Color.objects.first(), formality_min=1, formality_max=2, season_autumn=True)
        today = timezone.localdate().isoformat()
        self.go("post", reverse("outfits:wear_create"), {"worn_on": today, "items": [item.pk]})
        rec = WearRecord.objects.get()
        self.go("post", reverse("outfits:wear_edit", args=[rec.pk]), {"worn_on": today, "items": [item.pk]})
        self.go("post", reverse("outfits:wear_create"), {"worn_on": today, "items": []})            # невалідно
        self.assertEqual([e.action_type for e in self.events()], [m.WEAR_RECORDED])

    @override_settings(GEMINI_API_KEY="test-key-not-real")
    def test_genai_request_outcomes_and_api_calls(self):
        from PIL import Image

        from outfit_genai import client, services
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, "PNG")
        prep = services.Prepared(items=[], collage_png=b"png", prompt="p", cache_key="c" * 64)
        url = reverse("outfit_genai:generate")
        ok = client.GenResult(image=buf.getvalue(), mime_type="image/png", input_tokens=1, output_tokens=1)
        with mock.patch.object(services, "card_payload", return_value={}), \
                mock.patch.object(services, "prepare", return_value=prep), \
                mock.patch.object(client, "generate", side_effect=[ok]) as api:
            self.go("post", url, {"token": "t"})                                   # без згоди - відхилено
            self.go("post", url, {"token": "t", "consent": "1"})                   # новий виклик Gemini
            self.go("post", url, {"token": "t", "consent": "1"})                   # готове зображення
        self.assertEqual(api.call_count, 1)
        prep2 = services.Prepared(items=[], collage_png=b"png", prompt="p", cache_key="d" * 64)
        with mock.patch.object(services, "card_payload", return_value={}), \
                mock.patch.object(services, "prepare", return_value=prep2), \
                mock.patch.object(client, "generate", side_effect=client.GenaiFailed("відмова сервісу")) as api2:
            self.go("post", url, {"token": "t", "consent": "1"})                   # виклик відбувся - помилка
            self.go("post", url, {"token": "t", "consent": "1"})                   # повтор без підтвердження - відхилено
        self.assertEqual(api2.call_count, 1)
        with mock.patch.object(services, "card_payload", side_effect=services.GenaiError("Дані не пройшли перевірку")):
            self.go("post", url, {"token": "bad", "consent": "1"})
        ev = self.events(m.GENAI_REQUESTED)
        self.assertEqual([e.outcome for e in ev], [m.REJECTED, m.SUCCESS, m.REUSED, m.ERROR, m.REJECTED, m.REJECTED])
        api_calls = sum(1 for e in ev if e.outcome in (m.SUCCESS, m.ERROR))
        from outfit_genai.models import GeneratedOutfitImage
        self.assertEqual(api_calls, GeneratedOutfitImage.objects.aggregate(n=__import__(
            "django.db.models", fromlist=["Sum"]).Sum("attempts"))["n"])
        self.assertTrue(all(e.duration_ms is None and e.requested_count is None for e in ev))


# ==================================================================== перегляд без подій, приватність
class ViewsWithoutEventsTests(JournalBase):
    def test_plain_get_pages_create_no_events(self):
        user = User.objects.create_user(email="v@example.net", password=PASSWORD)
        self.client.force_login(user)
        day = timezone.localdate().isoformat()
        with mock.patch("outfits.services.day_outfits.run_group") as rg, mock.patch("outfits.views.run") as run:
            for name, args in (("wardrobe:item_list", []), ("wardrobe:analytics", []), ("outfits:recommendations", []),
                               ("outfits:wear_list", []), ("outfits:rating_list", []), ("capsules:builder", []),
                               ("capsules:list", []), ("capsules:rating_list", []), ("planner:calendar_period", []),
                               ("planner:calendar_day", [day]), ("wardrobe:profile_parameters", [])):
                self.assertEqual(self.go("get", reverse(name, args=args)).status_code, 200, name)
        rg.assert_not_called()
        run.assert_not_called()
        self.assertEqual(SystemEvent.objects.count(), 0)

    def test_admin_pages_create_no_events_and_status_has_no_identifiers(self):
        admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role="admin")
        user = User.objects.create_user(email="private@example.net", password=PASSWORD)
        with self.captureOnCommitCallbacks(execute=True):
            journal.record(user, m.ITEM_ADDED)
        self.client.force_login(admin)
        for name in ("administration:accounts", "administration:statistics"):
            self.go("get", reverse(name))
        self.assertEqual(SystemEvent.objects.count(), 1)
        out = io.StringIO()
        call_command("system_events", "status", stdout=out)
        text = out.getvalue()
        self.assertIn("item_added", text)
        self.assertIsNone(HEX64.search(text))
        self.assertNotIn("private@example.net", text)

    def test_event_rows_hold_no_private_content(self):
        user = User.objects.create_user(email="secret.person@example.net", password=PASSWORD)
        with self.captureOnCommitCallbacks(execute=True):
            for action, outcome in ((m.ITEM_ADDED, None), (m.OUTFIT_RATING_SAVED, m.CREATED),
                                    (m.CAPSULE_SAVED, m.CREATED), (m.PLAN_CONFIRMED, m.REPLACED)):
                journal.record(user, action, outcome=outcome)
        for row in SystemEvent.objects.values():
            text = " ".join(str(v) for v in row.values())
            self.assertNotIn("secret.person", text)
            self.assertNotIn(str(user.pk), text.split())      # окреме значення, а не кінець відбитка ключа
            self.assertEqual(set(row), {"id", "user_ref", "action_type", "occurred_at", "outcome", "requested_count",
                                        "returned_count", "duration_ms", "batch_id", "requirements_met",
                                        "key_fingerprint", "details"})
            self.assertIsNone(row["details"])                   # знімок ознак - лише для outfits_run і capsule_run


# ==================================================================== очищення
class PurgeTests(JournalBase):
    def test_purge_removes_only_old_events(self):
        from outfits.models import OutfitRating
        user = User.objects.create_user(email="p@example.net", password=PASSWORD)
        old_start = timezone.now() - timedelta(days=500)
        SystemEventJournal.objects.filter(pk=1).update(started_at=old_start)
        ref = journal.user_ref(user.pk)
        for days in (400, 366, 10):
            SystemEvent.objects.create(user_ref=ref, action_type=m.ITEM_ADDED, key_fingerprint="f" * 16,
                                       occurred_at=timezone.now() - timedelta(days=days))
        OutfitRating.objects.create(profile=user.profile, identity_key="a" * 64, day=date(2026, 1, 1), event="walk",
                                    rank=1, model_logit=0.0, overall=4)
        out = io.StringIO()
        call_command("system_events", "purge", "--days", "365", "--dry-run", stdout=out)
        self.assertIn(": 2", out.getvalue())
        self.assertEqual(SystemEvent.objects.count(), 3)
        call_command("system_events", "purge", "--days", "365", stdout=io.StringIO())
        self.assertEqual(SystemEvent.objects.count(), 1)
        self.assertEqual(OutfitRating.objects.count(), 1)
        self.assertEqual(User.objects.filter(pk=user.pk).count(), 1)
        meta = SystemEventJournal.objects.get()
        self.assertEqual(meta.started_at, old_start)
        self.assertIsNotNone(meta.retained_from)
        self.assertLess(abs((meta.retained_from - (timezone.now() - timedelta(days=365))).total_seconds()), 60)
        with self.assertRaises(CommandError):
            call_command("system_events", "purge", "--days", "0", stdout=io.StringIO())
