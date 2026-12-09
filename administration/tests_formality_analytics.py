"""Контроль формальності в аналітиці рекомендацій: знімок версії 2 (outfits/services/context_snapshot.formality_ok) і
обчислення (administration/context_analytics._formality). Узгодженість із рушієм перевіряється самим рушієм:
build_constraints(...).accepts() з рівнем формальності і без нього."""
import copy
import itertools
import unittest
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN
from administration import context_analytics as ca
from administration import journal
from administration import models as m
from administration.models import SystemEvent
from administration.tests_context_analytics import outfit, snap
from administration.tests_journal import KEY, NEED_MODEL, PASSWORD, JournalBase, start_journal

User = get_user_model()


class EngineConsistencyTests(SimpleTestCase):
    """formality_ok - лише formality_capacity рушія з тими самими lift_roles; без власних правил."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from outfits.services.engine import get_rules
        cls.rules = get_rules()
        cls.groups = {sp.code: sp.layer_group for sp in cls.rules.roles.values()}

    def outfit(self, *pairs):
        from outfits.engine.outfit_generator import Candidate, Item
        items = tuple(Item(id=f"i{n}", code=code, roles=(role,), layer_group=self.groups.get(code),
                           accessory_group=None, polyvore_type="") for n, (code, role) in enumerate(pairs))
        return Candidate("t", items, tuple(r for _, r in pairs))

    def check(self, c, f, venue="outdoor", commute=False):
        """(f_ok знімка, рішення рушія з рівнем f, рішення рушія без рівня)."""
        from outfits.engine import context_rules as cr
        from outfits.services.context_snapshot import formality_ok
        ref, cfg = self.rules.reference, self.rules.cfg
        # Дата вмикає сезонний фільтр в обох контекстах: без жодного обмеження рушій не перевіряє й інші правила
        # (constrained = False), тож порівняння «з рівнем / без рівня» має відрізнятися лише формальністю.
        day = date(2026, 5, 20)
        ctx = cr.ContextInput(formality=f, venue=venue, commute=commute, day=day)
        plain = cr.ContextInput(formality=None, venue=venue, commute=commute, day=day)
        attrs = cr.build_attrs(c.items, ref, cfg)
        return (formality_ok(c, f, attrs, cfg, ctx), cr.build_constraints(c.items, ctx, ref, cfg).accepts(c),
                cr.build_constraints(c.items, plain, ref, cfg).accepts(c))

    def test_three_levels(self):
        casual = self.outfit(("tshirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes"))
        formal = self.outfit(("shirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"))
        self.assertEqual([self.check(casual, f)[0] for f in (1, 2, 3)], [True, False, False])
        self.assertEqual([self.check(formal, f)[0] for f in (1, 2, 3)], [True, True, True])
        for c, f in itertools.product((casual, formal), (1, 2, 3)):
            ok, engine, _ = self.check(c, f)
            self.assertEqual(ok, engine, (f, [i.code for i in c.items]))

    def test_blazer_lift_and_venue(self):
        outer_blazer = self.outfit(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer"))
        mid_blazer = self.outfit(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "mid"))
        self.assertEqual(self.check(outer_blazer, 2)[:2], (True, True))           # надворі піджак підвищує до 2
        self.assertEqual(self.check(outer_blazer, 3)[:2], (False, False))         # до формального - ні
        self.assertEqual(self.check(outer_blazer, 2, "indoor", True)[:2], (False, False))  # знімний outer у дорозі
        self.assertEqual(self.check(mid_blazer, 2, "indoor", True)[:2], (True, True))      # середній шар - підвищує
        no_blazer = self.outfit(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"))
        self.assertEqual(self.check(no_blazer, 2)[:2], (False, False))
        # піджак не обов'язковий: формальний верх дає рівень 3 і без нього
        self.assertEqual(self.check(self.outfit(("shirt", "top"), ("trousers", "bottom"), ("shoes", "shoes")), 3)[0],
                         True)

    def test_mid_layer_lowers(self):
        c = self.outfit(("shirt", "top"), ("sweatshirt", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        self.assertEqual(self.check(c, 2)[:2], (False, False))
        self.assertEqual(self.check(c, 1)[:2], (True, True))

    def test_lift_roles_match_engine_on_grid(self):
        """Для кожного образу сітки рушій приймає його з рівнем f тоді й лише тоді, коли f_ok і рушій приймає його
        без рівня: тобто f_ok відтворює всі обмеження формальності рушія (role_check і межу комплекту), а інші
        правила (піджак над теплим шаром тощо) від неї не залежать."""
        tops = (("tshirt", "top"), ("polo", "top"), ("shirt", "top"), ("turtleneck", "top"), ("dress", "full_body"))
        layers = (None, ("blazer", "mid"), ("blazer", "outer"), ("vest", "mid"), ("sweatshirt", "mid"),
                  ("jacket", "outer"))
        bottoms = (("jeans", "bottom"), ("trousers", "bottom"), ("shorts", "bottom"))
        shoes = (("sneakers", "shoes"), ("shoes", "shoes"), ("flat_sandals", "shoes"))
        venues = (("outdoor", False), ("indoor", True), ("indoor", False))
        n = mismatches = rejected_by_formality = accepted = 0
        for top, layer, bottom, shoe, (venue, commute), f in itertools.product(tops, layers, bottoms, shoes, venues,
                                                                                 (1, 2, 3)):
            pairs = [top] + ([] if top[1] == "full_body" else [bottom]) + [shoe] + ([layer] if layer else [])
            ok, engine, without = self.check(self.outfit(*pairs), f, venue, commute)
            n += 1
            rejected_by_formality += without and not ok
            accepted += engine
            if engine != (ok and without):
                mismatches += 1
        self.assertGreater(n, 1000)
        self.assertEqual(mismatches, 0)
        self.assertGreater(rejected_by_formality, 100)     # сітка справді містить невідповідності формальності
        self.assertGreater(accepted, 100)

    def test_max_lift_level_below_formal(self):
        # Покриття умови role_check «формальний верх для рівня 3» межею комплекту спирається на те, що піджак
        # підвищує не вище напівформального рівня (formality_lift.max_level < 3).
        self.assertLess(self.rules.cfg.get("formality_lift", {}).get("max_level", 2), 3)


@override_settings(SYSTEM_EVENT_HMAC_KEY=KEY)
class FormalityCalculationTests(TestCase):
    def setUp(self):
        journal.reset_state()
        self.addCleanup(journal.reset_state)
        start_journal()
        meta = m.SystemEventJournal.objects.get()
        meta.started_at = timezone.now() - timedelta(days=60)
        meta.save()
        self.fp = meta.key_fingerprint

    def ev(self, d, days_ago=0):
        SystemEvent.objects.create(user_ref="a" * 64, action_type=m.OUTFITS_RUN, outcome=m.SUCCESS,
                                   occurred_at=timezone.now() - timedelta(days=days_ago, minutes=1),
                                   requested_count=8, returned_count=len(d["o"]), details=d, key_fingerprint=self.fp)

    @staticmethod
    def v2(o, f, f_ok, **kw):
        d = snap(o, **kw)
        d["v"], d["f"] = 2, f
        for row, ok in zip(d["o"], f_ok):
            row["f_ok"] = ok
        return d

    def test_levels_v1_v2_and_invalid(self):
        self.ev(snap([outfit(), outfit()]))                                             # версія 1 - поза контролем
        self.ev(self.v2([outfit(), outfit(), outfit()], 1, [True, True, True]))
        self.ev(self.v2([outfit(), outfit()], 2, [True, False]))                        # одна невідповідність
        self.ev(self.v2([outfit(), outfit(), outfit()], 3, [True, None, "так"]))       # відсутня / некоректна
        d = self.v2([outfit()], 2, [True]); del d["o"][0]["f_ok"]
        self.ev(d)                                                                      # ознаки немає
        self.ev(self.v2([outfit()], None, [None]))                                      # вимоги немає
        self.ev(self.v2([outfit()], 5, [True]))                                         # некоректний рівень
        r = ca.formality()
        rows = {x["level"]: x for x in r["rows"]}
        self.assertEqual([(rows[k]["checked"], rows[k]["fulfilled"], rows[k]["violations"], rows[k]["excluded"])
                          for k in (1, 2, 3)], [(3, 3, 0, 0), (2, 1, 1, 1), (1, 1, 0, 2)])
        self.assertEqual((rows[2]["share"], r["v1_runs"], r["excluded_runs"]), (0.5, 1, 1))

    def test_weather_metrics_unchanged_by_v2_fields(self):
        """Ті самі знімки як версія 1 і як версія 2: усі наявні розрахунки однакові."""
        base = [snap([outfit("C", outer=True, viol=["outer_required"]), outfit("P")], cl="C", outer_req=True,
                     cold=True, cool=True, rain=True, snow=False, precip=True),
                snap([outfit("C", summer=True), outfit("P", outer=True, outer_ok=True)], fresh=True, cool=True,
                     summer=True),
                snap([outfit("C")], wm="travel", ch="H", heat=True)]
        for d in base:
            self.ev(d)
        before = ca.report()
        SystemEvent.objects.all().delete()
        for d in base:
            d2 = copy.deepcopy(d)
            d2["v"], d2["f"] = 2, 2
            for row in d2["o"]:
                row["f_ok"] = True
            self.ev(d2)
        after = ca.report()
        for key in ("activity", "compliance", "associations", "capsules"):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(before["formality"]["rows"][1]["checked"], 0)
        self.assertEqual(after["formality"]["rows"][1]["checked"], 5)

    def test_period_filter(self):
        self.ev(self.v2([outfit(), outfit()], 2, [True, False]), days_ago=10)
        self.ev(self.v2([outfit()], 2, [True]))
        week = {x["level"]: x for x in ca.formality(since=timezone.now() - timedelta(days=7))["rows"]}
        month = {x["level"]: x for x in ca.formality(since=timezone.now() - timedelta(days=30))["rows"]}
        self.assertEqual((week[2]["checked"], week[2]["violations"]), (1, 0))
        self.assertEqual((month[2]["checked"], month[2]["violations"]), (3, 1))

    def test_page_rows_and_start_date(self):
        admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.client.force_login(admin)
        self.ev(snap([outfit()]), days_ago=5)
        html = self.client.get(reverse("administration:recommendation_analysis")).content.decode()
        self.assertIn("Даних для контролю формальності ще немає", html)
        self.ev(self.v2([outfit(), outfit()], 3, [True, False]))
        r = self.client.get(reverse("administration:recommendation_analysis"))
        html = r.content.decode()
        block = html[html.index('data-adm="ra-formality"'):html.index("</tbody>", html.index('data-adm="ra-formality"'))]
        self.assertEqual(block.count("<tr data-level="), 3)
        level3 = block[block.index('data-level="3"'):]
        self.assertIn("1 із 2", level3)
        self.assertIn('<span class="sl-adm-flag">1</span>', level3)
        self.assertIn("50%", level3)
        level1 = block[block.index('data-level="1"'):block.index('data-level="2"')]
        self.assertIn("0 із 0", level1)
        self.assertIn("не визначено", level1)
        self.assertIn("Дані для контролю формальності доступні з", html)
        self.assertIn("нижня межа", html)
        self.assertGreater(r.context["a"]["formality_start"], r.context["a"]["data_start"])


@NEED_MODEL
class SnapshotV2EngineTests(JournalBase):
    def setUp(self):
        super().setUp()
        from outfits.tests_day_outfits import Base
        Base.init_wardrobe(self)
        self.client.force_login(self.user)

    def get(self, **params):
        url = reverse("outfits:recommendations")
        return self.go("get", url, {"event": "walk", "day": "2026-10-20", "t_min": "12", "t_max": "16",
                                    **params}).context["result"]

    def test_f_ok_is_computed_by_engine_function(self):
        res = self.get()
        (e,) = self.events(m.OUTFITS_RUN)
        d = e.details
        self.assertEqual((d["v"], d["f"]), (2, res.formality))
        self.assertTrue(res.outfits and all(o["f_ok"] is True for o in d["o"]))       # показані образи проходять
        # ознака не записується як True за замовчуванням: результат formality_capacity іде у знімок
        with mock.patch("outfits.engine.context_rules.formality_capacity", return_value=(0, {})) as cap:
            from outfits.services import context_snapshot as cs
            from outfits.engine.outfit_generator import Candidate
            self.assertIs(cs.formality_ok(Candidate("t", (), ()), 1, {}, {}, mock.Mock(venue="outdoor",
                                                                                       commute=False)), False)
            cap.assert_called_once()
