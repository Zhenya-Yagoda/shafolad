"""Групування прогнозу капсул (requirements.forecast_conditions) з урахуванням сезонного винятку
season.cold_override_t_low: дні з винятком і без нього не об'єднуються в одну обгортку. Перевірки - фактичним
рушієм правил за умовами використання одягу (context_rules.build_constraints).
"""
from datetime import date
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase

from capsules.engine.requirements import forecast_conditions
from outfits.engine import context_rules as cr
from outfits.engine.outfit_generator import Item
from outfits.services import weather_settings as ws
from outfits.services.engine import get_rules

BOOTS = Item(id="b", code="tall_boots", roles=("shoes",), layer_group=None, accessory_group=None,
             polyvore_type="shoes")                                    # сезони: осінь, зима


def groups(daily, cfg=None):
    """Групи прогнозу за конфігурацією cfg (типово чинною)."""
    cfg = cfg or get_rules().cfg
    return forecast_conditions(daily, cfg["class_cuts"], cfg=cfg)


def boots_ok(rules, day, lo, hi):
    """Чи допускають правила чоботи надворі для дати й температур."""
    ctx = cr.ContextInput(venue="outdoor", t_low=lo, t_high=hi, day=day)
    return cr.build_constraints([BOOTS], ctx, rules.reference, rules.cfg, {}).role_filter(BOOTS, "shoes")


class ColdOverrideGroupingTests(SimpleTestCase):
    """Дні з сезонним винятком і без нього потрапляють у різні групи; обгортка відповідає кожному дню групи."""

    def test_threshold_comes_from_effective_config(self):
        self.assertEqual(get_rules().cfg["season"]["cold_override_t_low"], 6)

    def test_days_split_by_override_and_envelope_matches_each_day(self):
        d1, d2 = date(2026, 7, 10), date(2026, 7, 11)
        got = groups([(d1, 5.0, 15.0), (d2, 8.0, 15.0)])
        self.assertEqual([(c.t_min, c.t_max, c.days) for c, _ in got], [(5.0, 15.0, (d1,)), (8.0, 15.0, (d2,))])
        rules = get_rules()
        for cond, _ in got:                                   # обгортка кожної групи = рішення для кожного її дня
            for day in cond.days:
                lo, hi = {d1: (5, 15), d2: (8, 15)}[day]
                self.assertEqual(boots_ok(rules, cond.rule_day, cond.t_min, cond.t_max), boots_ok(rules, day, lo, hi))
        self.assertTrue(boots_ok(rules, d1, 5, 15))
        self.assertFalse(boots_ok(rules, d2, 8, 15))          # без винятку зимові чоботи влітку не допускаються

    def test_exact_threshold_is_not_override(self):
        d1, d2 = date(2026, 7, 10), date(2026, 7, 11)
        self.assertEqual(len(groups([(d1, 6.0, 15.0), (d2, 8.0, 15.0)])), 1)     # 6 °C - не «нижче 6»
        self.assertEqual(len(groups([(d1, 5.9, 15.0), (d2, 8.0, 15.0)])), 2)
        rules = get_rules()
        self.assertFalse(boots_ok(rules, d1, 6.0, 15))        # та сама строга нерівність, що й у рушії
        self.assertTrue(boots_ok(rules, d1, 5.9, 15))

    def test_same_override_activity_stays_together(self):
        daily = [(date(2026, 7, 10), 5.0, 15.0), (date(2026, 7, 11), 3.0, 14.0), (date(2026, 7, 12), 9.0, 16.0),
                 (date(2026, 7, 13), 7.0, 12.0)]
        got = groups(daily)
        self.assertEqual([(c.t_min, c.t_max, n) for c, n in got], [(3.0, 15.0, 2), (7.0, 16.0, 2)])
        self.assertEqual([c.days[0] for c, _ in got], sorted(c.days[0] for c, _ in got))     # порядок за першим днем

    def test_personal_temperature_classes(self):
        daily = [(date(2026, 7, 10), 6.5, 15.0), (date(2026, 7, 11), 8.0, 15.0)]
        self.assertEqual(len(groups(daily)), 1)               # системні класи: обидва «холодно вранці»
        own = ws.rules_for(SimpleNamespace(pk=1, weather_settings={"version": 1, "mode": "custom",
                                                                   "values": {"class_cold": 7}}))
        got = groups(daily, own.cfg)                          # власна межа 7 °C: 6,5 - холодно, 8 - прохолодно
        self.assertEqual([(c.t_min, n) for c, n in got], [(6.5, 1), (8.0, 1)])
        self.assertIn("холодно вранці", got[0][0].label)
        self.assertTrue(got[1][0].label.startswith("прохолодно"))

    def test_transition_months_grouping_kept(self):
        may30, may31, jun1 = date(2026, 5, 30), date(2026, 5, 31), date(2026, 6, 1)
        got = groups([(may30, 8.0, 14.0), (may31, 9.0, 15.0), (jun1, 8.5, 14.5)])
        self.assertEqual([c.days for c, _ in got], [(may30, may31), (jun1,)])   # різний набір сезонів - окремо
        self.assertIn("весна/літо", got[0][0].label)
        got = groups([(date(2026, 9, 1), 4.0, 12.0), (date(2026, 9, 2), 5.0, 13.0)])
        self.assertEqual(len(got), 1)                         # однакова активність винятку - разом

    def test_config_without_threshold_keeps_previous_grouping(self):
        cfg = dict(get_rules().cfg)
        cfg["season"] = {k: v for k, v in cfg["season"].items() if k != "cold_override_t_low"}
        self.assertEqual(len(groups([(date(2026, 7, 10), 5.0, 15.0), (date(2026, 7, 11), 8.0, 15.0)], cfg)), 1)


class ForecastToCapsuleProblemTests(TestCase):
    """Групи прогнозу доходять до задачі капсули: окрема умова й окрема потреба для кожної групи."""

    def test_conditions_and_needs(self):
        from django.contrib.auth import get_user_model

        from capsules.engine.universal import UniversalProblem
        from capsules.services_v3 import conditions_from_form, spec_from_form
        profile = get_user_model().objects.create_user(email="caps@example.net", password="S3cure-pass-123").profile
        temps = {date(2026, 7, 10): (5.0, 15.0), date(2026, 7, 11): (8.0, 15.0)}
        data = {"weather_mode": "forecast", "start": date(2026, 7, 10), "days": 2, "city_lat": 50.45,
                "city_lon": 30.52, "city_label": "Київ", "outfits": 2, "accessories": [], "character": "casual"}
        with mock.patch("outfits.weather.forecast",
                        side_effect=lambda lat, lon, day: SimpleNamespace(t_min=temps[day][0], t_max=temps[day][1])):
            conditions, _ = conditions_from_form(data, profile)
        self.assertEqual([(c.t_min, c.t_max, c.days) for c in conditions],
                         [(5.0, 15.0, (date(2026, 7, 10),)), (8.0, 15.0, (date(2026, 7, 11),))])
        spec = spec_from_form(data, conditions)
        problem = UniversalProblem(profile, spec)
        self.assertEqual([(n.t_min, n.t_max, n.context_day) for n in problem.needs],
                         [(5.0, 15.0, date(2026, 7, 10)), (8.0, 15.0, date(2026, 7, 11))])
        self.assertEqual(sum(g.kind == "weather" for g in problem.groups), 2)   # кожна умова - своя група покриття
