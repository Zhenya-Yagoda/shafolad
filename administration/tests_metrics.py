"""Тестування журнальних метрик (administration.metrics) та їх відображення на сторінці статистики.
Синтетичні події створюються лише в тестовій БД. Фіксований now забезпечує точну перевірку часових меж.
"""
import re
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN
from administration import journal, metrics
from administration import models as m
from administration.models import SystemEvent, SystemEventJournal

User = get_user_model()
KEY = "k" * 40
OLD_KEY = "o" * 40
PASSWORD = "S3cure-pass-123"
NOW = timezone.make_aware(datetime(2026, 12, 20, 15, 0))          # неділя, 15:00 за Києвом
HEX64 = re.compile(r"\b[0-9a-f]{64}\b")


def local(days_ago, hh=12, mm=0, ss=0):
    d = timezone.localtime(NOW).date() - timedelta(days=days_ago)
    return timezone.make_aware(datetime.combine(d, time(hh, mm, ss)))


@override_settings(SYSTEM_EVENT_HMAC_KEY=KEY)
class Base(TestCase):
    def setUp(self):
        journal.reset_state()
        self.addCleanup(journal.reset_state)
        self.fp = journal.key_fingerprint(KEY.encode())
        self.u = [User.objects.create_user(email=f"u{k}@example.net", password=PASSWORD) for k in range(4)]
        # дата реєстрації фіксується відносно NOW (23.11), а не за реальним годинником запуску
        User.objects.filter(pk__in=[u.pk for u in self.u]).update(date_joined=local(27))

    def start(self, started_at, retained_from=None, key=KEY):
        SystemEventJournal.objects.update_or_create(pk=1, defaults={
            "started_at": started_at, "retained_from": retained_from,
            "key_fingerprint": journal.key_fingerprint(key.encode())})

    def ev(self, user, action, at, outcome=None, req=None, ret=None, ms=None, met=None, key=KEY):
        return SystemEvent.objects.create(
            user_ref=journal.user_ref(user.pk, key.encode()), key_fingerprint=journal.key_fingerprint(key.encode()),
            action_type=action, occurred_at=at, outcome=outcome, requested_count=req, returned_count=ret,
            duration_ms=ms, requirements_met=met)

    def launch(self, user, at, outcome, req=8, ret=None, ms=100, action=m.OUTFITS_RUN, met=None):
        if ret is None and outcome in (m.SUCCESS, m.EMPTY):
            ret = 8 if outcome == m.SUCCESS else 0
        if outcome in (m.ERROR, m.REJECTED):
            ret = None
        return self.ev(user, action, at, outcome, req if outcome != m.REJECTED else None, ret,
                       ms if outcome != m.REJECTED else None, met)

    def build(self, period="30"):
        return metrics.build(period, now=NOW)

    def run_row(self, jm, action):
        return next(r for r in jm.runs if r["action"] == action)


class PercentileTests(TestCase):
    def test_nearest_rank(self):
        self.assertIsNone(metrics.p95_nearest_rank([]))
        self.assertEqual(metrics.p95_nearest_rank(list(range(1, 21))), 19)       # ⌈0,95·20⌉ = 19
        self.assertEqual(metrics.p95_nearest_rank(list(range(1, 101))), 95)
        self.assertEqual(metrics.p95_nearest_rank([5] * 3 + [9000]), 9000)       # мала вибірка: максимум
        self.assertEqual(metrics.p95_nearest_rank([300, 100, 200]), 300)        # порядок вхідних не важливий

    def test_median(self):
        self.assertIsNone(metrics.median([]))
        self.assertEqual(metrics.median([300, 100, 200]), 200)                  # непарне n - центральне
        self.assertEqual(metrics.median([4, 1, 3, 2]), 2.5)                      # парне n - середнє двох центральних
        self.assertEqual(metrics.median([1500, 1501, 1502, 1503]), 1501.5)


class AvailabilityAndWindowTests(Base):
    def test_not_started(self):
        jm = self.build()
        self.assertFalse(jm.available)
        self.assertIn("не запущено", jm.reason)

    def test_empty_journal_gives_no_measured_zeroes(self):
        self.start(local(20))
        jm = self.build()
        self.assertEqual(jm.wau["value"], 0)                                      # 0 користувачів - виміряний нуль
        self.assertEqual(jm.usage["active"], 0)
        self.assertTrue(all(f["share"] is None for f in jm.usage["functions"]))   # знаменник 0 - не 0 %
        for r in jm.runs:
            self.assertEqual(r["runs"], 0)
            self.assertIsNone(r["s"])
            self.assertIsNone(r["q"])
            self.assertIsNone(r["p95_ms"])
        self.assertEqual(jm.activation["cohort"], 0)
        self.assertIsNone(jm.activation["share"])

    def test_incomplete_periods(self):
        self.start(local(10, 16, 18))
        w7, w30, wall = self.build("7").window, self.build("30").window, self.build("all").window
        self.assertTrue(w7.complete)
        self.assertEqual(w7.start, local(6, 0, 0))
        self.assertFalse(w30.complete)                                            # 30 днів не спостерігалися
        self.assertEqual(w30.start, local(10, 16, 18))
        self.assertTrue(wall.complete)
        self.assertEqual(wall.start, local(10, 16, 18))

    def test_old_key_restart_and_retention_excluded(self):
        self.start(local(20))
        self.ev(self.u[0], m.ITEM_ADDED, local(3), key=OLD_KEY)                   # старий ключ
        self.ev(self.u[1], m.ITEM_ADDED, local(25))                               # раніше початку
        self.ev(self.u[2], m.ITEM_ADDED, local(3))
        self.assertEqual(self.build("all").usage["active"], 1)
        # перезапуск: нова дата початку, події до неї не входять навіть з поточним ключем
        self.start(local(2))
        self.assertEqual(self.build("all").usage["active"], 0)
        self.start(local(20), retained_from=local(2))                             # очищення
        self.assertEqual(self.build("all").usage["active"], 0)
        self.assertEqual(self.build("all").obs_start, local(2))


class WauTests(Base):
    def test_unique_users_over_complete_week(self):
        self.start(local(30))
        self.launch(self.u[0], local(1), m.SUCCESS)
        self.ev(self.u[0], m.WEAR_RECORDED, local(2))                             # та сама людина, інша функція
        self.launch(self.u[0], local(2), m.EMPTY, action=m.CALENDAR_RUN)
        self.ev(self.u[1], m.ITEM_ADDED, local(6, 0, 0))                          # межа вікна - входить
        self.ev(self.u[2], m.ITEM_ADDED, local(7, 23, 59))                        # поза вікном
        jm = self.build("30")
        self.assertTrue(jm.wau["complete"])
        self.assertEqual(jm.wau["value"], 2)

    def test_incomplete_week_is_not_reported_as_wau(self):
        self.start(local(3, 16, 18))
        self.ev(self.u[0], m.ITEM_ADDED, local(1))
        jm = self.build("7")
        self.assertFalse(jm.wau["complete"])
        self.assertIsNone(jm.wau["value"])
        self.assertEqual(jm.wau["partial_value"], 1)


class RunMetricTests(Base):
    def setUp(self):
        super().setUp()
        self.start(local(40))

    def test_outfits_s_q_p95_and_rejected(self):
        for k in range(16):
            self.launch(self.u[k % 3], local(2), m.SUCCESS, ret=8, ms=100 + k)
        self.launch(self.u[0], local(2), m.SUCCESS, ret=5, ms=9000)                 # холодний старт - не відкидається
        self.launch(self.u[0], local(2), m.EMPTY, ms=50)
        self.launch(self.u[1], local(2), m.EMPTY, ms=60)
        self.launch(self.u[1], local(2), m.ERROR, ms=5)                              # у S, не в Q і P95
        self.launch(self.u[2], local(2), m.SUCCESS, ret=8, ms=120, action=m.CALENDAR_RUN)   # інший тип
        r = self.run_row(self.build(), m.OUTFITS_RUN)
        self.assertEqual((r["success"], r["empty"], r["error"], r["runs"]), (17, 2, 1, 20))
        self.assertAlmostEqual(r["s"], 17 / 20)
        self.assertEqual((r["q_returned"], r["q_requested"], r["q_n"]), (16 * 8 + 5, 19 * 8, 19))
        self.assertAlmostEqual(r["q"], (16 * 8 + 5) / (19 * 8))
        self.assertEqual(r["p95_n"], 19)
        self.assertIsNone(r["p95_ms"])                                            # n = 19 < 20
        self.assertEqual(r["max_ms"], 9000)
        self.assertEqual(r["median_ms"], sorted([100 + k for k in range(16)] + [9000, 50, 60])[9])   # n = 19
        self.launch(self.u[2], local(2), m.SUCCESS, ret=8, ms=110)
        r = self.run_row(self.build(), m.OUTFITS_RUN)
        self.assertEqual(r["p95_n"], 20)
        durations = sorted([100 + k for k in range(16)] + [9000, 50, 60, 110])
        self.assertEqual(r["p95_ms"], durations[18])                              # ⌈0,95·20⌉ = 19-й
        cal = self.run_row(self.build(), m.CALENDAR_RUN)
        self.assertEqual((cal["runs"], cal["s"]), (1, 1.0))

    def test_capsules_full_partial_empty_and_rejected(self):
        self.launch(self.u[0], local(1), m.SUCCESS, req=5, ret=5, ms=1000, action=m.CAPSULE_RUN, met=True)
        self.launch(self.u[0], local(1), m.SUCCESS, req=5, ret=5, ms=1000, action=m.CAPSULE_RUN, met=False)
        self.launch(self.u[1], local(1), m.SUCCESS, req=5, ret=3, ms=1000, action=m.CAPSULE_RUN, met=False)
        self.launch(self.u[1], local(1), m.EMPTY, req=5, ret=0, ms=900, action=m.CAPSULE_RUN, met=False)
        self.ev(self.u[2], m.CAPSULE_RUN, local(1), m.REJECTED)
        self.ev(self.u[2], m.CAPSULE_RUN, local(1), m.ERROR)
        r = self.run_row(self.build(), m.CAPSULE_RUN)
        self.assertEqual((r["success"], r["empty"], r["error"], r["rejected"], r["runs"]), (3, 1, 1, 1, 5))
        self.assertAlmostEqual(r["s"], 3 / 5)
        self.assertEqual((r["full"], r["partial"]), (1, 2))
        self.assertAlmostEqual(r["full_share"], 1 / 5)                            # не те саме, що S
        self.assertEqual((r["q_returned"], r["q_requested"]), (13, 20))

    def test_period_and_local_day_boundary(self):
        self.launch(self.u[0], local(6, 0, 0), m.SUCCESS)                            # перша секунда 7-денного періоду
        self.launch(self.u[0], local(7, 23, 59, 59), m.SUCCESS)                      # останню секунду до нього
        self.assertEqual(self.run_row(self.build("7"), m.OUTFITS_RUN)["runs"], 1)
        self.assertEqual(self.run_row(self.build("30"), m.OUTFITS_RUN)["runs"], 2)


class UsageTests(Base):
    def test_shares_use_users_not_runs_and_same_window(self):
        self.start(local(40))
        for _ in range(5):
            self.launch(self.u[0], local(1), m.SUCCESS)                              # багато запусків - один користувач
        self.ev(self.u[0], m.CAPSULE_SAVED, local(1), m.CREATED)
        self.launch(self.u[1], local(1), m.SUCCESS, action=m.CALENDAR_RUN)
        self.ev(self.u[2], m.WEAR_RECORDED, local(1))
        self.launch(self.u[3], local(20), m.SUCCESS)                                 # поза вікном 7 днів
        jm = self.build("7")
        self.assertEqual(jm.usage["active"], 3)
        got = {f["code"]: (f["users"], f["share"]) for f in jm.usage["functions"]}
        self.assertEqual(got["outfits"], (1, 1 / 3))
        self.assertEqual(got["capsules"], (1, 1 / 3))
        self.assertEqual(got["calendar"], (1, 1 / 3))
        self.assertEqual(self.build("30").usage["active"], 4)


class ActivationTests(Base):
    def setUp(self):
        super().setUp()
        self.start(local(30))

    def joined(self, user, at):
        User.objects.filter(pk=user.pk).update(date_joined=at)

    def test_cohort_window_and_semantics(self):
        a, b, c, d = self.u
        early = User.objects.create_user(email="early@example.net", password=PASSWORD)
        new = User.objects.create_user(email="new@example.net", password=PASSWORD)
        User.objects.create_user(email="adm@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.joined(early, local(40))                                             # до журналу - поза когортою
        self.launch(early, local(10), m.SUCCESS)
        self.joined(new, local(2))                                                # 7 діб ще не минули
        self.launch(new, local(1), m.SUCCESS)
        self.joined(a, local(20, 10))
        self.launch(a, local(13, 10), m.SUCCESS)                                     # рівно 7 діб - активований
        self.joined(b, local(20, 10))
        self.launch(b, local(13, 10, 0, 1), m.SUCCESS)                               # 7 діб + 1 с - ні
        self.joined(c, local(20))
        self.launch(c, local(19), m.SUCCESS, action=m.CALENDAR_RUN)                  # календар: так, строгий - ні
        self.launch(c, local(19), m.EMPTY)
        self.joined(d, local(20))
        self.launch(d, local(19), m.EMPTY)                                           # порожній - не успішна рекомендація
        self.launch(d, local(18), m.ERROR)
        e = User.objects.create_user(email="e@example.net", password=PASSWORD)
        self.joined(e, local(10))                                                 # вікно завершилось 3 дні тому
        self.launch(e, local(9), m.SUCCESS)
        act = self.build("all").activation
        self.assertEqual((act["cohort"], act["pending"]), (5, 1))
        self.assertEqual((act["activated"], act["activated_strict"]), (3, 2))
        self.assertAlmostEqual(act["share"], 3 / 5)
        self.assertAlmostEqual(act["share_strict"], 2 / 5)
        act30 = self.build("30").activation                                       # усі вікна завершились за 30 днів
        self.assertEqual((act30["cohort"], act30["activated"]), (5, 3))
        act7 = self.build("7").activation                                         # лише вікно, що завершилось за 7 днів
        self.assertEqual((act7["cohort"], act7["activated"], act7["pending"]), (1, 1, 1))
        self.assertAlmostEqual(act7["share"], 1.0)

    def test_window_end_inside_period_and_events_before_registration(self):
        a, b, c, _ = self.u
        period7 = local(6, 0, 0)
        self.joined(a, period7 - timedelta(days=7))                               # вікно завершилось рівно на початку
        self.joined(b, period7 - timedelta(days=7, seconds=1))                    # на секунду раніше - поза періодом
        self.joined(c, local(12))
        self.launch(c, local(12) - timedelta(hours=1), m.SUCCESS)                  # раніше реєстрації - не рахується
        self.launch(a, period7 - timedelta(days=1), m.SUCCESS)
        act7 = self.build("7").activation
        self.assertEqual((act7["cohort"], act7["activated"]), (2, 1))             # a і c; активований лише a
        self.assertEqual(self.build("all").activation["cohort"], 4)               # a, b, c і u3 (зареєстрований 23.11)

    def test_key_mismatch_marks_window_not_observed(self):
        self.launch(self.u[0], local(1), m.SUCCESS)                               # подія з ключем запуску
        for case in (OLD_KEY, ""):
            with self.subTest(key=case), override_settings(SYSTEM_EVENT_HMAC_KEY=case):
                jm = self.build("7")
                self.assertFalse(jm.recording)
                self.assertIn("SYSTEM_EVENT_HMAC_KEY", jm.recording_reason)
                self.assertFalse(jm.window.complete)                              # не повністю спостережуване
                self.assertTrue(jm.window.covers_period)
                self.assertFalse(jm.wau["complete"])
                self.assertIsNone(jm.wau["value"])
                self.assertIsNone(jm.activation["cohort"])
                self.assertEqual(self.run_row(jm, m.OUTFITS_RUN)["runs"], 1)      # старі події не змінено й видно
        self.assertTrue(self.build("7").recording)
        self.assertEqual(SystemEvent.objects.count(), 1)


class RatingsAndGenaiTests(Base):
    def test_journal_counts(self):
        self.start(local(40))
        self.ev(self.u[0], m.OUTFIT_RATING_SAVED, local(1), m.CREATED)
        self.ev(self.u[0], m.OUTFIT_RATING_SAVED, local(1), m.UPDATED)
        self.ev(self.u[0], m.OUTFIT_RATING_SAVED, local(1), m.UPDATED)
        self.ev(self.u[1], m.CAPSULE_RATING_SAVED, local(1), m.CREATED)
        for outcome in (m.SUCCESS, m.SUCCESS, m.ERROR, m.REUSED, m.REJECTED):
            self.ev(self.u[2], m.GENAI_REQUESTED, local(1), outcome)
        jm = self.build()
        self.assertEqual(jm.ratings["outfit"], {"created": 1, "updated": 2})
        self.assertEqual(jm.ratings["capsule"], {"created": 1, "updated": 0})
        self.assertEqual(jm.genai, {"requests": 5, "success": 2, "error": 1, "reused": 1, "rejected": 1, "api_calls": 3})


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.client.force_login(self.admin)
        self.url = reverse("administration:statistics")

    def test_not_started_and_empty_pages(self):
        r = self.client.get(self.url)
        self.assertContains(r, "Журнал подій не запущено")
        self.start(timezone.now() - timedelta(hours=2))
        r = self.client.get(self.url, {"period": "30"})
        html = r.content.decode()
        self.assertIn("Вибраний період охоплено не повністю: дані журналу з", html)
        self.assertIn("буде доступно після 7 повних днів спостереження", html)
        self.assertIn("запусків за цей час не було", html)
        self.assertNotIn("0,0 %", html)

    def test_values_shown_without_identifiers(self):
        self.start(timezone.now() - timedelta(days=20))
        now = timezone.now()
        for k in range(20):
            self.launch(self.u[k % 2], now - timedelta(hours=1), m.SUCCESS, ms=100 + k)
        self.launch(self.u[2], now - timedelta(hours=1), m.SUCCESS, req=4, ret=4, ms=800, action=m.CAPSULE_RUN, met=True)
        r = self.client.get(self.url, {"period": "7"})
        html = r.content.decode()
        self.assertIn('data-adm-run="outfits_run"', html)
        self.assertIn("100,0 %", html)
        self.assertIn("100,0 % <small>(20 з 20)</small>", html)                  # успішність підбору
        self.assertIn("Успішність підбору (S)</strong> =", html)              # позначення - у поясненнях
        self.assertIn("Усі вимоги капсули виконано", html)
        self.assertIsNone(HEX64.search(html))
        self.assertNotIn(self.fp, html)
        self.assertNotIn(KEY, html)
        for u in self.u:
            self.assertNotIn(u.email, html)

    def test_key_mismatch_banner(self):
        self.start(timezone.now() - timedelta(days=20))
        with override_settings(SYSTEM_EVENT_HMAC_KEY=OLD_KEY):
            html = self.client.get(self.url, {"period": "7"}).content.decode()
        self.assertIn("Журнал зараз не записує нові події", html)
        self.assertIn("не збігається з ключем", html)
        self.assertIn("Активних користувачів за тиждень не обчислено", html)
        self.assertNotIn(KEY, html)
        self.assertNotIn(OLD_KEY, html)

    def test_access(self):
        self.assertEqual(Client().get(self.url).status_code, 302)
        c = Client()
        c.force_login(self.u[0])
        self.assertEqual(c.get(self.url).status_code, 403)
