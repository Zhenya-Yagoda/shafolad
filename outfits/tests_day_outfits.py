"""Календарне планування: один образ для кількох подій дня (multi_context і day_outfits).

Перевіряється:
- для однієї події поєднані обмеження збігаються з її власними, а run_group дає ті самі образи в тому самому порядку,
  що й recommendation.run (повна зворотна сумісність);
- знімні шари: у приміщенні без дороги вони вважаються знятими (а не забороненими), у приміщенні з дорогою й надворі
  образ перевіряється повністю; група лише з подій без дороги - без знімних речей;
- головний інваріант: кожен показаний образ проходить правила кожної події в її вигляді образу;
- статуси: impossible (доведено) і not_found (вибірка) розрізняються; пояснення конфлікту називає події;
- побажання не обходить правила; ключі ранжування групи для однієї події збігаються з чинними, контекстні
  ключі кількох подій складаються, ключі уподобань і використання - ні.
"""
import io
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from outfits.engine import context_rules as cr
from outfits.engine import multi_context as mc
from outfits.engine import outfit_generator as og
from outfits.services.recommendation import RecommendationRequest as R
from outfits.tests import MODEL_READY, make_export

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="day-outfits-test-media-")
DAY = date(2026, 11, 24)


class Base:
    def init_wardrobe(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        from outfits.services.engine import get_rules
        from outfits.services.items import build_wardrobe
        from wardrobe.digitization import config as digit_config
        self.rules = get_rules()
        self.cfg = self.rules.cfg
        self.w = build_wardrobe(self.user.profile, digit_config.fashionclip_revision())
        self.items = self.w.items

    def part(self, req, label="подія"):
        from outfits.services.recommendation import context_for
        ctx = context_for(req, self.rules)
        c = cr.build_constraints(self.items, ctx, self.rules.reference, self.cfg, self.w.confirmed_warmth,
                                 self.w.overrides)
        return mc.Part(ctx, c, label)

    def check_each_event(self, candidate, parts):
        strip = mc.group_strips(parts, self.cfg)
        for p in parts:
            v = mc.event_view(candidate, p.ctx, self.cfg, strip)
            self.assertTrue(p.constraints.accepts(v), (p.label, [i.code for i in candidate.items], candidate.roles))
            self.assertEqual(p.constraints.violations(v), [], p.label)


WORK = R("work", DAY, 1, 5, venue="indoor_commute")
ONLINE = R("meeting", DAY, None, None, venue="indoor")
COLD_WALK = R("walk", DAY, -1, 3, venue="outdoor")


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class CombineTests(Base, TestCase):
    """Без моделі C: лише правила й генератор."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.init_wardrobe()

    def test_single_event_equivalent(self):
        sample, _ = og.sample_candidates(self.items, self.rules.structure, 400, 7)
        for req in (WORK, ONLINE, COLD_WALK, R("work", DAY, 4, 8, formality=3, venue="indoor_commute"),
                    R("dining", DAY, 14, 20), R("walk", DAY, 26, 31, venue="outdoor")):
            p = self.part(req)
            combined = mc.combine([p], self.cfg)
            own_rf = p.constraints.role_filter or (lambda i, r: True)
            own_cf = p.constraints.candidate_filter or (lambda c: True)
            for item in self.items:
                for role in item.roles:
                    self.assertEqual(combined.role_filter(item, role), own_rf(item, role), (req.event, item.code, role))
            self.assertEqual(combined.require_slots, p.constraints.require_slots)
            for c in sample:
                self.assertEqual(combined.candidate_filter(c), own_cf(c), req.event)
                self.assertEqual(combined.accepts(c), p.constraints.accepts(c), req.event)
                self.assertEqual(combined.violations(c), p.constraints.violations(c))

    def test_event_view_semantics(self):
        coat = next(i for i in self.items if i.code == "coat")
        top = next(i for i in self.items if i.code == "tshirt")
        c = og.Candidate("top_bottom", (top, coat), ("top", "outer"))
        for req, removed in ((WORK, False), (COLD_WALK, False), (ONLINE, True)):
            v = mc.event_view(c, self.part(req).ctx, self.cfg)
            self.assertEqual(v.roles, ("top",) if removed else ("top", "outer"), req.venue)

    def test_indoor_without_commute_plus_cold_walk(self):
        parts = [self.part(WORK, "Робота"), self.part(ONLINE, "Онлайн"), self.part(COLD_WALK, "Прогулянка")]
        naive = lambda i, r: all(p.constraints.role_filter(i, r) for p in parts)
        self.assertFalse(any(naive(i, "outer") for i in self.items if "outer" in i.roles))   
        combined = mc.combine(parts, self.cfg)
        self.assertIn("outer", combined.require_slots)
        self.assertTrue(any(combined.role_filter(i, "outer") for i in self.items if "outer" in i.roles))
        r = og.generate(self.items, self.rules.structure, lambda cs: [0.0] * len(cs), top_n=None,
                        max_candidates=3000, seed=42, **combined.generator_kwargs())
        self.assertTrue(r.outfits)
        for o in r.outfits:
            self.assertIn("outer", o.candidate.roles)
            self.check_each_event(o.candidate, parts)

    def test_removable_items_follow_only_events_that_wear_them(self):
        parts = [self.part(WORK, "Робота"), self.part(ONLINE, "Онлайн")]
        combined = mc.combine(parts, self.cfg)
        for item in self.items:
            if "outer" in item.roles:
                self.assertEqual(combined.role_filter(item, "outer"), parts[0].constraints.role_filter(item, "outer"))

    def test_only_indoor_events_have_no_removable_items(self):
        parts = [self.part(ONLINE, "Онлайн"), self.part(R("home", DAY, venue="indoor"), "Дім")]
        combined = mc.combine(parts, self.cfg)
        for item in self.items:
            for role in item.roles:
                if cr.is_removable(item, role, self.cfg):
                    self.assertFalse(combined.role_filter(item, role), (item.code, role))

    def test_conflicts_name_events_for_empty_roles(self):
        parts = [self.part(R("walk", DAY, -20, -15, venue="outdoor"), "Мороз"),
                 self.part(R("walk", DAY, 32, 36, venue="outdoor"), "Спека")]
        combined = mc.combine(parts, self.cfg)
        from outfits.engine import recommend as rc
        pools = rc.role_pools(self.items, combined)
        empty = [r for r in ("top", "bottom", "full_body", "shoes") if pools[r] == 0]
        found = mc.conflicts(self.items, parts, self.cfg, empty)
        self.assertEqual({role for role, _, _ in found}, set(empty))
        for role, a, b in found:
            self.assertIn(a, ("Мороз", "Спека", "Мороз, Спека"))


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class RunGroupTests(Base, TestCase):
    """З моделлю C: збіг з «Образами» для однієї події, головний інваріант, статуси й побажання."""

    def setUp(self):
        self.init_wardrobe()
        self.profile = self.user.profile

    def group(self, *pairs, **kw):
        from outfits.services.day_outfits import GroupEvent, run_group
        return run_group(self.profile, [GroupEvent(req, label) for req, label in pairs], **kw)

    @staticmethod
    def sig(o):
        return (tuple(sorted(p.item.pk for p in o.items)), tuple(p.role for p in o.items),
                tuple(p.removable for p in o.items), o.keys.get("stream"))

    def test_single_event_same_as_run(self):
        from outfits.services.recommendation import MODE_LEXICOGRAPHIC, run
        for req in (WORK, ONLINE, COLD_WALK, R("dining", DAY, 14, 20), R("walk", DAY, 18, 24, venue="outdoor"),
                    R("interview", DAY, 6, 10)):
            a = run(self.profile, req, mode=MODE_LEXICOGRAPHIC)
            b = self.group((req, "x"))
            self.assertEqual([self.sig(o) for o in a.outfits], [self.sig(o) for o in b.outfits], req.event)
            for oa, ob in zip(a.outfits, b.outfits):
                self.assertEqual({k: v for k, v in oa.keys.items() if k != "stream"},
                                 {k: v for k, v in ob.keys.items() if k != "stream"})
                self.assertEqual(oa.notes, ob.notes)

    def assert_invariant(self, result, reqs):
        parts = [self.part(r, l) for r, l in reqs]
        self.assertEqual(result.status, "ok", result.reasons)
        self.assertTrue(result.outfits)
        keys = {k: i for k, i in self.w.by_id.items()}
        by_pk = {i.pk: k for k, i in keys.items()}
        engine_items = {i.id: i for i in self.items}
        for o in result.outfits:
            c = og.Candidate("?", tuple(engine_items[by_pk[p.item.pk]] for p in o.items), tuple(p.role for p in o.items))
            self.check_each_event(c, parts)

    def test_scenarios_each_event_rules_hold(self):
        scenarios = [
            [(WORK, "Робота"), (ONLINE, "Онлайн"), (COLD_WALK, "Прогулянка")],
            [(R("work", DAY, 14, 18, venue="indoor_commute"), "Робота"), (R("walk", DAY, 16, 20, venue="outdoor"), "Прогулянка")],
            [(R("work", DAY, 4, 8, formality=3, venue="indoor_commute"), "Робота"), (R("walk", DAY, 4, 8, venue="outdoor"), "Прогулянка")],
            [(R("work", DAY, -2, 2, venue="indoor_commute"), "Ранок"), (R("dining", DAY, 8, 12, venue="indoor_commute"), "Вечір")],
        ]
        for reqs in scenarios:
            self.assert_invariant(self.group(*reqs), reqs)

    def test_only_home_events_without_removable(self):
        r = self.group((ONLINE, "Онлайн"), (R("home", DAY, venue="indoor"), "Дім"))
        self.assertEqual(r.status, "ok")
        self.assertFalse(any(p.removable for o in r.outfits for p in o.items))
        self.assertFalse(any(p.role == "outer" for o in r.outfits for p in o.items))

    def test_impossible_after_full_enumeration(self):
        r = self.group((R("walk", DAY, -20, -15, venue="outdoor"), "Мороз"), (R("walk", DAY, 32, 36, venue="outdoor"), "Спека"))
        self.assertEqual(r.status, "impossible")
        self.assertIn(r.generation_mode, ("empty", "exhaustive"))                  # не вибірка
        self.assertFalse(r.outfits)
        self.assertTrue(r.reasons)
        self.assertTrue(r.conflicts)
        for t in r.reasons:
            self.assertTrue("Мороз" in t or "Спека" in t, t)
        self.assertTrue(any("Мороз" in t and "Спека" in t for t in r.reasons), r.reasons)   # пару названо

    def test_sampled_empty_is_not_impossible(self):
        from outfits.engine import recommend as rc
        empty = rc.Recommendation([], 0, "empty", [], {"enumeration_abandoned": 1})
        with mock.patch.object(rc, "recommend", return_value=empty):
            r = self.group((WORK, "Робота"), (COLD_WALK, "Прогулянка"))
        self.assertEqual(r.status, "not_found")
        self.assertNotIn("неможлив", " ".join(r.reasons).lower())
        self.assertIn("не означає, що його немає", " ".join(r.reasons))

    def test_preferred_item_kept_and_rules_not_bypassed(self):
        from outfits.services.day_outfits import Preference
        from wardrobe.models import Item
        dress = Item.objects.get(profile=self.profile, subcategory__name="Сукня")
        r = self.group((R("dining", DAY, 14, 20), "Ресторан"), preference=Preference(item_pk=dress.pk))
        self.assertEqual(r.status, "ok", r.reasons)
        for o in r.outfits:
            self.assertIn(dress.pk, [p.item.pk for p in o.items])
            self.assertFalse({"top", "bottom"} & {p.role for p in o.items})
        sandals = Item.objects.get(profile=self.profile, subcategory__name="Босоніжки")
        r = self.group((WORK, "Робота"), (R("walk", DAY, -8, -4, venue="outdoor"), "Прогулянка в мороз"),
                       preference=Preference(item_pk=sandals.pk))
        self.assertEqual(r.status, "impossible")
        self.assertIn("Прогулянка в мороз", r.reasons[0])
        self.assertFalse(r.outfits)

    def test_multi_role_item_any_allowed_role(self):
        """Светр (top|mid): побажання не закріплює одну роль - річ є в кожному образі в одній зі своїх дозволених
        ролей, правила кожної події виконуються, обмеження повторів на бажану річ не діє."""
        from outfits.services.day_outfits import Preference
        from wardrobe.models import Item
        sweater = Item.objects.get(profile=self.profile, subcategory__name="Светр")
        reqs = [(R("walk", DAY, 6, 10, venue="outdoor"), "Прогулянка"), (WORK, "Робота")]
        r = self.group(*reqs, preference=Preference(item_pk=sweater.pk))
        self.assert_invariant(r, reqs)
        roles = set()
        for o in r.outfits:
            mine = [p.role for p in o.items if p.item.pk == sweater.pk]
            self.assertEqual(len(mine), 1)
            roles.add(mine[0])
        self.assertTrue(roles <= {"top", "mid"})
        self.assertGreater(len(r.outfits), self.rules.cfg.get("diversity_max_item_repeats") or 0)

    def test_group_must_be_one_day(self):
        from datetime import timedelta
        with self.assertRaisesMessage(ValueError, "одного календарного дня"):
            self.group((WORK, "Робота"), (R("walk", DAY + timedelta(days=1), 2, 6, venue="outdoor"), "Завтра"))

    def test_foreign_item_and_base_type(self):
        from outfits.services.day_outfits import BASE_DRESS, BASE_SEPARATES, Preference
        from wardrobe.models import Item
        other = User.objects.create_user(email="other@example.net", password="S3cure-pass-123")
        from capsules.tests_ratings import make_items
        foreign = make_items(other.profile, 1)[0]
        r = self.group((WORK, "Робота"), preference=Preference(item_pk=foreign.pk))
        self.assertEqual(r.status, "impossible")
        self.assertIn("недоступна", r.reasons[0])
        r = self.group((R("dining", DAY, 14, 20), "Ресторан"), preference=Preference(base=BASE_DRESS))
        self.assertTrue(r.outfits)
        self.assertTrue(all("full_body" in {p.role for p in o.items} for o in r.outfits))
        r = self.group((R("dining", DAY, 14, 20), "Ресторан"), preference=Preference(base=BASE_SEPARATES))
        self.assertTrue(r.outfits)
        self.assertFalse(any("full_body" in {p.role for p in o.items} for o in r.outfits))


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class PreferenceVariantTests(Base, TestCase):
    """Без моделі C: варіанти побажання для речі з кількома ролями."""

    def setUp(self):
        self.init_wardrobe()

    def test_one_variant_per_allowed_role_with_pinned_role(self):
        from outfits.services.day_outfits import Preference, _preference_variants
        from wardrobe.models import Item
        sweater = Item.objects.get(profile=self.user.profile, subcategory__name="Светр")
        key = sweater.external_ref.external_id
        target = next(i for i in self.items if i.id == key)
        parts = [self.part(R("walk", DAY, 6, 10, venue="outdoor"), "Прогулянка")]
        combined = mc.combine(parts, self.cfg)
        variants, problem, name = _preference_variants(Preference(item_pk=sweater.pk), self.w, mc, parts, combined,
                                                       self.cfg)
        self.assertEqual(problem, "")
        allowed = [r for r in target.roles if combined.role_filter(target, r)]
        self.assertEqual([v.role for v in variants], allowed)
        self.assertEqual(set(target.roles), {"top", "mid"})
        other_top = next(i for i in self.items if i.code == "tshirt")
        for v in variants:
            for role in target.roles:
                self.assertEqual(v.role_filter(target, role), role == v.role)
            self.assertFalse(v.role_filter(other_top, v.role) and v.role in ("top", "mid"))
            if v.role in ("top", "bottom"):
                self.assertFalse(v.role_filter(next(i for i in self.items if i.code == "dress"), "full_body"))
        jeans = next(i for i in self.items if i.code == "jeans")
        as_top = og.Candidate("top_bottom", (target, jeans), ("top", "bottom"))
        as_mid = og.Candidate("top_bottom", (other_top, target, jeans), ("top", "mid", "bottom"))
        by_role = {v.role: v for v in variants}
        if "top" in by_role:
            self.assertTrue(by_role["top"].candidate_filter(as_top))
            self.assertFalse(by_role["top"].candidate_filter(as_mid))
        if "mid" in by_role:
            self.assertTrue(by_role["mid"].candidate_filter(as_mid))
            self.assertFalse(by_role["mid"].candidate_filter(as_top))

    def test_rules_still_apply_to_pinned_item(self):
        from outfits.services.day_outfits import Preference, _preference_variants
        from wardrobe.models import Item
        sandals = Item.objects.get(profile=self.user.profile, subcategory__name="Босоніжки")
        parts = [self.part(R("walk", DAY, -8, -4, venue="outdoor"), "Мороз")]
        combined = mc.combine(parts, self.cfg)
        variants, problem, _ = _preference_variants(Preference(item_pk=sandals.pk), self.w, mc, parts, combined,
                                                    self.cfg)
        self.assertEqual(variants, [])
        self.assertIn("Мороз", problem)


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class GroupRankingTests(Base, TestCase):
    """Ключі групи: для однієї події - як чинні; для кількох - умовні складаються, уподобання й використання - ні."""

    def setUp(self):
        self.init_wardrobe()

    def inputs(self, req):
        import dataclasses
        from outfits.services.recommendation import _ranking_inputs, context_for, venue_key_of
        ctx = context_for(req, self.rules)
        inp, _ = _ranking_inputs(self.user.profile, self.w, ctx, venue_key_of(ctx), self.rules)
        return inp, ctx

    def outfits(self, n=150):
        sample, _ = og.sample_candidates(self.items, self.rules.structure, n, 11)
        return [og.ScoredOutfit(c, float(k % 7) - 3.0) for k, c in enumerate(sample)]

    def test_single_event_keys_equal_current(self):
        from outfits.services import ranking as rk
        from outfits.services.day_outfits import group_rankers
        for req in (COLD_WALK, WORK, R("walk", DAY, 26, 31, venue="outdoor"), R("dining", DAY, 14, 20)):
            inp, ctx = self.inputs(req)
            model_fn, sort_fn, describe = group_rankers([(inp, lambda c, ctx=ctx: mc.event_view(c, ctx, self.cfg))], inp)
            for o in self.outfits():
                self.assertEqual(model_fn(o), rk.model_key(o, inp))
                self.assertEqual(sort_fn(o), rk.sort_key(o, inp))
                self.assertEqual(describe(o), rk.describe_keys(o, inp))

    def test_context_keys_add_preference_and_wear_do_not(self):
        import dataclasses
        from outfits.services import ranking as rk
        from outfits.services.day_outfits import group_rankers
        hot, hot_ctx = self.inputs(R("walk", DAY, 27, 33, venue="outdoor"))
        rain_ctx = dataclasses.replace(hot_ctx, rain=True)
        rain = dataclasses.replace(hot, ctx=rain_ctx)
        views = [(hot, lambda c: c), (rain, lambda c: c)]
        model_fn, sort_fn, describe = group_rankers(views, hot)
        for o in self.outfits():
            d = describe(o)
            w1, w2 = rk.weather_key(o.candidate, hot), rk.weather_key(o.candidate, rain)
            self.assertEqual(d["weather"], tuple(a + b for a, b in zip(w1, w2)))
            self.assertEqual(d["precipitation"], rk.precipitation_key(o.candidate, rain))   # дощ лише в одній події
            self.assertEqual(d["preferences"], rk.preference_key(o.candidate, hot))
            self.assertEqual(d["wear_mean"], round(rk.wear_key(o.candidate, hot), 3))
            self.assertEqual(sort_fn(o)[4], rk.preference_key(o.candidate, hot))

    def test_select_recommendations_defaults_unchanged(self):
        from outfits.services import ranking as rk
        inp, _ = self.inputs(COLD_WALK)
        scored = self.outfits(300)
        a = rk.select_recommendations(scored, inp, 8, 2, start=50)
        b = rk.select_recommendations(scored, inp, 8, 2, start=50, model_key_fn=rk.model_key, sort_key_fn=rk.sort_key)
        self.assertEqual([id(o) for o in a[0]], [id(o) for o in b[0]])
        self.assertEqual(a[1:], b[1:])
        c = rk.select_recommendations(scored, inp, 8, 2, start=50, exempt_ids=set())
        self.assertEqual([id(o) for o in a[0]], [id(o) for o in c[0]])

    def test_exempt_item_not_limited_by_repeats(self):
        from outfits.services import ranking as rk
        inp, _ = self.inputs(COLD_WALK)
        shoes = next(i for i in self.items if i.code == "sneakers")
        scored = [o for o in self.outfits(600) if shoes.id in {i.id for i in o.candidate.items}]
        limited = rk.select_recommendations(scored, inp, 8, 2, start=50)[0]
        free = rk.select_recommendations(scored, inp, 8, 2, start=50, exempt_ids={shoes.id})[0]
        self.assertLessEqual(len(limited), 3)                     # кросівки в кожному образі - ліміт повторів
        self.assertGreater(len(free), len(limited))
