"""Аналітика правил підбору: знімок SystemEvent.details і обчислення (administration/context_analytics.py).

Обчислення перевіряються на наборах, які легко порахувати вручну; знімок - на справжньому конвеєрі «Образи»
(модель C, як у tests_journal.OutfitsRunEngineTests). Gemini не викликається.
"""
import unittest
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from administration import context_analytics as ca
from administration import journal
from administration import models as m
from administration.models import SystemEvent
from administration.tests_journal import KEY, NEED_MODEL, PASSWORD, JournalBase, start_journal

User = get_user_model()


def outfit(s="C", outer=False, outer_ok=None, open_shoes=False, summer=False, viol=()):
    return {"s": s, "outer": outer, "outer_ok": outer_ok, "open_shoes": open_shoes, "summer": summer,
            "viol": list(viol)}


def snap(o=(), *, wm="outdoor", cl="M", ch="M", outer_req=False, cold=False, frost=False, heat=False, seasons=True,
         cold_override=False, rain=None, snow=None, rank=True, venue=True, temp=True, cool=False, fresh=False,
         precip=False, summer=False, version=1):
    return {"v": version, "kind": "outfits", "mode": "lexicographic", "venue": "outdoor", "wm": wm, "cl": cl, "ch": ch,
            "rule": {"outer_req": outer_req, "cold": cold, "frost": frost, "heat": heat, "seasons": seasons,
                     "cold_override": cold_override},
            "precip": {"rain": rain, "snow": snow},
            "rank": ({"venue": venue, "temp": temp, "cool": cool, "fresh": fresh, "precip": precip, "summer": summer}
                     if rank else None),
            "o": list(o)}


@override_settings(SYSTEM_EVENT_HMAC_KEY=KEY)
class CalculationTests(TestCase):
    """Набори даних, обчислені вручну (без моделі C)."""

    def setUp(self):
        journal.reset_state()
        self.addCleanup(journal.reset_state)
        start_journal()
        self.fp = journal.key_fingerprint(KEY.encode())

    def ev(self, details, action=m.OUTFITS_RUN, outcome=m.SUCCESS, when=None, fp=None):
        n = len(details["o"]) if isinstance(details, dict) and "o" in details else None
        SystemEvent.objects.create(user_ref="a" * 64, action_type=action, occurred_at=when or timezone.now(),
                                   outcome=outcome, requested_count=8 if action == m.OUTFITS_RUN else None,
                                   returned_count=n, details=details, key_fingerprint=fp or self.fp,
                                   requirements_met=False if action == m.CAPSULE_RUN else None)

    def test_associations_hand_computed(self):
        # R1: прохолодно, outer не обов'язковий -> у домені; R2: не прохолодно -> у домені;
        # R3: outer обов'язковий -> поза доменом; R4: приміщення -> поза доменом.
        self.ev(snap([outfit("C", outer=True), outfit("P", outer=True), outfit("C")], cool=True))
        self.ev(snap([outfit("C", outer=True), outfit("P"), outfit("P")]))
        self.ev(snap([outfit("C", outer=True), outfit("P", outer=True)], cool=True, outer_req=True, cold=True))
        self.ev(snap([outfit("C")], venue=False))
        row = next(r for r in ca.associations()["rows"] if r["key"] == "cool_outer")
        self.assertEqual({k: row["all"][k] for k in ("N", "nA", "nB", "nAB")}, {"N": 6, "nA": 3, "nB": 3, "nAB": 2})
        self.assertAlmostEqual(row["all"]["support"], 2 / 6)
        self.assertAlmostEqual(row["all"]["confidence"], 2 / 3)
        self.assertAlmostEqual(row["all"]["lift"], 2 * 6 / (3 * 3))
        self.assertEqual({k: row["C"][k] for k in ("N", "nA", "nB", "nAB")}, {"N": 3, "nA": 2, "nB": 2, "nAB": 1})
        self.assertAlmostEqual(row["C"]["lift"], 0.75)
        self.assertEqual({k: row["P"][k] for k in ("N", "nA", "nB", "nAB")}, {"N": 3, "nA": 1, "nB": 1, "nAB": 1})
        self.assertAlmostEqual(row["P"]["lift"], 3.0)
        self.assertAlmostEqual(row["confidence_diff_P_minus_C"], 0.5)
        # потоки C і P разом дають рівно «усі» (кожен образ має одну мітку)
        self.assertEqual(row["C"]["N"] + row["P"]["N"], row["all"]["N"])

    def test_other_associations_domains(self):
        self.ev(snap([outfit("C", outer=True, outer_ok=True), outfit("P", outer=True, outer_ok=False),
                      outfit("C", outer=True, outer_ok=None), outfit("P")], fresh=True, cool=True))
        self.ev(snap([outfit("C", open_shoes=True), outfit("P")], rain=True, snow=False, precip=True))
        self.ev(snap([outfit("C", open_shoes=True)], rain=False, snow=None))           # про сніг даних немає
        self.ev(snap([outfit("C", open_shoes=True)]))                                  # без прогнозу - поза доменом
        self.ev(snap([outfit("C", summer=True), outfit("P")], summer=True, wm=None, temp=True))
        rows = {r["key"]: r for r in ca.associations()["rows"]}
        fresh = rows["fresh_warm_outer"]["all"]
        self.assertEqual((fresh["N"], fresh["nA"], fresh["nB"], fresh["nAB"]), (2, 2, 1, 1))   # outer_ok=None поза D
        rain = rows["precip_no_open_shoes"]["all"]
        # rain=False, snow=None: відсутність опадів не підтверджено - образ виключено, а не зараховано як «ні»
        self.assertEqual((rain["N"], rain["nA"], rain["nB"], rain["nAB"]), (2, 2, 1, 1))
        self.assertAlmostEqual(rain["lift"], 1 * 2 / (2 * 1))
        self.assertEqual(rows["precip_no_open_shoes"]["excluded"], 1)
        summer = rows["cool_no_summer"]["all"]
        self.assertEqual((summer["N"], summer["nA"], summer["nB"], summer["nAB"]), (10, 2, 9, 1))

    def test_zero_denominators_are_undefined(self):
        x = ca.counters([])
        self.assertEqual(x, {"N": 0, "nA": 0, "nB": 0, "nAB": 0, "support": None, "confidence": None, "lift": None})
        x = ca.counters([(False, True), (False, False)])                    # A не траплялось
        self.assertEqual((x["support"], x["confidence"], x["lift"]), (0.0, None, None))
        x = ca.counters([(True, False)])                                     # B не траплялось
        self.assertEqual((x["confidence"], x["lift"]), (0.0, None))
        row = next(r for r in ca.associations()["rows"] if r["key"] == "cool_outer")   # даних немає
        self.assertEqual((row["all"]["N"], row["all"]["confidence"], row["confidence_diff_P_minus_C"]), (0, None, None))

    def test_activity_bases_and_skipped(self):
        self.ev(snap([outfit()], cl="C", outer_req=True, cold=True, cold_override=True, rain=True, snow=False))
        self.ev(snap([outfit()], wm="travel", cl="W", ch="H", heat=True, seasons=False, rain=False))
        self.ev(snap([], wm=None, cl=None, ch=None, seasons=True), outcome=m.EMPTY)     # порожній результат - теж запуск
        self.ev(snap([outfit()], cl="F", outer_req=True, cold=True, frost=True))        # повторний запуск - окремо
        self.ev(None)                                                                    # стара подія
        self.ev(snap([outfit()], version=3))                                             # невідома версія
        self.ev(None, outcome=m.ERROR)                                                   # помилка - не запуск зі знімком
        a = ca.rule_activity()
        self.assertEqual((a["runs"], a["without_details"], a["outdoor"], a["travel"]), (4, 2, 2, 1))
        rows = {r["key"]: r for r in a["rows"]}
        self.assertEqual((rows["outer_required"]["n"], rows["outer_required"]["base"]), (2, 3))
        self.assertEqual((rows["cold_shoes"]["n"], rows["cold_outer"]["n"]), (2, 2))
        self.assertEqual((rows["frost"]["n"], rows["heat"]["n"]), (1, 1))
        self.assertEqual((rows["cold_override"]["n"], rows["cold_override"]["base"]), (1, 2))
        self.assertEqual((rows["rain"]["n"], rows["rain"]["base"]), (1, 2))
        self.assertEqual((rows["snow"]["n"], rows["snow"]["base"], rows["snow"]["share"]), (0, 1, 0.0))
        self.assertAlmostEqual(rows["outer_required"]["share"], 2 / 3)

    def test_compliance_shows_mismatches(self):
        self.ev(snap([outfit(outer=True), outfit(viol=["outer_required"])], cl="C", outer_req=True, cold=True))
        self.ev(snap([outfit(viol=["heat_main"]), outfit(), outfit()], ch="H", heat=True))
        self.ev(snap([outfit(viol=["heat_main"])]))                         # правило не діяло - поза передумовою
        rows = {r["key"]: r for r in ca.compliance()["rows"]}
        self.assertEqual((rows["outer_required"]["preconditions"], rows["outer_required"]["fulfilled"],
                          rows["outer_required"]["violations"]), (2, 1, 1))
        self.assertEqual((rows["cold_shoes"]["preconditions"], rows["cold_shoes"]["fulfilled"]), (2, 2))
        self.assertEqual((rows["heat_main"]["preconditions"], rows["heat_main"]["fulfilled"]), (3, 2))
        self.assertAlmostEqual(rows["heat_main"]["share"], 2 / 3)

    def test_period_window_and_capsules(self):
        old = timezone.now() - timedelta(days=3)
        self.ev(snap([outfit()], cool=True))
        self.ev(snap([outfit()], cool=True), when=old)                      # раніше за since; старт журналу нижче зсунуто ще раніше
        self.ev(snap([outfit()], cool=True), fp="0" * 16)              # інший ключ - поза спостереженням
        cap = lambda i, o, k: {"v": 1, "kind": "capsule", "items": i, "outfits": o, "kits": k}
        self.ev(cap(10, 5, 8), action=m.CAPSULE_RUN)
        self.ev(cap(14, 7, 9), action=m.CAPSULE_RUN)
        self.ev(None, action=m.CAPSULE_RUN)                                  # успіх без знімка (до міграції)
        self.ev(cap(1, 0, 0), action=m.CAPSULE_RUN, outcome=m.EMPTY)         # не успіх - не входить
        meta = m.SystemEventJournal.objects.get()
        meta.started_at = old - timedelta(days=1)
        meta.save()
        self.assertEqual(ca.rule_activity()["runs"], 2)
        self.assertEqual(ca.rule_activity(since=timezone.now() - timedelta(days=1))["runs"], 1)
        k = ca.capsule_stats()
        self.assertEqual((k["runs"], k["without_details"]), (2, 1))
        self.assertEqual(k["items"], {"sum": 24, "mean": 12.0, "median": 12.0, "min": 10, "max": 14})
        self.assertEqual((k["outfits"]["sum"], k["kits"]["sum"], k["kits"]["mean"]), (12, 17, 8.5))
        self.assertEqual(ca.capsule_stats(since=timezone.now() + timedelta(days=1))["items"]["mean"], None)

    def test_journal_not_started_gives_empty(self):
        self.ev(snap([outfit()]))
        m.SystemEventJournal.objects.all().delete()
        self.assertEqual(ca.rule_activity()["runs"], 0)
        self.assertEqual(ca.report()["capsules"]["runs"], 0)

    def test_print_report_runs(self):
        self.ev(snap([outfit(outer=True)], cool=True))
        with mock.patch("builtins.print") as p:
            r = ca.print_report()
        self.assertIn("activity", r)


class RankingConsistencyTests(unittest.TestCase):
    """Ознаки знімка беруться з функцій ranking.py; власних порогів немає."""

    def inputs(self, t_low, t_high, venue="outdoor", rain=False, snow=False, **rank):
        from outfits.engine.context_rules import ContextInput
        from outfits.services.ranking import RankingInputs, load_ranking_config
        cfg = load_ranking_config()
        for key, value in rank.items():
            cfg[key] = {**cfg[key], **value}
        ctx = ContextInput(venue="outdoor", t_low=t_low, t_high=t_high, rain=rain, snow=snow)
        return RankingInputs(ctx=ctx, venue_key=venue, reference={}, rank_cfg=cfg,
                             class_cuts={"H": 25, "W": 18, "M": 10, "C": 0}, precip_cfg={})

    def test_conditions_follow_thresholds_at_run_time(self):
        from outfits.services.context_snapshot import ranking_conditions
        c = ranking_conditions(self.inputs(13, 16))
        self.assertEqual((c["cool"], c["fresh"], c["summer"], c["precip"]), (True, False, True, False))
        c = ranking_conditions(self.inputs(8, 16, rain=True))
        self.assertEqual((c["cool"], c["fresh"], c["precip"]), (True, True, True))
        # змінені пороги ranking.json на момент запуску змінюють умови (без власних констант у знімку)
        c = ranking_conditions(self.inputs(13, 16, cool_outer_priority={"t_max_below": 15},
                                           open_shoes_priority={"t_min_below": 12}))
        self.assertEqual((c["cool"], c["summer"]), (False, False))
        c = ranking_conditions(self.inputs(20, 26))
        self.assertEqual((c["cool"], c["fresh"], c["summer"]), (False, False, False))

    def test_neutral_venues_match_ranking(self):
        from outfits.services import ranking as rk
        from outfits.services.context_snapshot import NEUTRAL_VENUES, _probe, ranking_conditions
        for venue in ("outdoor", "indoor_commute", "indoor", "unknown"):
            inp = self.inputs(5, 10, venue=venue, rain=True)
            neutral = venue in NEUTRAL_VENUES
            sandals = _probe([("sandals", "shoes")])
            self.assertEqual(rk.weather_key(_probe([]), inp) == (0, 0), neutral, venue)
            self.assertEqual(rk.precipitation_key(sandals, inp) == (0, 0, 0), neutral, venue)
            self.assertEqual(rk.open_shoes_key(sandals, inp) == 0, neutral, venue)
            c = ranking_conditions(inp)
            self.assertEqual(c["venue"], not neutral)
            self.assertEqual((c["cool"], c["precip"], c["summer"]), (not neutral,) * 3)


@NEED_MODEL
class SnapshotEngineTests(JournalBase):
    """Шлях «запуск -> збережені ознаки -> обчислення» на справжньому конвеєрі."""

    def setUp(self):
        super().setUp()
        from outfits.tests_day_outfits import Base
        Base.init_wardrobe(self)
        self.url = reverse("outfits:recommendations")
        self.client.force_login(self.user)

    @staticmethod
    def signature(result):
        return [[(p.item.pk, p.role) for p in o.items] for o in result.outfits]

    def get(self, **params):
        return self.go("get", self.url, {"event": "walk", "day": "2026-10-20", **params}).context["result"]

    def test_snapshot_recorded_and_result_unchanged(self):
        m.SystemEventJournal.objects.all().delete()
        journal.reset_state()
        with self.assertLogs("shafolad.journal", "WARNING"):
            off = self.get(t_min="12", t_max="16")
        start_journal()
        on = self.get(t_min="12", t_max="16")
        again = self.get(t_min="12", t_max="16")                        # повторний запуск - нова подія
        self.assertEqual(self.signature(on), self.signature(off))
        self.assertEqual(self.signature(again), self.signature(off))
        self.assertIsNone(on.analytics_source)                          # посилання скинуто після знімка
        e1, e2 = self.events(m.OUTFITS_RUN)
        self.assertEqual(e1.details, e2.details)
        d = e1.details
        self.assertEqual((d["v"], d["kind"], d["mode"], d["wm"], d["venue"]), (2, "outfits", "lexicographic",
                                                                                 "outdoor", "outdoor"))
        self.assertEqual((d["cl"], d["ch"], d["rule"]["cold"], d["rule"]["outer_req"]), ("M", "M", False, False))
        self.assertTrue(d["rank"]["cool"] and not d["rank"]["fresh"] and d["rank"]["summer"])
        self.assertEqual(len(d["o"]), e1.returned_count)
        self.assertEqual([o["s"] for o in d["o"]], [o.keys["stream"] for o in on.outfits])
        self.assertTrue(set(o["s"] for o in d["o"]) <= {"C", "P"})
        self.assertEqual([o["outer"] for o in d["o"]], [any(p.role == "outer" for p in o.items) for o in on.outfits])
        self.assertEqual(sum(len(o["viol"]) for o in d["o"]), 0)
        text = str(d)
        for o in on.outfits:                                           # у знімку немає ідентифікаторів речей
            for p in o.items:
                self.assertNotIn(f"'{p.item.pk}'", text)
        self.assertEqual(ca.associations()["rows"][0]["all"]["N"], 2 * len(on.outfits))

    def test_cold_rules_and_compliance(self):
        res = self.get(t_min="-1", t_max="3")
        (e,) = self.events(m.OUTFITS_RUN)
        d = e.details
        self.assertEqual((d["cl"], d["rule"]["cold"], d["rule"]["outer_req"], d["rule"]["frost"]), ("F", True, True, True))
        self.assertTrue(res.outfits and all(o["outer"] for o in d["o"]))
        rows = {r["key"]: r for r in ca.compliance()["rows"]}
        for key in ("outer_required", "cold_shoes", "cold_outer"):
            self.assertEqual((rows[key]["preconditions"], rows[key]["violations"]), (len(res.outfits), 0), key)
        self.assertEqual(rows["heat_main"]["preconditions"], 0)
        act = {r["key"]: r for r in ca.rule_activity()["rows"]}
        self.assertEqual((act["frost"]["n"], act["frost"]["base"]), (1, 1))

    def test_personal_class_cut_changes_snapshot(self):
        from outfits.services import weather_settings as ws
        self.get(t_min="8", t_max="14")
        ws.save_settings(self.user.profile, {"class_cold": 5})
        self.get(t_min="8", t_max="14")
        before, after = (e.details for e in self.events(m.OUTFITS_RUN))
        self.assertEqual((before["cl"], before["rule"]["outer_req"]), ("C", True))
        self.assertEqual((after["cl"], after["rule"]["outer_req"]), ("M", False))
        self.assertTrue(after["rank"]["cool"] and after["rank"]["fresh"])
        row = next(r for r in ca.associations()["rows"] if r["key"] == "cool_outer")
        self.assertEqual(row["all"]["N"], len(after["o"]))               # лише запуск без обов'язкового outer

    def test_snapshot_failure_does_not_break_run(self):
        m.SystemEventJournal.objects.all().delete()
        journal.reset_state()
        with self.assertLogs("shafolad.journal", "WARNING"):
            ref = self.get(t_min="12", t_max="16")
        start_journal()
        with mock.patch("outfits.services.context_snapshot.build", side_effect=RuntimeError("x")), \
                self.assertLogs("outfits.services.context_snapshot", "ERROR"):
            res = self.get(t_min="12", t_max="16")
        self.assertEqual(self.signature(res), self.signature(ref))
        (e,) = self.events(m.OUTFITS_RUN)
        self.assertEqual((e.outcome, e.details), (m.SUCCESS, None))

    def test_hard_checks_are_engine_bans(self):
        """Кожна річ, яку контроль вважає порушенням, справді відкидається рушієм (role_filter) у тій самій ролі."""
        from outfits.engine import context_rules as cr
        from outfits.engine.outfit_generator import Candidate
        from outfits.services.context_snapshot import hard_violations
        from outfits.services.recommendation import RecommendationRequest, context_for
        attrs = cr.build_attrs(self.items, self.rules.reference, self.cfg, self.w.confirmed_warmth, self.w.overrides)
        flagged = 0
        for t_min, t_max, venue in ((-1, 3, "outdoor"), (5, 9, "indoor_commute"), (26, 33, "outdoor"),
                                    (26, 33, "indoor_commute")):
            ctx = context_for(RecommendationRequest(event="walk", day=date(2026, 7, 1), t_min=t_min, t_max=t_max,
                                                    venue=venue), self.rules)
            c = cr.build_constraints(self.items, ctx, self.rules.reference, self.cfg, self.w.confirmed_warmth,
                                     self.w.overrides)
            for item in self.items:
                for role in item.roles:
                    v = [x for x in hard_violations(Candidate("t", (item,), (role,)), c, attrs) if x != "outer_required"]
                    if v:
                        flagged += 1
                        self.assertFalse(c.role_filter(item, role), (t_min, venue, item.code, role, v))
        self.assertGreater(flagged, 0)


class CapsuleDetailsTests(JournalBase):
    def setUp(self):
        super().setUp()
        import io
        from django.core.management import call_command
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="cap2@example.net", password=PASSWORD)
        self.client.force_login(self.user)

    def test_success_only_and_same_counts_as_rating(self):
        from capsules.ratings import _counts
        from capsules.tests_ratings import make_draft, make_items
        from administration.tests_journal import CapsuleTests
        draft = make_draft(make_items(self.user.profile))
        view = CapsuleTests.view
        post = CapsuleTests.post_builder
        with mock.patch("capsules.services_v3.form_universal", return_value=(view(self, 3, 2), draft)):
            post(self)
        with mock.patch("capsules.services_v3.form_universal", return_value=(view(self, 3, 0), draft)):
            post(self)
        with mock.patch("capsules.services_v3.form_universal", return_value=(view(self, 3, 3), draft)), \
                mock.patch("capsules.ratings._counts", side_effect=KeyError("x")):
            with self.assertLogs("administration.context_analytics", "ERROR"):
                post(self)                                              # помилка знімка - запуск усе одно записано
        ok, empty, broken = self.events(m.CAPSULE_RUN)
        c = _counts(draft)
        self.assertEqual(ok.details, {"v": 1, "kind": "capsule", "items": c["items_count"],
                                      "outfits": c["outfits_count"], "kits": c["kits_count"]})
        self.assertEqual((empty.outcome, empty.details), (m.EMPTY, None))
        self.assertEqual((broken.outcome, broken.details), (m.SUCCESS, None))
        self.assertEqual(ca.capsule_stats()["runs"], 1)

    def test_details_only_for_run_actions(self):
        with self.captureOnCommitCallbacks(execute=True):
            journal.record(self.user, m.ITEM_ADDED, details={"v": 1})
        self.assertIsNone(self.events(m.ITEM_ADDED)[0].details)
