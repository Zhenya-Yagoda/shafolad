"""Двоточкова перевірка допустимості комплектів капсули за прогнозом (engine/problem.py).

1. Рівносильність: «кожен день групи окремо» ⇔ «обгортка + найтепліший ранок» для всіх жорстких правил рушія
   (ролі, обов'язкові шари, правило морозу, утеплення шарів, сезонність і сезонний виняток, верхній одяг, взуття,
   головні убори, шарфи, рукавички, тепле взуття) на детермінованому наборі речей з різним утепленням, групах
   реального forecast_conditions, системних і персональних (дробових) параметрах, прогулянці й дорозі.
2. Цілісний сценарій капсули: допустимість, придатність речей, комплекти й дати, збереження, перегляд, повторне
   формування; ручний і сезонний режими без змін."""
import io
import json
import random
import shutil
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from capsules.engine.problem import CapsuleProblem
from capsules.engine.requirements import forecast_conditions, manual_condition, season_condition
from outfits.engine import context_rules as cr
from outfits.engine import outfit_generator as og
from outfits.services import weather_settings as ws
from outfits.services.engine import get_rules
from outfits.services.recommendation import RecommendationRequest, context_for

SPEC = [("tshirt", None), ("sweater", 3), ("hoodie", None), ("dress", None), ("jeans", None), ("shorts", None),
        ("vest", 1), ("cardigan", 2), ("blazer", None), ("jacket", 1), ("jacket", 3), ("coat", None),
        ("raincoat", None), ("sneakers", 1), ("sneakers", 3), ("sandals", None), ("tall_boots", None),
        ("ankle_boots", 3), ("hat", 1), ("hat", 2), ("hat", 3), ("hat", None), ("scarf", 2), ("scarf", 3),
        ("scarf", None), ("gloves", None)]
PERSONAL = {"class_cold": 8.5, "class_frost": -1.5, "gloves": 12.5, "warm_shoes": 9.5, "jacket_hot": 20.5,
            "headwear_warm": 7.5, "headwear_medium": 13.5, "scarf_warm": 6.5, "scarf_medium": 12, "scarf_any": 18.5,
            "sneakers_cold": -3.5, "tall_boots_hot": 16.5, "class_warm": 16.5, "class_heat": 23.5}


class Kit:
    """Детермінований набір речей і всі структурно можливі образи (з одним аксесуаром або без)."""
    _cache = None

    @classmethod
    def get(cls):
        if cls._cache is None:
            base = get_rules()
            items, warmth = [], {}
            for n, (code, w) in enumerate(SPEC):
                spec = base.roles[code]
                it = og.make_item(f"{code}{n}", spec, polyvore_type=spec.polyvore_type)
                items.append(it)
                if w:
                    warmth[it.id] = w
            core = [i for i in items if i.roles != ("accessory",)]
            accs = [i for i in items if i.roles == ("accessory",)]
            gen = og.generate(core, base.structure, lambda cs: [0.0] * len(cs), top_n=10 ** 9, mode="auto",
                              max_candidates=10 ** 7)
            assert gen.mode != "sampled"
            cands = [o.candidate for o in gen.outfits]
            full = cands + [og.Candidate(c.structure, c.items + (a,), c.roles + ("accessory",))
                            for c in cands for a in accs]
            cls._cache = SimpleNamespace(items=items, warmth=warmth, full=full)
        return cls._cache


def constraints(rules, kit, event, day, lo, hi):
    """Так само, як CapsuleProblem.__init__: context_for + build_constraints."""
    ctx = context_for(RecommendationRequest(event=event, day=day, t_min=lo, t_max=hi), rules)
    return cr.build_constraints(kit.items, ctx, rules.reference, rules.cfg, kit.warmth, {})


def ok(cons, cand):
    return all(CapsuleProblem._admissible_for(c, cand) for c in cons)


def usable(cons, item):
    return any(all(c.role_filter is None or c.role_filter(item, r) for c in cons) for r in item.roles)


def personal_rules():
    return ws.rules_for(SimpleNamespace(pk=1, weather_settings={"version": 1, "mode": "custom", "values": PERSONAL}))


class TwoPointEquivalenceTests(SimpleTestCase):
    """Обгортка + найтепліший ранок допускають ті самі образи й речі, що й перевірка кожного дня групи."""

    def compare(self, rules, daily, events=("walk", "work"), sample=None):
        """Повертає кількість образів, які одна обгортка хибно допускала б (для прикладів «до/після»)."""
        kit = Kit.get()
        cands = kit.full if sample is None else random.Random(7).sample(kit.full, sample)
        envelope_only = 0
        for cond, _ in forecast_conditions(daily, rules.cfg["class_cuts"], cfg=rules.cfg):
            days = [d for d in daily if d[0] in cond.days]
            self.assertEqual(cond.t_min_max, max(d[1] for d in days))
            for event in events:
                per_day = [constraints(rules, kit, event, d, lo, hi) for d, lo, hi in days]
                p1 = constraints(rules, kit, event, cond.rule_day, cond.t_min, cond.t_max)
                p2 = constraints(rules, kit, event, cond.rule_day, cond.t_min_max, cond.t_max)
                for c in cands:
                    truth = all(ok([con], c) for con in per_day)
                    self.assertEqual(ok([p1, p2], c), truth, (event, days, [i.id for i in c.items], c.roles))
                    envelope_only += ok([p1], c) and not truth
                for it in kit.items:                       # придатність речі в одній ролі для всіх днів
                    self.assertEqual(usable([p1, p2], it), usable(per_day, it), (event, days, it.id))
        return envelope_only

    def test_random_groups_system_and_personal(self):
        rnd = random.Random(42)
        marks = [-1.5, 0, 6, 8.5, 9.5, 10, 11, 12, 12.5, 13.5, 16.5, 18, 18.5, 20.5, 22, 23.5, 24, 25]
        for rules in (get_rules(), personal_rules()):
            for _ in range(8):
                start = date(2026, rnd.choice([1, 3, 5, 7, 9, 10, 11, 12]), rnd.randint(1, 20))
                lo0 = rnd.choice(marks + [rnd.uniform(-12, 26)])
                daily = []
                for k in range(5):
                    lo = round(lo0 + rnd.choice([-2, -0.5, 0, 0.5, 1, 2.5, 4]), 1)
                    if rnd.random() < 0.3:
                        lo = rnd.choice(marks)                          # точно на порозі (строгі/нестрогі межі)
                    daily.append((start + timedelta(days=k), lo, round(lo + rnd.choice([0, 0.5, 3, 6, 9.5]), 1)))
                self.compare(rules, daily, sample=1500)

    def test_representative_cases_and_examples(self):
        """Конкретні групи: обгортка сама хибно допускала б образи; дві точки - ні."""
        system = get_rules()
        cases = {
            "рукавички й теплі аксесуари, жовтень": [(date(2026, 10, 5), 10.5, 16.0), (date(2026, 10, 6), 15.0, 17.0)],
            "куртка, вересень": [(date(2026, 9, 10), 19.0, 26.0), (date(2026, 9, 11), 24.5, 27.0)],
            "тепле взуття, листопад": [(date(2026, 11, 2), 10.0, 14.0), (date(2026, 11, 3), 13.0, 17.0)],
        }
        for title, daily in cases.items():
            with self.subTest(title):
                self.assertGreater(self.compare(system, daily, events=("walk",)), 0)
        same_rule = {                                                  # правила, які обгортка вже перевіряла точно
            "мороз і утеплення шарів, січень": [(date(2026, 1, 10), -9.0, -4.0), (date(2026, 1, 11), -6.0, -3.0)],
            "сезонний виняток, липень": [(date(2026, 7, 10), 4.0, 15.0), (date(2026, 7, 11), 5.5, 14.0)],
            "холодно, обов'язковий верхній одяг": [(date(2026, 4, 2), 1.0, 8.0), (date(2026, 4, 3), 5.0, 9.5)],
        }
        for title, daily in same_rule.items():
            with self.subTest(title):
                self.compare(system, daily, events=("walk",))

    def test_manual_and_season_conditions_have_no_second_point(self):
        self.assertIsNone(manual_condition(4, 10, "autumn").t_min_max)
        self.assertIsNone(season_condition("winter").t_min_max)
        one = forecast_conditions([(date(2026, 10, 5), 10.5, 16.0)], get_rules().cfg["class_cuts"],
                                  cfg=get_rules().cfg)[0][0]
        self.assertEqual(one.t_min_max, one.t_min)                     # один день - друга точка збігається

    def test_experiment_scenarios_unchanged(self):
        from capsules import experiments_v3 as ex
        from capsules.services_v3 import conditions_from_form
        from django.conf import settings
        path = Path(settings.BASE_DIR) / "capsules" / "experiments" / "scenarios_v3.json"
        for sc in ex.load_scenarios(path):
            data = ex.scenario_form(sc)
            self.assertIn(data["weather_mode"], ("manual", "season"))
            for cond in conditions_from_form(data)[0]:
                self.assertIsNone(cond.t_min_max, sc["id"])            # другої точки немає - правила як раніше


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix="two-point-media-"))
class TwoPointCapsuleTests(TestCase):
    """Капсула за прогнозом на тестовому гардеробі (16 речей): куртка допустима для обгортки 19…27 °C, але не для
    дня 24,5…27 °C (межа куртки 24 °C за мінімальною температурою)."""
    DAYS = {date(2026, 9, 10): (19.0, 26.0), date(2026, 9, 11): (24.5, 27.0)}

    @classmethod
    def setUpClass(cls):
        from outfits.tests import MODEL_READY
        if not MODEL_READY:
            raise unittest.SkipTest(r"потрібні torch і outfits\engine\model\model_seed42.pt")
        super().setUpClass()

    def setUp(self):
        from django.core.management import call_command

        from outfits.tests import make_export
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = get_user_model().objects.create_user(email="two-point@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), email=self.user.email, stdout=io.StringIO())
        self.profile = self.user.profile
        self.client.force_login(self.user)

    def conditions(self):
        daily = [(d, *t) for d, t in sorted(self.DAYS.items())]
        cfg = get_rules().cfg
        return tuple(c for c, _ in forecast_conditions(daily, cfg["class_cuts"], cfg=cfg))

    def problem(self, conditions):
        from capsules.engine.universal import Occasion, UniversalProblem, UniversalSpec
        return UniversalProblem(self.profile, UniversalSpec(2, conditions, (Occasion("walk"),)))

    def jacket(self, pr):
        return next(i for i in pr.core if i.code == "jacket")

    def test_admissibility_usability_and_before_after(self):
        from dataclasses import replace
        conds = self.conditions()
        self.assertEqual(len(conds), 1)                                 # одна погодна умова, як і раніше
        self.assertEqual((conds[0].t_min, conds[0].t_max, conds[0].t_min_max), (19.0, 27.0, 24.5))
        after = self.problem(conds)
        before = self.problem(tuple(replace(c, t_min_max=None) for c in conds))   
        self.assertEqual(len(after.need_ctx[0].extra), 1)
        self.assertEqual(before.need_ctx[0].extra, ())
        self.assertTrue(before.item_usable(0, self.jacket(before)))     # до: куртку зараховано для обох днів
        self.assertFalse(after.item_usable(0, self.jacket(after)))      # після: ні
        from capsules.engine.universal import context_pools
        pools_before, _ = context_pools(before)
        pools_after, _ = context_pools(after)
        with_jacket = [o for o in pools_before[0] if any(i.code == "jacket" for i in o.candidate.items)]
        self.assertTrue(with_jacket)
        self.assertFalse(any(any(i.code == "jacket" for i in o.candidate.items) for o in pools_after[0]))
        for o in pools_after[0]:                                        # кожен образ пулу допустимий для кожного дня
            for day, (lo, hi) in self.DAYS.items():
                ctx = context_for(RecommendationRequest(event="walk", day=day, t_min=lo, t_max=hi), after.rules)
                con = cr.build_constraints(list(after.items.values()), ctx, after.rules.reference, after.rules.cfg,
                                           after.wardrobe.confirmed_warmth, after.wardrobe.overrides)
                self.assertTrue(CapsuleProblem._admissible_for(con, o.candidate))

    def test_result_variants_and_dates_are_valid_for_every_day(self):
        from capsules.engine.universal import solve_universal
        pr = self.problem(self.conditions())
        res = solve_universal(pr)
        self.assertTrue(res.outfits)
        for o in res.outfits:
            for v in o.variants:
                cand = og.Candidate("v", tuple(pr.items[i] for i, _ in v.outfit_roles) +
                                    tuple(pr.items[a] for a in v.accessory_ids),
                                    tuple(r for _, r in v.outfit_roles) + ("accessory",) * len(v.accessory_ids))
                self.assertNotIn("jacket", {i.code for i in cand.items})
                for k in v.contexts:
                    self.assertTrue(pr.admissible(k, cand))
                    for day in pr.spec.conditions[0].days:
                        lo, hi = self.DAYS[day]
                        ctx = context_for(RecommendationRequest(event="walk", day=day, t_min=lo, t_max=hi), pr.rules)
                        con = cr.build_constraints(list(pr.items.values()), ctx, pr.rules.reference, pr.rules.cfg,
                                                   pr.wardrobe.confirmed_warmth, pr.wardrobe.overrides)
                        self.assertTrue(CapsuleProblem._admissible_for(con, cand), day)

    def test_form_save_view_restore_and_regenerate(self):
        from capsules.models import Capsule
        from capsules.tests_v3 import form_data
        today = date(2026, 9, 10)
        real = __import__("django.utils.timezone", fromlist=["localdate"]).localdate
        patcher = mock.patch("django.utils.timezone.localdate",
                             side_effect=lambda *a, **k: real(*a, **k) if a or k else today)
        patcher.start()
        self.addCleanup(patcher.stop)
        weather = mock.patch("outfits.weather.forecast",
                             side_effect=lambda lat, lon, day: SimpleNamespace(t_min=self.DAYS[day][0],
                                                                               t_max=self.DAYS[day][1]))
        weather.start()
        self.addCleanup(weather.stop)
        data = form_data(outfits="2", dressy=None, weather_mode="forecast", start=today.isoformat(), days="2",
                         city="Київ", city_label="Київ, Україна", city_lat="50.4", city_lon="30.5")
        resp = self.client.post(reverse("capsules:builder"), {k: v for k, v in data.items() if v is not None})
        result = resp.context["result"]
        self.assertIsNotNone(result, resp.context.get("error"))
        shown = [p.item.subcategory.name for o in result.outfits for v in o.variants for p in v.outfit.items]
        self.assertNotIn("Куртка", shown)
        for o in result.outfits:
            for v in o.variants:
                self.assertTrue(all("10.09" in c and "11.09" in c for c in v.contexts))   # дати групи - лише якщо
                                                                                         # комплект допустимий
        self.client.post(reverse("capsules:save"), {"token": resp.context["draft_token"], "mode": "new", "title": "П"})
        cap = Capsule.objects.get(profile=self.profile)
        self.assertEqual(cap.weather_mode, "forecast")
        self.assertNotIn("t_min_max", json.dumps(cap.params))           # збережена структура не змінилася
        with mock.patch("capsules.engine.universal.solve_universal", side_effect=AssertionError("не перераховувати")):
            detail = self.client.get(cap.get_absolute_url())
        self.assertEqual([[v.contexts for v in o.variants] for o in detail.context["result"].outfits],
                         [[v.contexts for v in o.variants] for o in result.outfits])
        restored = self.client.get(reverse("capsules:builder") + f"?from={cap.pk}")
        self.assertEqual(restored.status_code, 200)
        again = self.client.post(reverse("capsules:builder"),
                                 {**{k: v for k, v in data.items() if v is not None}, "replace_id": str(cap.pk)})
        self.assertEqual([[v.contexts for v in o.variants] for o in again.context["result"].outfits],
                         [[v.contexts for v in o.variants] for o in result.outfits])

    def test_manual_mode_unchanged(self):
        pr = self.problem((manual_condition(19, 27, "autumn"),))
        self.assertEqual(pr.need_ctx[0].extra, ())
        self.assertTrue(pr.item_usable(0, self.jacket(pr)))             # ручна умова: одна точка, як раніше
