"""Капсули v3: універсальна капсула (N різних основ + групи вимог), точний вибір основ, універсальність.

Синтетичні тести (без бази й моделі) перевіряють точний вибір основ проти повного перебору і порядок цілей.
Інтеграційні тести працюють на справжньому конвеєрі: гардероб, правила за умовами використання одягу, генератор,
модель C.
"""
import io
import itertools
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from capsules.engine.problem import Evaluation
from capsules.engine.universal import Occasion, UniversalSpec, select_bases

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="capsule-universal-media-")
try:
    from outfits.tests import MODEL_READY, make_export
except Exception:  # noqa: BLE001
    MODEL_READY = False


def _brute(entries, minima, n_max):
    """Повний перебір підмножин основ: максимум f, далі мінімум суми м'яких ключів, далі максимум суми p."""
    best = None
    for r in range(0, min(n_max, len(entries)) + 1):
        for comb in itertools.combinations(entries, r):
            f = len(comb) + sum(min(sum(1 for e in comb if g in e["sig"]), m) for g, m in enumerate(minima))
            soft = tuple(map(sum, zip(*[e["soft"] for e in comb]))) if comb else (0, 0)
            p = sum(e["p"] for e in comb)
            key = (-f, soft, -round(p, 9))
            if best is None or key < best:
                best = key
    return best


class SelectBasesTests(unittest.TestCase):
    """Точний вибір основ (select_bases) проти повного перебору; одна основа може входити в покриття кількох груп."""

    def test_matches_brute_force_on_random_instances(self):
        rng = random.Random(7)
        for _ in range(250):
            G = rng.randint(1, 3)
            minima = [rng.randint(1, 2) for _ in range(G)]
            entries = []
            for b in range(rng.randint(0, 7)):
                sig = frozenset(g for g in range(G) if rng.random() < 0.5)
                entries.append({"base": frozenset([f"b{b}"]), "sig": sig,
                                "soft": (rng.randint(0, 1), rng.randint(0, 2)), "p": rng.random()})
            n_max = rng.randint(1, 5)
            f, picks, soft, p = select_bases([dict(e) for e in entries], minima, n_max)
            expected = _brute(entries, minima, n_max)
            if not entries:
                self.assertEqual(f, 0)
                continue
            self.assertEqual((-f, soft), expected[:2])
            self.assertAlmostEqual(-p, expected[2], places=6)
            self.assertLessEqual(len(picks), n_max)
            self.assertEqual(len({e["base"] for e in picks}), len(picks))

    def test_one_base_closes_several_groups_without_increasing_n(self):
        both = {"base": frozenset(["a"]), "sig": frozenset([0, 1]), "soft": (0,), "p": 0.5}
        cold = {"base": frozenset(["b"]), "sig": frozenset([0]), "soft": (0,), "p": 0.9}
        f, picks, _, _ = select_bases([both, cold], [1, 1], 1)
        self.assertEqual(f, 1 + 2)                         # N = 1 і обидві умови покрито однією основою
        self.assertEqual([e["base"] for e in picks], [frozenset(["a"])])

    def test_dressy_minimum_is_part_of_n(self):
        entries = [{"base": frozenset([f"d{i}"]), "sig": frozenset([0]), "soft": (0,), "p": 0.5} for i in range(2)]
        entries += [{"base": frozenset([f"c{i}"]), "sig": frozenset(), "soft": (0,), "p": 0.9} for i in range(6)]
        f, picks, _, _ = select_bases(entries, [2], 6)
        self.assertEqual(len(picks), 6)                    # N = 6, а не 6 + 2
        self.assertEqual(sum(1 for e in picks if 0 in e["sig"]), 2)
        self.assertEqual(f, 6 + 2)


class SpecAndOrderTests(unittest.TestCase):
    """Перевірка постановки й порядок цілей у ключі порівняння наборів."""

    def test_spec_validation(self):
        from capsules.engine.requirements import season_condition
        c = (season_condition("summer"),)
        with self.assertRaises(ValueError):
            UniversalSpec(0, c, (Occasion("walk"),)).validate()
        with self.assertRaises(ValueError):
            UniversalSpec(2, c, (Occasion("walk"),), Occasion("dining"), 3).validate()      # K > N
        with self.assertRaises(ValueError):
            UniversalSpec(2, c, (Occasion("walk"),), None, 1).validate()                   # K без ситуації
        with self.assertRaises(ValueError):
            UniversalSpec(2, (), (Occasion("walk"),)).validate()
        UniversalSpec(2, c, (Occasion("walk"),), Occasion("dining"), 2).validate()

    def test_universality_is_after_size_and_context(self):
        def ev(n_items, soft, u, p=0.5):
            return Evaluation(frozenset(range(n_items)), 5, soft, p, universality=u)
        self.assertLess(ev(5, (0,), (3, 4)).key(), ev(6, (0,), (9, 30)).key())    # менше речей важливіше
        self.assertLess(ev(5, (0,), (3, 4)).key(), ev(5, (1,), (9, 30)).key())    # доречність важливіша
        self.assertLess(ev(5, (0,), (4, 4)).key(), ev(5, (0,), (3, 9)).key())     # більше основ - краще
        self.assertLess(ev(5, (0,), (4, 9), 0.1).key(), ev(5, (0,), (4, 8), 0.9).key())  # U перед сумісністю
        old = Evaluation(frozenset(range(3)), 2, (0,), 0.4)                         # без універсальності U
        self.assertEqual(old.key(), (-2, 3, (0,), (), -0.4))


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class UniversalPipelineTests(TestCase):
    """Справжній конвеєр: гардероб, правила за умовами використання одягу, генератор, модель C."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.profile = self.user.profile

    def solve(self, spec, **kw):
        from capsules.engine.universal import UniversalProblem, solve_universal
        pr = UniversalProblem(self.profile, spec, **{k: v for k, v in kw.items() if k in ("candidate_ids",)})
        return pr, solve_universal(pr, **{k: v for k, v in kw.items() if k == "max_items"})

    def conds(self):
        from capsules.engine.requirements import manual_condition
        return manual_condition(4, 10, "autumn"), manual_condition(16, 22, "autumn")

    def test_weather_conditions_covered_and_n_counts_distinct_bases(self):
        cold, warm = self.conds()
        pr, res = self.solve(UniversalSpec(2, (cold, warm), (Occasion("walk"),)))
        self.assertTrue(res.fully_covered, res.notes)
        self.assertEqual(len(res.outfits), 2)                                      # N = 2, не 2 × 2 умови
        self.assertEqual(len({o.base for o in res.outfits}), 2)
        for gi, ctx in ((0, pr.ctx_index[(0, 0)]), (1, pr.ctx_index[(0, 1)])):
            covering = [o for o in res.outfits if gi in o.groups]
            self.assertTrue(covering)
            for o in covering:                                                     # справді допустимий у цих умовах
                cand = self._candidate(pr, o.contexts[ctx])
                self.assertTrue(pr.admissible(ctx, cand))
                self.assertEqual(frozenset(i for i, r in o.contexts[ctx] if r in pr.base_roles), frozenset(o.base))

    def _candidate(self, pr, roles):
        from outfits.engine import outfit_generator as og
        structure = "B" if any(r == "full_body" for _, r in roles) else "A"
        return og.Candidate(structure, tuple(pr.items[i] for i, _ in roles), tuple(r for _, r in roles))

    def test_dressy_minimum_within_n(self):
        cold, warm = self.conds()
        pr, res = self.solve(UniversalSpec(3, (warm,), (Occasion("walk"),), Occasion("dining"), 2))
        self.assertTrue(res.fully_covered, res.notes)
        self.assertEqual(len(res.outfits), 3)
        dressy = [gi for gi, g in enumerate(pr.groups) if g.kind == "dressy"][0]
        self.assertGreaterEqual(sum(1 for o in res.outfits if dressy in o.groups), 2)

    def test_unmet_condition_is_not_full_even_if_n_reached(self):
        cold, warm = self.conds()
        from wardrobe.models import Item
        no_outer = [gid for gid, it in self._wardrobe().by_id.items()
                    if not Item.objects.filter(pk=it.pk, subcategory__name__in=["Пальто", "Куртка"]).exists()]
        pr, res = self.solve(UniversalSpec(2, (cold, warm), (Occasion("walk"),)), candidate_ids=no_outer)
        self.assertEqual(len(res.outfits), 2)                                      # N досягнуто
        cold_req = [r for r in res.requirements if r.kind == "weather"][0]
        self.assertEqual(cold_req.achieved, 0)                                     # холод без верхнього шару - ні
        self.assertFalse(res.fully_covered)
        self.assertLess(res.coverage, res.target)

    def _wardrobe(self):
        from outfits.services.items import build_wardrobe
        from wardrobe.digitization import config
        return build_wardrobe(self.profile, config.fashionclip_revision())

    def test_impossible_n_reports_partial(self):
        cold, warm = self.conds()
        pr, res = self.solve(UniversalSpec(20, (warm,), (Occasion("walk"),)))
        self.assertFalse(res.fully_covered)
        self.assertLess(len(res.outfits), 20)
        self.assertTrue(any("Досяжно" in n or "повніше" in n for n in res.notes), res.notes)

    def test_required_accessory_changes_capsule(self):
        cold, warm = self.conds()
        _, plain = self.solve(UniversalSpec(2, (warm,), (Occasion("walk"),)))
        pr, res = self.solve(UniversalSpec(2, (warm,), (Occasion("walk"),), accessories=("bag",)))
        self.assertFalse(plain.accessory_items)
        self.assertTrue(res.accessory_items)
        self.assertEqual(len(res.items), len(res.core_items) + len(res.accessory_items))
        for o in res.outfits:
            self.assertTrue(o.accessory_ids)
            self.assertFalse(o.missing_accessories)

    def test_coverage_is_monotone_and_limit_respected(self):
        from capsules.engine.universal import UniversalProblem
        cold, warm = self.conds()
        pr = UniversalProblem(self.profile, UniversalSpec(3, (cold, warm), (Occasion("walk"),), Occasion("dining"), 1))
        ids = sorted(i.id for i in pr.core)
        rng = random.Random(3)
        for _ in range(15):
            S = set(rng.sample(ids, rng.randint(0, 6)))
            extra = rng.choice(ids)
            self.assertLessEqual(pr.evaluate(S).coverage, pr.evaluate(S | {extra}).coverage)
        _, res = self.solve(UniversalSpec(4, (cold, warm), (Occasion("walk"),)), max_items=4)
        self.assertLessEqual(len(res.items), 4)

    def test_soft_context_not_traded_for_universality(self):
        """Порядок цілей: серед наборів однакового розміру з однаковим покриттям вибір за U відбувається лише
        між наборами з однаковими м'якими ключами (перевірено на справжніх оцінках набору)."""
        from capsules.engine.universal import UniversalProblem
        cold, warm = self.conds()
        pr = UniversalProblem(self.profile, UniversalSpec(2, (cold, warm), (Occasion("walk"),)))
        ids = sorted(i.id for i in pr.core)
        evs = [pr.evaluate(set(c)) for c in itertools.combinations(ids, 5)]
        full = [e for e in evs if e.coverage == pr.target]
        self.assertTrue(full)
        best = min(full, key=lambda e: e.key())
        self.assertEqual(best.soft, min(e.soft for e in full))                      # U не погіршив доречність

    def test_mixed_character_and_exclusion(self):
        from capsules.engine.requirements import season_condition
        spec = UniversalSpec(3, (season_condition("summer"),), (Occasion("walk"), Occasion("work")))
        pr, res = self.solve(spec)
        self.assertTrue(res.fully_covered, res.notes)
        work = [gi for gi, g in enumerate(pr.groups) if g.kind == "occasion"][0]
        self.assertTrue(any(work in o.groups for o in res.outfits))
        victim = res.core_items[0]
        pr2, res2 = self.solve(spec, candidate_ids=[i for i in pr.wardrobe.by_id if i != victim])
        self.assertNotIn(victim, res2.items)
        part = res.stats["participation"]
        self.assertEqual(set(part), set(res.core_items))
        self.assertTrue(all(v["outfits"] >= 1 for v in part.values()))
