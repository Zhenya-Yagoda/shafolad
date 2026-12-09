"""Інструменти експериментальної перевірки капсул (baseline, нижня межа, перевірка результату, точний перебір,
режим лише читання). Алгоритм solve_universal ці тести не змінюють.

Контрольні образи (ControlOutfitTests) мають наперед відому оцінку за задокументованими правилами
за умовами використання одягу: літній комплект у спеку допустимий; той самий комплект у мороз – ні (немає верхнього
шару, відкрите взуття); повсякденний комплект не сягає формального рівня. Тест перевіряє, що перевірка
експерименту й фільтри генератора дають однакову відповідь, і ця відповідь збігається з очікуваною.
"""
import io
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import InternalError, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from .engine.bounds_universal import lower_bound_universal, min_base_items, proven_minimal
from .engine.verify_universal import context_violations

try:
    from outfits.tests import MODEL_READY, make_export
except Exception:  # noqa: BLE001
    MODEL_READY = False

COLD = [{"t_min": -5, "t_max": 2}, {"t_min": 2, "t_max": 8}]


class MinBaseItemsTests(SimpleTestCase):
    """Найменша кількість речей основи для m різних основ (доданок нижньої межі)."""

    def test_known_values(self):
        self.assertEqual(min_base_items(0, 5, 5, 5), 0)
        self.assertEqual(min_base_items(1, 0, 0, 1), 1)                  # одна сукня
        self.assertEqual(min_base_items(1, 1, 1, 0), 2)                  # верх + низ
        self.assertEqual(min_base_items(4, 2, 2, 0), 4)                  # 2·2 = 4
        self.assertEqual(min_base_items(5, 3, 2, 0), 5)                  # 3·2 = 6 ≥ 5; 2·2 = 4 < 5
        self.assertEqual(min_base_items(5, 2, 2, 1), 5)                  # 2·2 + 1 сукня
        self.assertEqual(min_base_items(6, 3, 2, 0), 5)
        self.assertIsNone(min_base_items(7, 3, 2, 0))                    # максимум 6 основ


class SelectBasesPriorityTests(SimpleTestCase):
    """Контроль select_bases: порядок із пріоритетом груп (групи -> основи) дає лексикографічний оптимум,
    перевірений повним перебором; зважена сума на тих самих задачах дає той самий оптимум (розходжень не
    знайдено), але код використовує явний лексикографічний порядок, узгоджений з іншими кроками алгоритму.
    """

    @staticmethod
    def value(picks, minima):
        g = sum(min(sum(1 for e in picks if gi in e["sig"]), m) for gi, m in enumerate(minima))
        return g, len(picks)

    def test_control_example_same_sum_different_split(self):
        from capsules.engine.universal import select_bases
        # N = 2; основа a входить у покриття обох груп; b, c - жодної. Набори {b, c} (0 груп, 2 основи) і {a} (2 групи,
        # 1 основа) мають суми 2 і 3; оптимум за обома порядками - {a, b}: (2 групи, 2 основи).
        e = lambda name, sig: {"base": frozenset([name]), "sig": frozenset(sig), "soft": (0,), "p": 0.5}  # noqa: E731
        entries = [e("a", {0, 1}), e("b", ()), e("c", ())]
        for gf in (False, True):
            _, picks, _, _ = select_bases([dict(x) for x in entries], [1, 1], 2, groups_first=gf)
            self.assertEqual(self.value(picks, [1, 1]), (2, 2))
            self.assertIn(frozenset(["a"]), [p["base"] for p in picks])

    def test_random_instances_against_brute_force(self):
        import itertools
        import random
        from capsules.engine.universal import select_bases
        rng = random.Random(7)
        for _ in range(600):
            G = rng.randint(1, 3)
            minima = [rng.randint(1, 3) for _ in range(G)]
            n, nb = rng.randint(1, 5), rng.randint(1, 6)
            entries = [{"base": frozenset([f"b{b}"]), "sig": frozenset(g for g in range(G) if rng.random() < 0.4),
                        "soft": (rng.randint(0, 2),), "p": rng.random()} for b in range(nb)]
            best = max(self.value(c, minima) for k in range(min(n, nb) + 1)
                       for c in itertools.combinations(entries, k))
            _, new, _, _ = select_bases([dict(x) for x in entries], minima, n, groups_first=True)
            _, old, _, _ = select_bases([dict(x) for x in entries], minima, n)
            self.assertEqual(self.value(new, minima), best)
            self.assertEqual(sum(self.value(old, minima)), sum(best))


class ProvenMinimalTests(SimpleTestCase):
    """Доказ мінімальності кількості речей потребує всіх умов одночасно."""

    def test_all_conditions_required(self):
        from types import SimpleNamespace
        bound = {"bound": 6}

        def res(**kw):
            base = {"fully_covered": True, "exact_evaluation": True, "items": list(range(6)), "stats": {}}
            base.update(kw)
            return SimpleNamespace(**base)
        self.assertTrue(proven_minimal(res(), bound))
        self.assertTrue(proven_minimal(res(stats={"pools_exact": False}), bound))     # вибірка пулів не заважає
        self.assertFalse(proven_minimal(res(), bound, verified=False))
        self.assertFalse(proven_minimal(res(fully_covered=False), bound))
        self.assertFalse(proven_minimal(res(exact_evaluation=False), bound))
        self.assertFalse(proven_minimal(res(items=list(range(7))), bound))


class ControlOutfitTests(SimpleTestCase):
    """Наперед відомі допустимі й недопустимі образи (без бази даних і моделі C)."""

    def verdict(self, pairs, **ctx):
        from outfits.tests_rules_stage2 import build, candidate
        cand = candidate(*pairs)
        con = build(cand, **ctx)
        generator_ok = all(con.role_filter(i, r) for i, r in zip(cand.items, cand.roles)) \
            and set(con.require_slots) <= set(cand.roles) and con.candidate_filter(cand)
        viol = context_violations(con, cand)
        self.assertEqual(generator_ok, not viol, ("фільтри генератора й перевірка розходяться", viol))
        return viol

    def test_summer_outfit_in_heat_is_admissible(self):
        self.assertEqual(self.verdict([("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes")],
                                      t_low=22, t_high=27), [])

    def test_summer_outfit_in_frost_is_rejected(self):
        viol = self.verdict([("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes")], t_low=-5, t_high=0)
        self.assertTrue(any("верхнього шару" in v or "верхній" in v or "outer" in v for v in viol), viol)
        self.assertTrue(any("відкрите взуття" in v for v in viol), viol)

    def test_casual_outfit_does_not_reach_formal_level(self):
        viol = self.verdict([("tshirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes")], t_low=15, t_high=20, f=3)
        self.assertTrue(any("формальн" in v for v in viol), viol)


TMP = tempfile.mkdtemp(prefix="capsule-exp-v3-")


def _setup_wardrobe(test, email):
    call_command("load_reference_data", stdout=io.StringIO())
    call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
    tmp = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, tmp, True)
    make_export(tmp / "export")
    user = get_user_model().objects.create_user(email=email, password="S3cure-pass-123")
    call_command("import_polyvore_wardrobe", source=str(tmp / "export"), email=email, stdout=io.StringIO())
    return user


def scenario(**form):
    base = {"kind": "seasonal", "character": "mixed", "outfits": 4, "weather_mode": "manual", "season": "winter",
            "manual_conditions": COLD}
    base.update(form)
    return {"id": "T", "form": base}


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP)
class ExperimentToolsTests(TestCase):
    """Інструменти експерименту на тестовому гардеробі: перевірка результату, базовий метод, межа, точний перебір,
    ліміт речей і повторне доповнення, а також сумісність збережених параметрів із формою."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        self.user = _setup_wardrobe(self, "capsule-exp@shafolad.local")
        self.profile = self.user.profile

    def solve(self, sc):
        from . import experiments_v3 as ex
        from .engine.universal import solve_universal
        data = ex.scenario_form(sc)
        problem = ex.build_problem(self.profile, data)
        return problem, solve_universal(problem, max_items=data.get("max_items")), data

    def test_verify_accepts_v3_and_detects_tampering(self):
        from .engine.verify_universal import verify_result
        problem, res, _ = self.solve(scenario())
        check = verify_result(problem, res)
        self.assertTrue(check["ok"], check["problems"])
        self.assertGreater(check["rule_checks"], 0)
        # 1) вилучено верхній шар в умовах, що його вимагають -> порушення правил
        broken = None
        for oi, o in enumerate(res.outfits):
            for vi, v in enumerate(o.variants):
                if any(r == "outer" for _, r in v.outfit_roles) and any(
                        "outer" in problem.need_ctx[k].constraints.require_slots for k in v.contexts):
                    nv = replace(v, outfit_roles=tuple(p for p in v.outfit_roles if p[1] != "outer"))
                    variants = list(o.variants)
                    variants[vi] = nv
                    outfits = list(res.outfits)
                    outfits[oi] = replace(o, variants=tuple(variants))
                    broken = replace(res, outfits=outfits)
                    break
            if broken:
                break
        self.assertIsNotNone(broken, "у холодному сценарії очікувався комплект із верхнім шаром")
        self.assertGreater(verify_result(problem, broken)["rule_violations"], 0)
        # 2) завищене покриття й ліміт речей
        self.assertFalse(verify_result(problem, replace(res, coverage=res.coverage + 1))["ok"])
        self.assertFalse(verify_result(problem, res, max_items=len(res.items) - 1)["max_items_ok"])
        # 3) повтор основи
        dup = replace(res, outfits=list(res.outfits) + [res.outfits[0]])
        self.assertIn("однакові основи", " ".join(verify_result(problem, dup)["problems"]))

    def test_baseline_uses_same_assembly_and_does_not_leak(self):
        from .engine import universal
        from .engine.baseline_universal import solve_baseline
        from .engine.verify_universal import verify_result
        original = universal.universal_search
        problem, res, data = self.solve(scenario())
        from . import experiments_v3 as ex
        bproblem = ex.build_problem(self.profile, data)
        base = solve_baseline(bproblem)
        self.assertIs(universal.universal_search, original)               # підміна лише в межах виклику
        self.assertTrue(verify_result(bproblem, base)["ok"])
        self.assertEqual(base.target, res.target)
        limited = solve_baseline(ex.build_problem(self.profile, data), max_items=6)
        self.assertLessEqual(len(limited.items), 6)

    def test_bound_and_exact_are_consistent_with_v3(self):
        from .engine.exact import exact_min
        from .engine.universal import solve_universal
        from . import experiments_v3 as ex
        data = ex.scenario_form(scenario(outfits=2, character="casual", manual_conditions=[{"t_min": 14, "t_max": 20}],
                                         season="autumn"))
        full = ex.build_problem(self.profile, data)
        usable = sorted(i.id for i in full.core if any(full.item_usable(k, i) for k in range(len(full.needs))))
        problem = ex.build_problem(self.profile, data, candidate_ids=usable[:12])
        res = solve_universal(problem)
        best, _ = exact_min(problem)
        ev = problem.evaluate(res.core_items)
        self.assertEqual(ev.coverage, best.coverage)                        # синтетичний гардероб: однакове покриття
        self.assertGreaterEqual(len(res.core_items), len(best.items))       # евристика не може бути кращою за оптимум
        bound = lower_bound_universal(problem)
        self.assertEqual(best.coverage, problem.target)
        self.assertLessEqual(bound["bound"], len(best.items))               # межа не перевищує оптимуму
        if proven_minimal(res, bound):
            self.assertEqual(len(res.items), len(best.items))

    def test_exact_accessories_not_worse_than_greedy(self):
        from .engine.verify_universal import exact_accessories
        problem, res, _ = self.solve(scenario(accessories=["bag"]))
        acc = exact_accessories(problem, res)
        if acc["bag"]["status"] == "exact" and acc["bag"]["greedy_covers_all"]:
            self.assertLessEqual(acc["bag"]["exact"], acc["bag"]["greedy"])

    def test_o1_skipping_bound_does_not_change_result(self):
        """За повного покриття межа = ціль; вибрані речі, комплекти, вимоги й примітки не змінюються."""
        from .engine import universal
        from . import experiments_v3 as ex
        for sc in (scenario(), scenario(accessories=["bag"]), scenario(character="casual", outfits=3,
                                                                       weather_mode="season", season="spring")):
            data = ex.scenario_form(sc)
            new = universal.solve_universal(ex.build_problem(self.profile, data))
            with mock.patch.object(universal, "SKIP_BOUND_WHEN_COVERED", False):
                old = universal.solve_universal(ex.build_problem(self.profile, data))
            self.assertTrue(new.fully_covered, sc)
            self.assertEqual(new.stats["coverage_bound_source"], "target")
            self.assertEqual(old.stats["coverage_bound_source"], "computed")
            self.assertEqual(old.stats["coverage_bound"], new.stats["coverage_bound"])   # обчислене = ціль
            for field in ("items", "core_items", "accessory_items", "coverage", "target", "limit_reached",
                          "exact_evaluation", "notes"):
                self.assertEqual(getattr(old, field), getattr(new, field), field)
            self.assertEqual([(r.label, r.required, r.achieved) for r in old.requirements],
                             [(r.label, r.required, r.achieved) for r in new.requirements])
            self.assertEqual([(o.base, o.outfit_roles, o.accessory_ids, o.variants, o.covered_contexts)
                              for o in old.outfits],
                             [(o.base, o.outfit_roles, o.accessory_ids, o.variants, o.covered_contexts)
                              for o in new.outfits])

    def test_groups_first_under_limit_and_unchanged_without_limit(self):
        """Конфлікт за ліміту: ціль із пріоритетом груп не гірша за ціль одним числом f за лексикографічним порядком
        (групи, основи) на всіх лімітах; без ліміту обидві цілі дають повне покриття й однакову кількість речей."""
        from .engine import universal
        from . import experiments_v3 as ex
        form = dict(kind="travel", travel_variant="city", outfits=6, dressy=True, dressy_event="party",
                    dressy_outfits=1, weather_mode="manual", season="autumn",
                    manual_conditions=[{"t_min": 12, "t_max": 13}, {"t_min": 2, "t_max": 5}])
        differs = False
        for limit in (None, 4, 5, 6, 7, 8):
            data = ex.scenario_form({"id": "c", "form": dict(form, **({"max_items": limit} if limit else {}))})
            new_p = ex.build_problem(self.profile, data)
            new = universal.solve_universal(new_p, max_items=limit)
            with mock.patch.object(universal, "GROUPS_FIRST", False):
                old_p = ex.build_problem(self.profile, data)
                old = universal.solve_universal(old_p, max_items=limit)
            parts = lambda r: (sum(q.achieved for q in r.requirements if q.kind not in ("total", "accessories")),  # noqa
                               next(q.achieved for q in r.requirements if q.kind == "total"))
            self.assertGreaterEqual(parts(new), parts(old), limit)
            if limit:
                self.assertLessEqual(len(new.items), limit)
            else:
                self.assertTrue(new.fully_covered and old.fully_covered)
                self.assertEqual(len(new.items), len(old.items))
            differs = differs or parts(new) != parts(old)
        self.assertTrue(differs, "у синтетичному гардеробі очікувався хоча б один конфлікт вимог")

    def test_limited_exact_not_better_than_v3_claims(self):
        from .engine.exact import exact_min
        from .engine.universal import solve_universal
        from . import experiments_v3 as ex
        form = dict(kind="travel", travel_variant="city", outfits=3, weather_mode="manual", season="autumn",
                    manual_conditions=[{"t_min": 12, "t_max": 13}, {"t_min": 2, "t_max": 5}])
        data = ex.scenario_form({"id": "l", "form": form})
        full = ex.build_problem(self.profile, data)
        anchor = sorted(solve_universal(full).core_items)
        usable = [i.id for i in full.core if any(full.item_usable(k, i) for k in range(len(full.needs)))
                  and i.id not in anchor]
        problem = ex.build_problem(self.profile, data, candidate_ids=anchor + usable[:max(0, 11 - len(anchor))])
        for limit in (3, 4, 5):
            res = solve_universal(problem, max_items=limit)
            best, info = exact_min(problem, max_items=limit)
            ev = problem.evaluate(res.core_items)
            self.assertLessEqual(len(res.core_items), limit)
            self.assertLessEqual(len(best.items), limit)
            self.assertGreaterEqual(ev.key(), best.key())                    # евристика не краща за оптимум
            self.assertEqual(info["max_items"], limit)

    def test_removable_mark_only_for_indoor_with_commute(self):
        from .services_v3 import form_universal
        from . import experiments_v3 as ex
        data = ex.scenario_form({"id": "r", "form": dict(
            kind="travel", travel_variant="city", outfits=4, dressy=True, dressy_event="party", dressy_outfits=1,
            weather_mode="manual", season="winter", manual_conditions=[{"t_min": -3, "t_max": 2}])})
        view, _ = form_universal(self.profile, data)
        walk_only = [v for o in view.outfits for v in o.variants
                     if all("Вечірка" not in c for c in v.contexts)]
        self.assertTrue(walk_only)
        for v in walk_only:
            self.assertFalse(any(p.removable for p in v.outfit.items), v.contexts)

    def test_mixed_label_clarified(self):
        from .forms_v3 import CHARACTER_CHOICES, VARIANT_LABELS
        self.assertIn("Змішана (прогулянки + робота/навчання)", dict(CHARACTER_CHOICES).values())
        self.assertEqual(VARIANT_LABELS["mixed"], "Змішана")                    

    CONFLICT = dict(kind="travel", travel_variant="city", outfits=8, dressy=True, dressy_event="party",
                    dressy_outfits=1, weather_mode="manual", season="autumn",
                    manual_conditions=[{"t_min": 12, "t_max": 13}, {"t_min": 2, "t_max": 5}])

    def test_refill_under_limit_is_locally_complete_and_bounded(self):
        """Ліміти 5, 6, 7: після повторного доповнення жодна окрема річ не покращує покриття в межах ліміту;
        не більше REFILL_PASSES проходів; результат не гірший, ніж без повторного доповнення; оцінок не більше
        ніж утричі (без помітного зростання часу)."""
        from .engine import universal
        from . import experiments_v3 as ex
        for limit in (5, 6, 7):
            data = ex.scenario_form({"id": "c", "form": dict(self.CONFLICT, max_items=limit)})
            p = ex.build_problem(self.profile, data)
            res = universal.solve_universal(p, max_items=limit)
            with mock.patch.object(universal, "REFILL_PASSES", 0):
                p0 = ex.build_problem(self.profile, data)
                res0 = universal.solve_universal(p0, max_items=limit)
            ev, ev0 = p.evaluate(res.core_items), p0.evaluate(res0.core_items)
            self.assertLessEqual(len(res.items), limit)
            self.assertLessEqual(ev.key(), ev0.key(), limit)                  # не гірше за актуальним порядком
            self.assertLessEqual(res.stats["refill_passes"], universal.REFILL_PASSES)
            self.assertLessEqual(res.stats["evaluations"], 3 * res0.stats["evaluations"] + 50)
            if not res.fully_covered and len(res.core_items) < limit:
                n = len(p.needs)
                for item in p.core:
                    if item.id in res.core_items or not any(p.item_usable(k, item) for k in range(n)):
                        continue
                    self.assertFalse(p.evaluate(set(res.core_items) | {item.id}).cover_key() > ev.cover_key(),
                                     (limit, item.id))

    def test_refill_does_not_touch_full_coverage(self):
        from .engine import universal
        from . import experiments_v3 as ex
        for sc in (scenario(), dict(self.CONFLICT)):
            form = sc["form"] if "form" in sc else sc
            data = ex.scenario_form({"id": "f", "form": form})
            res = universal.solve_universal(ex.build_problem(self.profile, data))
            with mock.patch.object(universal, "REFILL_PASSES", 0):
                res0 = universal.solve_universal(ex.build_problem(self.profile, data))
            self.assertTrue(res.fully_covered)
            self.assertEqual(res.stats["refill_passes"], 0)
            self.assertEqual((res.items, res.coverage), (res0.items, res0.coverage))

    def test_regenerate_saved_capsule_without_dressy(self):
        """Збережені параметри з вимкненими особливими виходами (dressy_outfits = 0) повторно проходять форму;
        вимога особливого виходу не з'являється."""
        from .forms_v3 import CapsuleV3Form, form_params, initial_from_params
        from .services_v3 import conditions_from_form, spec_from_form
        form = CapsuleV3Form(dict(kind="seasonal", character="casual", outfits="5", weather_mode="season",
                                  season="autumn"))
        self.assertTrue(form.is_valid(), form.errors)
        params = form_params(form.cleaned_data)
        self.assertEqual(params["dressy_outfits"], 0)                         # як у збережених капсулах
        initial = initial_from_params(params)
        self.assertEqual(initial["dressy_outfits"], 1)
        self.assertFalse(initial.get("dressy"))
        post = {k: v for k, v in initial.items() if v not in (None, False, [])}
        again = CapsuleV3Form(post)
        self.assertTrue(again.is_valid(), again.errors)
        self.assertFalse(again.cleaned_data["dressy"])
        self.assertEqual(again.cleaned_data["dressy_outfits"], 0)
        spec = spec_from_form(again.cleaned_data, conditions_from_form(again.cleaned_data)[0])
        self.assertIsNone(spec.dressy)
        self.assertEqual(spec.dressy_outfits, 0)

    def test_inactive_field_errors_do_not_block_and_labels_are_shown(self):
        from django.urls import reverse
        from .forms_v3 import CapsuleV3Form
        form = CapsuleV3Form(dict(kind="seasonal", character="casual", outfits="5", weather_mode="season",
                                  season="autumn", dressy_outfits="0", days="0", city_lat="999"))
        self.assertTrue(form.is_valid(), form.errors)                         # приховані поля не блокують
        bad = CapsuleV3Form(dict(kind="seasonal", character="casual", outfits="5", weather_mode="season",
                                 season="autumn", dressy="on", dressy_event="party", dressy_outfits="0"))
        self.assertFalse(bad.is_valid())                                       # активне поле - перевіряється
        self.assertIn("dressy_outfits", bad.errors)
        self.client.force_login(self.user)
        page = self.client.post(reverse("capsules:builder"), dict(
            kind="seasonal", character="casual", outfits="5", weather_mode="season", season="autumn",
            max_items="-1"))
        self.assertContains(page, "Не більше речей (необов&#x27;язково): ")

    def test_incomplete_coverage_still_computes_bound(self):
        from .engine.universal import solve_universal
        from . import experiments_v3 as ex
        res = solve_universal(ex.build_problem(self.profile, ex.scenario_form(scenario(max_items=3))), max_items=3)
        self.assertFalse(res.fully_covered)
        self.assertEqual(res.stats["coverage_bound_source"], "computed")

    def test_scenarios_file_is_valid_for_the_form(self):
        from . import experiments_v3 as ex
        path = Path(__file__).resolve().parent / "experiments" / "scenarios_v3.json"
        for sc in ex.load_scenarios(path):
            ex.scenario_form(sc)
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertFalse(ex.scenario_form({"id": "x", "form": raw["exact"]["form"]}).get("accessories"))
        self.assertFalse(ex.scenario_form({"id": "x", "form": raw["exact_hard"]["form"]}).get("accessories"))
        with self.assertRaises(ex.ExperimentError):
            ex.scenario_form({"id": "x", "form": dict(raw["scenarios"][0]["form"], weather_mode="forecast")})


@unittest.skipUnless(MODEL_READY and connection.vendor == "postgresql", "потрібні torch, модель C і PostgreSQL")
@override_settings(MEDIA_ROOT=TMP)
class ReadOnlyRunTests(TransactionTestCase):
    """Режим лише читання перевіряється поза транзакцією тесту, як у справжньому запуску команди."""
    serialized_rollback = True

    def setUp(self):
        self.user = _setup_wardrobe(self, "capsule-exp-ro@shafolad.local")

    def test_writes_are_blocked_and_database_unchanged(self):
        from wardrobe.models import Item
        from . import experiments_v3 as ex
        item = Item.objects.filter(profile=self.user.profile).first()
        with self.assertRaises(InternalError):
            with ex.read_only_transaction():
                Item.objects.filter(pk=item.pk).update(warmth=3)
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        before = ex.db_snapshot(self.user.profile)
        small = scenario(outfits=2, character="casual", manual_conditions=[{"t_min": 14, "t_max": 20}],
                         season="autumn")["form"]
        summary = ex.run(self.user.profile, [scenario()], out, repeats=1,
                         exact_cfg={"easy": {"runs": 2, "n_items": 10, "form": small},
                                    "hard": {"runs": 2, "n_items": 10, "anchors": ["v3", "baseline"], "form": small}},
                         log=lambda *_: None)
        self.assertTrue(summary["database_unchanged"])
        self.assertTrue(summary["read_only_transaction"])
        self.assertEqual(before, ex.db_snapshot(self.user.profile))
        for name in ("runs.csv", "exact.csv", "summary.json", "scenarios.json"):
            self.assertTrue((out / name).exists(), name)
        self.assertEqual(summary["A_correctness"]["rule_violations"], 0)
        for block in ("easy", "hard"):
            self.assertEqual(summary["C_heuristic"][block]["errors_v3_below_optimum"], 0)
        import csv
        with open(out / "exact.csv", encoding="utf-8-sig") as fh:
            hard = [r for r in csv.DictReader(fh, delimiter=";") if r["block"] == "hard"]
        self.assertEqual(len(hard), 2)
        for r in hard:                                                       # гарантовано розв'язувані
            self.assertEqual((r["status"], r["trivial"], r["optimum_full_coverage"]), ("ok", "False", "True"))
        # попередні результати не перезаписуються; повторний прогін порівнюється з попереднім
        with self.assertRaises(ex.ExperimentError):
            ex.run(self.user.profile, [scenario()], out, repeats=1, log=lambda *_: None)
        out2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out2, True)
        again = ex.run(self.user.profile, [scenario()], out2 / "next", repeats=1, log=lambda *_: None,
                       compare_with=out / "runs.csv")
        self.assertTrue(again["same_as_previous"])
