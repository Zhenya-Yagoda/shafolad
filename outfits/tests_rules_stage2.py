"""Жорсткі правила за умовами використання одягу на наявних характеристиках речей (без моделі C і без бази даних).

Речі будуються з таблиці ролей; правила й довідник ті самі, що використовує застосунок. Кожен сценарій підібрано
так, щоб інші правила (сезон, формальність, взуття) не заважали перевіряти потрібну умову. Допоміжна функція
check() у кожному сценарії додатково перевіряє, що фільтри генератора й незалежна перевірка violations() дають
однаковий результат.
"""
import unittest
from datetime import date

from outfits.engine import context_rules as cr
from outfits.engine import outfit_generator as og
from outfits.services.engine import get_rules


def rules():
    """Правила застосунку: конфігурація, довідник підкатегорій і таблиця ролей."""
    return get_rules()


def item(code, ident=None):
    """Предмет із таблиці ролей; id за замовчуванням збігається з кодом."""
    spec = rules().roles[code]
    return og.make_item(ident or code, spec, polyvore_type=spec.polyvore_type)


def candidate(*pairs):
    """pairs: (код, роль) або (код, роль, id)."""
    items, roles = [], []
    for p in pairs:
        items.append(item(p[0], p[2] if len(p) > 2 else None))
        roles.append(p[1])
    return og.Candidate("A" if "bottom" in roles else "B", tuple(items), tuple(roles))


def build(cand, *, t_low=None, t_high=None, f=None, venue="outdoor", commute=False, day=None, warmth=None,
          overrides=None):
    """Обмеження для образу за заданих умов використання; якщо t_high не задано, береться t_low."""
    r = rules()
    ctx = cr.ContextInput(formality=f, venue=venue, t_low=t_low, t_high=t_high if t_high is not None else t_low,
                          commute=commute, day=day)
    return cr.build_constraints(list(cand.items), ctx, r.reference, r.cfg, warmth or {}, overrides or {})


def check(cand, **kwargs):
    """(пройшов фільтри генератора, перелік порушень за незалежною перевіркою).

    Для кожного сценарію перевіряється узгодженість: фільтри генератора (role_filter, require_slots,
    candidate_filter) пропускають образ тоді й лише тоді, коли незалежна перевірка violations() не знаходить порушень.
    """
    con = build(cand, **kwargs)
    ok = all(con.role_filter(i, role) for i, role in zip(cand.items, cand.roles)) \
        and set(con.require_slots) <= set(cand.roles) and con.candidate_filter(cand)
    violations = con.violations(cand)
    assert ok == (not violations), ("генерація і незалежна перевірка розходяться", ok, violations,
                                     [(i.code, r) for i, r in zip(cand.items, cand.roles)], kwargs)
    return ok, violations


SUMMER = [("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes")]
WINTER = [("tshirt", "top"), ("sweater", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes")]


class HeadwearTests(unittest.TestCase):
    """Головні убори за підтвердженим утепленням: межа T_low і вимога верхнього шару."""

    def test_light_panama_summer_without_outer(self):
        ok, v = check(candidate(*SUMMER, ("hat", "accessory")), t_low=22, t_high=27, warmth={"hat": 1})
        self.assertTrue(ok, v)

    def test_medium_hat_with_outer_at_8(self):
        ok, v = check(candidate(*WINTER, ("jacket", "outer"), ("hat", "accessory")), t_low=8, t_high=10,
                      warmth={"hat": 2, "sweater": 2, "jacket": 2})
        self.assertTrue(ok, v)

    def test_medium_hat_rejected_at_15(self):
        ok, v = check(candidate(*WINTER, ("jacket", "outer"), ("hat", "accessory")), t_low=15, t_high=17,
                      warmth={"hat": 2, "sweater": 2, "jacket": 2})
        self.assertFalse(ok)
        self.assertTrue(any("для його утеплення" in x for x in v), v)

    def test_warm_hat_requires_outer(self):
        cand = candidate(("tshirt", "top"), ("hoodie", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                         ("hat", "accessory"))
        ok, v = check(cand, t_low=12, t_high=12, warmth={"hat": 3})     # 12 °C: поза межею 6 °C теж
        self.assertFalse(ok)
        ok, v = check(cand, t_low=5, t_high=8, warmth={"hat": 2})
        self.assertFalse(ok)
        self.assertTrue(any("потребує верхнього шару" in x for x in v), v)

    def test_warm_hat_with_proper_outer_at_minus5(self):
        cand = candidate(*WINTER, ("coat", "outer"), ("hat", "accessory"))
        ok, v = check(cand, t_low=-5, t_high=-1, warmth={"hat": 3, "sweater": 3, "coat": 3})
        self.assertTrue(ok, v)

    def test_outer_without_hat_is_fine(self):
        ok, v = check(candidate(*WINTER, ("jacket", "outer")), t_low=8, t_high=10, warmth={"sweater": 2, "jacket": 2})
        self.assertTrue(ok, v)

    def test_unconfirmed_hat_keeps_previous_behaviour(self):
        ok, v = check(candidate(*SUMMER, ("hat", "accessory")), t_low=22, t_high=27)
        self.assertTrue(ok, v)                                              # не вважається автоматично теплою


class ScarfTests(unittest.TestCase):
    """Шарфи за підтвердженим утепленням: правило замість групової межі й вимога верхнього шару."""

    def test_light_scarf_without_outer_overrides_group_limit(self):
        cand = candidate(*SUMMER, ("scarf", "accessory"))
        self.assertTrue(check(cand, t_low=23, t_high=27, warmth={"scarf": 1})[0])
        self.assertFalse(check(cand, t_low=23, t_high=27)[0])               # без утеплення: групова межа 22 °C

    def test_medium_scarf_without_outer_at_10(self):
        # Шарф утеплення 2 потребує outer.
        cand = candidate(("tshirt", "top"), ("sweater", "mid"), ("jeans", "bottom"), ("sneakers", "shoes"),
                         ("scarf", "accessory"))
        ok, v = check(cand, t_low=10, t_high=14, warmth={"scarf": 2, "sweater": 2})
        self.assertFalse(ok)
        self.assertTrue(any("потребує верхнього шару" in x for x in v), v)

    def test_medium_scarf_rejected_at_19(self):
        cand = candidate(*SUMMER, ("scarf", "accessory"))
        self.assertFalse(check(cand, t_low=19, t_high=24, warmth={"scarf": 2})[0])

    def test_warm_scarf_needs_outer(self):
        base = [("tshirt", "top"), ("sweater", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                ("scarf", "accessory")]
        ok, v = check(candidate(*base), t_low=5, t_high=8, warmth={"scarf": 3, "sweater": 3})
        self.assertFalse(ok)
        self.assertTrue(any("потребує верхнього шару" in x for x in v), v)
        ok, v = check(candidate(*base, ("jacket", "outer")), t_low=5, t_high=8,
                      warmth={"scarf": 3, "sweater": 3, "jacket": 2})
        self.assertTrue(ok, v)


class BlazerLayerTests(unittest.TestCase):
    """Піджак над внутрішнім шаром: шар з утепленням напевно 3 під піджаком не допускається."""

    def blazer_over(self, code, warmth):
        cand = candidate(("tshirt", "top"), (code, "mid"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer"))
        return check(cand, t_low=20, t_high=22, warmth=warmth)      # туфлі допустимі за T_low >= 15 °C

    def test_thin_sweater_under_blazer_allowed(self):
        self.assertTrue(self.blazer_over("sweater", {"sweater": 2, "blazer": 1})[0])

    def test_turtleneck_under_blazer_allowed(self):
        cand = candidate(("turtleneck", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer"))
        self.assertTrue(check(cand, t_low=20, t_high=22, warmth={"turtleneck": 2, "blazer": 1})[0])

    def test_sweatshirt_hoodie_thick_sweater_under_blazer_rejected(self):
        for code in ("sweatshirt", "hoodie", "sweater"):
            ok, v = self.blazer_over(code, {code: 3, "blazer": 1})
            self.assertFalse(ok, code)
            self.assertTrue(any("під піджаком" in x for x in v), (code, v))

    def test_warm_item_under_blazer_as_mid_rejected(self):
        for code in ("sweatshirt", "hoodie", "sweater"):
            cand = candidate((code, "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
            ok, v = check(cand, t_low=20, t_high=22, warmth={code: 3, "blazer": 1})
            self.assertFalse(ok, code)
            self.assertTrue(any("під піджаком" in x for x in v), (code, v))
        cand = candidate(("sweater", "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        self.assertTrue(check(cand, t_low=20, t_high=22, warmth={"sweater": 2, "blazer": 1})[0])

    def test_unconfirmed_sweater_range_gets_benefit_of_doubt(self):
        self.assertTrue(self.blazer_over("sweater", {"blazer": 1})[0])

    def test_sweatshirt_with_winter_jacket_allowed(self):
        cand = candidate(("tshirt", "top"), ("sweatshirt", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                         ("jacket", "outer"))
        self.assertTrue(check(cand, t_low=2, t_high=6, warmth={"sweatshirt": 3, "jacket": 3})[0])


class FormalityByVenueTests(unittest.TestCase):
    """Підйом формальності структурним шаром залежно від місця події й ролі шару."""

    def test_blazer_mid_lifts_indoors(self):
        cand = candidate(("tshirt", "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        self.assertTrue(check(cand, f=2, venue="indoor")[0])

    TEMPS = {"температуру задано": dict(t_low=20, t_high=22), "температури немає": {}}

    def test_blazer_outer_does_not_lift_with_commute(self):
        # Знімний зовнішній шар не підвищує формальність незалежно від наявності температур.
        cand = candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer"))
        for label, temps in self.TEMPS.items():
            with self.subTest(label):
                ok, v = check(cand, f=2, venue="indoor", commute=True, warmth={"blazer": 1}, **temps)
                self.assertFalse(ok)
                self.assertTrue(any("формальність" in x for x in v), v)

    def test_structured_layer_lift_by_role(self):
        # Правило стосується структурованих шарів (піджак, жилет з f_max >= 2), а не лише піджака.
        # Жилет з утепленням 1 допускається лише як середній шар, тому для обох ролей береться утеплення 2.
        for code, w in (("blazer", 1), ("vest", 2)):
            outer = candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), (code, "outer"))
            mid = candidate(("tshirt", "top"), (code, "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
            for label, temps in self.TEMPS.items():
                with self.subTest(code=code, temps=label):
                    self.assertFalse(check(outer, f=2, venue="indoor", commute=True, warmth={code: w}, **temps)[0])
                    self.assertTrue(check(mid, f=2, venue="indoor", commute=True, warmth={code: w}, **temps)[0])
                    self.assertTrue(check(outer, f=2, venue="outdoor", warmth={code: w}, **temps)[0])

    def test_blazer_outer_lifts_outdoors(self):
        cand = candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer"))
        self.assertTrue(check(cand, t_low=20, t_high=22, f=2, venue="outdoor", warmth={"blazer": 1})[0])

    def test_commute_formality_consistent_in_filter_violations_explain_passed(self):
        """Знімний піджак outer у приміщенні з дорогою не підвищує формальність ні в перевірці, ні в поясненнях."""
        for label, temps in self.TEMPS.items():
            with self.subTest(label):
                self._commute_consistency(dict(f=2, venue="indoor", commute=True, warmth={"blazer": 1}, **temps))

    def _commute_consistency(self, kwargs):
        cand = candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer"))
        con = build(cand, **kwargs)
        self.assertFalse(con.candidate_filter(cand))
        self.assertTrue(any("формальність" in x for x in con.violations(cand)))
        self.assertFalse(any("піднято до рівня 2" in x for x in con.explain(cand)))
        passed = " ".join(con.passed(cand))
        self.assertNotIn("підняв верх до рівня 2", passed)
        self.assertIn("f* = 1", passed)
        # Для контролю: той самий піджак як mid у тому ж контексті підвищує формальність усюди однаково.
        mid = candidate(("tshirt", "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        con = build(mid, **kwargs)
        self.assertTrue(con.candidate_filter(mid))
        self.assertFalse(con.violations(mid))
        self.assertTrue(any("піднято до рівня 2" in x for x in con.explain(mid)))
        self.assertIn("f* = 2", " ".join(con.passed(mid)))

    def test_blazer_never_reaches_level_3(self):
        cand = candidate(("tshirt", "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        self.assertFalse(check(cand, f=3, venue="indoor")[0])


class ShoesColdLimitTests(unittest.TestCase):
    """Нижня температурна межа туфель (cold_limit = 15 °C у довіднику підкатегорій)."""

    def test_shoes_cold_limit_14_and_15(self):
        cand = candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"))
        ok, v = check(cand, t_low=14, t_high=20)
        self.assertFalse(ok)
        self.assertTrue(any("Туфлі" in x for x in v), v)
        ok, v = check(cand, t_low=15, t_high=20)
        self.assertTrue(ok, v)


class FrostLayerTests(unittest.TestCase):
    """Правило морозу: верхньому одягу середнього утеплення потрібен теплий внутрішній шар."""

    def test_medium_mid_is_not_a_warm_inner_layer(self):
        cand = candidate(("tshirt", "top"), ("cardigan", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                         ("raincoat", "outer"))
        ok, v = check(cand, t_low=-5, t_high=-1)
        self.assertFalse(ok)
        self.assertTrue(any("мороз" in x for x in v), v)

    def test_warm_mid_with_medium_outer_passes(self):
        cand = candidate(("tshirt", "top"), ("sweater", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                         ("raincoat", "outer"))
        self.assertTrue(check(cand, t_low=-5, t_high=-1, warmth={"sweater": 3})[0])


class SeasonTests(unittest.TestCase):
    """Сезонні позначки речі та допуск зимових речей у холодний день поза сезоном дати."""

    WINTER_ONLY = {"coat": {"seasons": ["winter"]}}

    def coat_outfit(self):
        return candidate(*WINTER, ("coat", "outer"))

    def test_cold_spring_day_allows_winter_item(self):
        ok, v = check(self.coat_outfit(), t_low=2, t_high=6, day=date(2026, 4, 15), overrides=self.WINTER_ONLY,
                      warmth={"sweater": 2, "coat": 3})
        self.assertTrue(ok, v)

    def test_mild_spring_day_rejects_winter_only_item(self):
        ok, v = check(self.coat_outfit(), t_low=10, t_high=14, day=date(2026, 4, 15), overrides=self.WINTER_ONLY,
                      warmth={"sweater": 2, "coat": 3})
        self.assertFalse(ok)
        self.assertTrue(any("не для сезону" in x for x in v), v)

    def test_no_temperature_means_no_cold_override(self):
        ok, v = check(self.coat_outfit(), day=date(2026, 4, 15), overrides=self.WINTER_ONLY)
        self.assertFalse(ok)

    def test_overrides_are_not_modified(self):
        overrides = {"coat": {"seasons": ["winter"]}}
        check(self.coat_outfit(), t_low=2, t_high=6, day=date(2026, 4, 15), overrides=overrides)
        self.assertEqual(overrides, {"coat": {"seasons": ["winter"]}})



# ---------------- Шарфи утеплення 2 і жилети ----------------

SHIRT_JEANS = [("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes")]


class Stage21ScarfTests(unittest.TestCase):
    """Шарфи з різним підтвердженим утепленням за різних T_low, з верхнім одягом і без нього."""

    def scarf(self, t_low, t_high, w=None, outer=None):
        pairs = list(SHIRT_JEANS) + ([(outer, "outer")] if outer else []) + [("scarf", "accessory")]
        warmth = {} if w is None else {"scarf": w}
        if outer:
            warmth[outer] = 2
        return check(candidate(*pairs), t_low=t_low, t_high=t_high, warmth=warmth)

    def test_1_light_scarf_15_without_outer(self):
        self.assertTrue(self.scarf(15, 17, 1)[0])

    def test_2_medium_scarf_12_without_outer_rejected(self):
        ok, v = self.scarf(12, 16, 2)
        self.assertFalse(ok)
        self.assertTrue(any("потребує верхнього шару" in x for x in v), v)

    def test_3_medium_scarf_12_with_outer(self):
        ok, v = self.scarf(12, 16, 2, outer="jacket")
        self.assertTrue(ok, v)

    def test_4_medium_scarf_18_rejected(self):
        self.assertFalse(self.scarf(18, 20, 2, outer="jacket")[0])

    def test_5_warm_scarf_5_without_outer_rejected(self):
        self.assertFalse(self.scarf(5, 8, 3)[0])

    def test_6_warm_scarf_5_with_outer(self):
        ok, v = self.scarf(5, 8, 3, outer="jacket")
        self.assertTrue(ok, v)

    def test_7_unconfirmed_scarf_keeps_stage2_behaviour(self):
        self.assertTrue(self.scarf(15, 17)[0])                  # групова межа 22 °C, outer не потрібен
        self.assertFalse(self.scarf(23, 27)[0])


class Stage21VestTests(unittest.TestCase):
    """Жилет як середній і як верхній шар з різним підтвердженим утепленням."""

    def vest(self, vest_w, outer=None, outer_w=2, role="mid", t_low=8, t_high=12):
        pairs = list(SHIRT_JEANS) + [("vest", role)] + ([(outer, "outer")] if outer else [])
        warmth = {} if vest_w is None else {"vest": vest_w}
        if outer:
            warmth[outer] = outer_w
        return check(candidate(*pairs), t_low=t_low, t_high=t_high, warmth=warmth)

    def test_8_light_vest_mid_under_jacket(self):
        self.assertTrue(self.vest(1, "jacket")[0])

    def test_9_medium_vest_mid_under_jacket(self):
        self.assertTrue(self.vest(2, "jacket")[0])

    def test_10_warm_vest_mid_under_warm_jacket_rejected(self):
        ok, v = self.vest(3, "jacket", outer_w=3)
        self.assertFalse(ok)
        self.assertTrue(any("теплий жилет" in x for x in v), v)

    def test_11_warm_vest_mid_under_warm_coat_rejected(self):
        ok, v = self.vest(3, "coat", outer_w=3)
        self.assertFalse(ok)
        self.assertTrue(any("теплий жилет" in x for x in v), v)

    def test_12_warm_vest_as_outer(self):
        # Межа «прохолодно / холодно» - 10 °C (class_cuts.M): у прохолодну погоду теплий жилет як outer дозволений.
        ok, v = self.vest(3, role="outer", t_low=12, t_high=14)
        self.assertTrue(ok, v)
        # Нижче 10 °C діє правило холоду для жилета: під ним потрібен теплий шар із рукавами.
        ok, v = self.vest(3, role="outer", t_low=8, t_high=12)
        self.assertFalse(ok)

    def test_13_warm_vest_as_only_mid(self):
        # Правило ролей жилета: підтверджене утеплення 3 - лише верхній шар.
        ok, v = self.vest(3, t_low=14, t_high=17)
        self.assertFalse(ok)
        self.assertTrue(any("лише як верхній шар" in x for x in v), v)

    def test_14_unconfirmed_vest_no_new_restriction(self):
        self.assertTrue(self.vest(None, "jacket", outer_w=3)[0])

    def test_15_frost_rule_unchanged(self):
        # Чинне морозне правило: outer з утепленням 3 достатній сам по собі; outer 2 без теплого внутрішнього шару - ні.
        # Для жилета додатково діє правило холоду (теплий шар із рукавами), тому верх тут - светр.
        ok, v = check(candidate(("sweater", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("vest", "outer")),
                      t_low=-5, t_high=-1, warmth={"vest": 3, "sweater": 2})
        self.assertTrue(ok, v)
        ok, v = self.vest(2, role="outer", t_low=-5, t_high=-1)
        self.assertFalse(ok)
        self.assertTrue(any("мороз" in x or "верхній шар" in x for x in v), v)
        # Теплий жилет mid під утепленим пальтом відхиляється й за морозу; outer-пальто без жилета допустиме.
        self.assertFalse(self.vest(3, "coat", outer_w=3, t_low=-5, t_high=-1)[0])
        self.assertTrue(check(candidate(*SHIRT_JEANS, ("coat", "outer")), t_low=-5, t_high=-1, warmth={"coat": 3})[0])

    def test_vest_rule_consistent_in_explain_and_passed(self):
        cand = candidate(*SHIRT_JEANS, ("vest", "mid"), ("jacket", "outer"))
        con = build(cand, t_low=8, t_high=12, warmth={"vest": 3, "jacket": 3})
        self.assertFalse(con.candidate_filter(cand))
        self.assertTrue(con.violations(cand))
        self.assertIsInstance(con.explain(cand), list)
        self.assertIsInstance(con.passed(cand), list)


# ---------------- Відкрите взуття + теплий верхній одяг ----------------

class OpenShoesOuterTests(unittest.TestCase):
    """Босоніжки й сандалі не поєднуються з пальтом, плащем і курткою з утепленням від 2 (незалежно від погоди)."""

    def look(self, shoes, outer, warmth=None, t_low=15, t_high=16):
        pairs = [("tshirt", "top"), ("jeans", "bottom"), (shoes, "shoes")] + ([(outer, "outer")] if outer else [])
        return check(candidate(*pairs), t_low=t_low, t_high=t_high, warmth=warmth or {})

    def test_sandals_with_coat_and_raincoat_rejected(self):
        for outer in ("coat", "raincoat"):
            ok, v = self.look("sandals", outer)
            self.assertFalse(ok, outer)
            self.assertTrue(any("відкрите взуття не поєднується" in x for x in v), (outer, v))

    def test_flat_sandals_with_warm_jacket_rejected(self):
        ok, v = self.look("flat_sandals", "jacket", {"jacket": 3})
        self.assertFalse(ok)
        self.assertTrue(any("відкрите взуття не поєднується" in x for x in v), v)

    def test_unconfirmed_jacket_is_warm_by_reference(self):
        self.assertFalse(self.look("sandals", "jacket")[0])          # у довіднику куртка 2-3

    def test_light_jacket_with_sandals_allowed(self):
        ok, v = self.look("sandals", "jacket", {"jacket": 1}, t_low=16, t_high=20)
        self.assertTrue(ok, v)

    def test_closed_shoes_with_coat_and_sandals_without_outer_unchanged(self):
        self.assertTrue(self.look("ankle_boots", "coat", t_low=8, t_high=12)[0])
        self.assertTrue(self.look("sandals", None, t_low=20, t_high=26)[0])

    def test_rule_does_not_depend_on_weather(self):
        # без температури (лише формальність події, як у застосунку) правило все одно діє
        cand = candidate(("tshirt", "top"), ("jeans", "bottom"), ("sandals", "shoes"), ("coat", "outer"))
        ok, v = check(cand, f=1, venue="outdoor")
        self.assertFalse(ok)
        self.assertTrue(any("відкрите взуття не поєднується" in x for x in v), v)


# ---------------- Жилет: ролі за підтвердженим утепленням і правило холоду ----------------

class VestRulesTests(unittest.TestCase):
    """Утеплений жилет (3) - лише верхній шар, легкий (1) - лише середній; у холод під жилетом-верхнім шаром
    потрібен теплий (від 2) шар із рукавами. Куртки й пальта не зачіпаються."""

    COLD = {"t_low": 2.5, "t_high": 4.9, "venue": "outdoor"}

    def look(self, *pairs, warmth=None, **kw):
        base = [("jeans", "bottom"), ("ankle_boots", "shoes")]
        return check(candidate(*pairs, *base), warmth=warmth or {}, **{**self.COLD, **kw})

    def test_user_examples_in_cold(self):
        ok, v = self.look(("tshirt", "top"), ("vest", "outer"), warmth={"tshirt": 1, "vest": 3})
        self.assertFalse(ok)
        self.assertTrue(any("теплий шар із рукавами" in x for x in v), v)
        ok, v = self.look(("tshirt", "top"), ("cardigan", "mid"), ("vest", "outer"),          # тонкий шар (1) - мало
                          warmth={"tshirt": 1, "cardigan": 1, "vest": 3})
        self.assertFalse(ok)
        self.assertTrue(self.look(("sweater", "top"), ("vest", "outer"), warmth={"sweater": 2, "vest": 3})[0])
        self.assertTrue(self.look(("tshirt", "top"), ("sweatshirt", "mid"), ("vest", "outer"),
                                  warmth={"tshirt": 1, "sweatshirt": 2, "vest": 3})[0])

    def test_benefit_of_doubt_and_scope(self):
        self.assertTrue(self.look(("longsleeve", "top"), ("vest", "outer"), warmth={"vest": 3})[0])   # довідник 2
        warm = self.look(("tshirt", "top"), ("vest", "outer"), warmth={"tshirt": 1, "vest": 3}, t_low=14, t_high=19)
        self.assertTrue(warm[0], warm[1])                                     # не холодно - правило не діє

    def test_jackets_and_coats_unchanged(self):
        for outer in ("jacket", "coat"):
            ok, v = self.look(("tshirt", "top"), (outer, "outer"), warmth={"tshirt": 1, outer: 3})
            self.assertTrue(ok, (outer, v))

    def test_vest_roles_by_confirmed_warmth(self):
        warm = {"t_low": 15, "t_high": 20, "venue": "outdoor"}
        ok, v = self.look(("shirt", "top"), ("vest", "mid"), warmth={"vest": 3}, **warm)
        self.assertFalse(ok)
        self.assertTrue(any("лише як верхній шар" in x for x in v), v)
        ok, v = self.look(("shirt", "top"), ("vest", "outer"), warmth={"vest": 1}, **warm)
        self.assertFalse(ok)
        self.assertTrue(any("лише як середній шар" in x for x in v), v)
        self.assertTrue(self.look(("shirt", "top"), ("vest", "mid"), warmth={"vest": 1}, **warm)[0])
        self.assertTrue(self.look(("shirt", "top"), ("vest", "outer"), warmth={"vest": 3}, **warm)[0])
        for role in ("mid", "outer"):                                         # 2 або непідтверджене - чинні ролі
            self.assertTrue(self.look(("shirt", "top"), ("vest", role), warmth={"vest": 2}, **warm)[0], role)
            self.assertTrue(self.look(("shirt", "top"), ("vest", role), **warm)[0], role)

    def test_frost_and_cold_vest_rules_together(self):
        frost = {"t_low": -5, "t_high": -1, "venue": "outdoor"}
        self.assertTrue(self.look(("sweater", "top"), ("vest", "outer"), warmth={"sweater": 2, "vest": 3}, **frost)[0])
        self.assertFalse(self.look(("tshirt", "top"), ("vest", "outer"), warmth={"tshirt": 1, "vest": 3}, **frost)[0])
