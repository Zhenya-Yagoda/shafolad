"""Взуття за підтвердженим утепленням (shoes_warmth_rules): утеплення 3 - лише якщо T_low не вища за 10 °C.

Перевіряється узгодженість фільтрів генератора й незалежної перевірки (check), межа 10 °C, те, що правило діє
лише за активних погодних правил (надворі або в дорозі), і що непідтверджене утеплення та утеплення 1-2 не
змінюють поведінки.
"""
import unittest

from outfits.tests_rules_stage2 import candidate, check

LOOK = [("shirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes")]


class WarmShoesTests(unittest.TestCase):
    """Теплі черевики (утеплення 3) за різних T_low і місць події."""

    def look(self, **kw):
        return check(candidate(*LOOK), **kw)

    def test_warm_boots_rejected_in_warm_weather(self):
        ok, v = self.look(t_low=16, t_high=23, venue="indoor", commute=True, warmth={"ankle_boots": 3})
        self.assertFalse(ok)
        self.assertTrue(any("Черевики" in x and "10" in x for x in v), v)
        ok, _ = self.look(t_low=16, t_high=23, venue="outdoor", warmth={"ankle_boots": 3})
        self.assertFalse(ok)

    def test_boundary_and_cold(self):
        self.assertTrue(self.look(t_low=10, t_high=14, warmth={"ankle_boots": 3})[0])     # рівно межа
        self.assertFalse(self.look(t_low=11, t_high=14, warmth={"ankle_boots": 3})[0])
        _, v = self.look(t_low=-2, t_high=4, warmth={"ankle_boots": 3})                  # у холод правило не заважає
        self.assertFalse(any("для його утеплення" in x for x in v), v)

    def test_only_with_weather_rules(self):
        # у приміщенні без дороги погода для взуття не перевіряється
        self.assertTrue(self.look(t_low=16, t_high=23, venue="indoor", warmth={"ankle_boots": 3})[0])

    def test_unconfirmed_or_lighter_unchanged(self):
        for warmth in ({}, {"ankle_boots": 2}, {"ankle_boots": 1}):
            ok, v = self.look(t_low=16, t_high=23, venue="outdoor", warmth=warmth)
            self.assertFalse(any("для його утеплення" in x for x in v), (warmth, v))


if __name__ == "__main__":
    unittest.main()
