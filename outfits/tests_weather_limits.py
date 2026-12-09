"""Таблиця фактичних температурних меж взуття на сторінці «Параметри».

Перевіряється відповідність самому рушію на щільній сітці незалежних найнижчої й найвищої температур (строгі
й нестрогі межі, дробові значення, порожні діапазони), незмінність поведінки й відсутність побічних ефектів.
"""
import copy
from types import SimpleNamespace

from django.test import TestCase

from outfits.engine import context_rules as cr
from outfits.services import weather_limits as wl
from outfits.services import weather_settings as ws
from outfits.services.engine import get_rules

SYSTEM_TABLE = {
    "Кросівки": [["мін.: від 0 °C"], ["мін.: від 10 °C"], ["мін.: від 0 °C"], ["мін.: від 0 °C до 10 °C", "макс.: нижче 25 °C"]],
    "Кеди": [["мін.: від 8 °C"], ["мін.: від 10 °C"], ["мін.: від 8 °C"], ["мін.: від 8 °C до 10 °C", "макс.: нижче 25 °C"]],
    "Туфлі": [["мін.: від 15 °C"]] * 3 + [["немає допустимого температурного діапазону"]],
    "Босоніжки": [["мін.: від 15 °C"]] * 3 + [["немає допустимого температурного діапазону"]],
    "Сандалі": [["мін.: від 15 °C"]] * 3 + [["немає допустимого температурного діапазону"]],
    "Черевики": [["без температурних обмежень"], ["мін.: від 10 °C"], ["без температурних обмежень"],
                 ["мін.: до 10 °C", "макс.: нижче 25 °C"]],
    "Чоботи": [["макс.: до 20 °C"], ["мін.: від 10 °C", "макс.: до 20 °C"], ["макс.: до 20 °C"],
               ["мін.: до 10 °C", "макс.: до 20 °C"]],               # межа чобіт діє за будь-якого утеплення
}


def custom(**values):
    """Умовний профіль у режимі власних параметрів."""
    return SimpleNamespace(pk=1, weather_settings={"version": 1, "mode": "custom", "values": values})


def lines(table):
    """Тексти клітинок таблиці за назвою взуття."""
    return {name: [wl.cell_lines(c) for c in cells] for _, name, cells in table}


def inside(ranges, t):
    """Чи потрапляє температура t хоча б в один із діапазонів (з урахуванням строгості меж)."""
    for r in ranges:
        lo_ok = r.low.value is None or (t >= r.low.value if r.low.closed else t > r.low.value)
        hi_ok = r.high.value is None or (t <= r.high.value if r.high.closed else t < r.high.value)
        if lo_ok and hi_ok:
            return True
    return False


class ShoeLimitsTests(TestCase):
    """Таблиця меж взуття: системні й власні значення, відповідність рушію, кеш і тексти."""

    def setUp(self):
        wl._CACHE.clear()

    def table_for(self, profile=None, **kw):
        rules = ws.rules_for(profile)
        values = ws.effective_values(profile)
        return rules, values, wl.shoe_table(rules, values, **kw)

    def test_system_table(self):
        _, _, table = self.table_for()
        self.assertEqual(lines(table), SYSTEM_TABLE)

    def test_custom_table_follows_saved_values(self):
        prof = custom(sneakers_cold=-20, class_cold=5, warm_shoes=0, class_heat=30)
        got = lines(self.table_for(prof)[2])
        self.assertEqual(got["Кросівки"], [["мін.: від -20 °C"], ["мін.: від 5 °C"], ["мін.: від -20 °C"],
                                           ["мін.: від -20 °C до 0 °C", "макс.: нижче 30 °C"]])
        self.assertEqual(got["Кеди"][3], ["немає допустимого температурного діапазону"])      # 8 > 0

    def check_against_engine(self, profile):
        """Кожна клітинка збігається з прямою відповіддю рушія на щільній сітці незалежних температур."""
        rules, values, table = self.table_for(profile)
        cuts = wl.thresholds(values)
        grid = sorted({float(t) for t in range(-35, 46, 2)} | {round(v + d, 2) for v in cuts for d in (-0.05, 0, 0.05)})
        engine = wl.admissibility(rules, grid)
        for code, _, cells in table:
            for w, cell in zip(wl.WARMTH_LEVELS, cells):
                with self.subTest(code=code, w=w):
                    self.assertNotEqual(cell.status, "combined")
                    m = engine[f"{code}:{w or 0}"]
                    for i, lo in enumerate(grid):
                        for j, hi in enumerate(grid):
                            if cell.status == "empty":
                                if lo <= hi:
                                    self.assertFalse(m[i][j], (lo, hi))
                                continue
                            expected = inside(cell.t_low, lo) and inside(cell.t_high, hi)
                            self.assertEqual(m[i][j], expected, (lo, hi))

    def test_matches_engine_system(self):
        self.check_against_engine(None)

    def test_matches_engine_fractional_custom(self):
        self.check_against_engine(custom(sneakers_cold=-12.5, warm_shoes=3.5, class_heat=24.5, class_cold=9.5,
                                         tall_boots_hot=19.5, canvas_shoes_cold=3.5))

    def test_travel_equals_outdoor(self):
        _, _, out = self.table_for()
        wl._CACHE.clear()
        _, _, travel = self.table_for(venue="indoor", commute=True)
        self.assertEqual(lines(out), lines(travel))

    def test_combined_and_empty_detection(self):
        points = [(0.0, False), (1.0, True), (2.0, False)]
        diagonal = [[i == j for j in range(3)] for i in range(3)]              # не добуток умов
        self.assertEqual(wl.cell_of(diagonal, points).status, "combined")
        only_low_high = [[i == 2 and j == 0 for j in range(3)] for i in range(3)]  # найнижча > найвищої
        self.assertEqual(wl.cell_of(only_low_high, points).status, "empty")
        self.assertEqual(wl.cell_lines(wl.Cell("combined")),
                         ["залежить від поєднання найнижчої й найвищої температури"])

    def test_no_side_effects_and_cache(self):
        rules = get_rules()
        cfg, ref = copy.deepcopy(rules.cfg), copy.deepcopy(rules.reference)
        with self.assertNumQueries(0):
            first = wl.shoe_table(rules, ws.system_values())
            second = wl.shoe_table(rules, ws.system_values())
        self.assertIs(first, second)
        self.assertEqual(rules.cfg, cfg)
        self.assertEqual(rules.reference, ref)
        self.assertIs(ws.rules_for(None), rules)

    def test_texts_without_technical_codes(self):
        _, _, table = self.table_for()
        text = " ".join(l for v in lines(table).values() for c in v for l in c)
        for token in ("T_low", "T_high", "t_low", "w_min", "w_max", "клас ", "_"):
            self.assertNotIn(token, text)


class ParamNotesTests(TestCase):
    """Пояснення під параметрами: чинні значення, назви ролей і відповідність рушію."""

    def test_notes_use_effective_values_and_roles(self):
        values = {**ws.system_values(), "class_heat": 27.5}
        self.assertEqual(set(ws.PARAM_NOTES), {"class_cold", "class_warm", "class_heat"})   # лише взаємозалежності
        self.assertIn("легкого взуття", ws.param_note("class_cold", values))
        self.assertIn("пальто", ws.param_note("class_warm", values))
        self.assertIn("верх, низ, суцільний одяг і взуття", ws.param_note("class_heat", values))   # ролі як у системі
        for key in ("sweatshirt_hot", "hoodie_hot", "jacket_hot", "shorts_cold"):
            self.assertEqual(ws.param_note(key, values), "")

    def test_heat_note_matches_engine(self):
        """Пояснення до «Спеки» відповідає рушію: теплий світшот як верх блокується, як середній шар - ні."""
        from outfits.engine.outfit_generator import Item
        rules = get_rules()
        it = Item(id="s", code="sweatshirt", roles=("top", "mid"), layer_group="knit", accessory_group=None,
                  polyvore_type="tops")
        hot = cr.ContextInput(venue="outdoor", t_low=15, t_high=26)
        con = cr.build_constraints([it], hot, rules.reference, rules.cfg, {})
        own = ws.rules_for(custom(sweatshirt_hot=30))
        con30 = cr.build_constraints([it], hot, own.reference, own.cfg, {})
        self.assertFalse(con30.role_filter(it, "top"))                  # спека як верх
        self.assertTrue(con30.role_filter(it, "mid"))                   # середній шар - лише межа світшота
        self.assertFalse(con.role_filter(it, "mid"))                    # системна межа 24
        con_med = cr.build_constraints([it], hot, own.reference, own.cfg, {"s": 2})
        self.assertTrue(con_med.role_filter(it, "top"))                 # утеплення «середній» - спека не діє
