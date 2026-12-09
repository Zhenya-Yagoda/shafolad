"""Межа класів «прохолодно / холодно» (class_cuts.M у context_rules.json) - 10 °C.

Нижче межі верхній шар обов'язковий (для приміщення з дорогою - як знімний шар для дороги), відкрите взуття
й надто легкі речі не допускаються. Межа спільна для «Образів на день» і капсул.
"""
from django.test import SimpleTestCase

from outfits.engine import context_rules as cr
from outfits.services.engine import get_rules
from outfits.tests_rules_stage2 import check, candidate

SHIRT = [("shirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes")]


class ColdThresholdTests(SimpleTestCase):
    """Класи температури біля межі 10 °C і вимоги, що з неї випливають."""

    def test_class_cuts(self):
        cuts = get_rules().cfg["class_cuts"]
        self.assertEqual(cuts["M"], 10)
        self.assertEqual(cr.weather_class(9.9, cuts), "C")
        self.assertEqual(cr.weather_class(10, cuts), "M")
        self.assertEqual(cr.weather_class(-1, cuts), "F")

    def test_outer_required_below_10_outdoors(self):
        ok, v = check(candidate(*SHIRT), t_low=8, t_high=12)
        self.assertFalse(ok)
        self.assertTrue(check(candidate(*SHIRT, ("jacket", "outer")), t_low=8, t_high=12)[0])
        self.assertTrue(check(candidate(*SHIRT), t_low=10, t_high=14)[0])          # з 10 °C - не обов'язковий

    def test_commute_needs_removable_outer_below_10(self):
        self.assertFalse(check(candidate(*SHIRT), t_low=7, t_high=12, venue="indoor", commute=True)[0])
        self.assertTrue(check(candidate(*SHIRT, ("jacket", "outer")), t_low=7, t_high=12, venue="indoor",
                              commute=True)[0])

    def test_open_shoes_rejected_below_10(self):
        ok, _ = check(candidate(("shirt", "top"), ("jeans", "bottom"), ("sandals", "shoes"), ("jacket", "outer")),
                      t_low=8, t_high=12)
        self.assertFalse(ok)
