"""Персональні погодні параметри: реєстр із 23 параметрів, валідація, ефективна конфігурація, фактичний вплив
кожного параметра, незмінність поведінки із запропонованими значеннями, вилучені параметри, збереження лише
відмінностей, ізоляція користувачів і узгодженість підсистем (рекомендації, календар, капсули, повідомлення,
зворотний зв'язок).
"""
import copy
import io
import math
import shutil
import tempfile
import unittest
from datetime import date, time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from outfits.engine import context_rules as cr
from outfits.services import ranking as rk
from outfits.services import weather_settings as ws
from outfits.services.engine import get_rules
from outfits.services.precipitation import PrecipitationInfo, assess
from outfits.tests import MODEL_READY
from outfits.tests_rules_stage2 import candidate

TMP_MEDIA = tempfile.mkdtemp(prefix="weather-settings-test-media-")


def custom(**values):
    """Умовний профіль у режимі власних параметрів."""
    return SimpleNamespace(pk=0, weather_settings={"version": 1, "mode": "custom", "values": values})


SYSTEM = SimpleNamespace(pk=0, weather_settings={})


def violations(rules, cand, *, t_low=None, t_high=None, venue="outdoor", commute=False, day=None, warmth=None,
               overrides=None, f=None):
    """Порушення правил для образу; додатково перевіряє, що фільтри генератора й violations() узгоджені."""
    ctx = cr.ContextInput(formality=f, venue=venue, t_low=t_low, t_high=t_high if t_high is not None else t_low,
                          commute=commute, day=day)
    con = cr.build_constraints(list(cand.items), ctx, rules.reference, rules.cfg, warmth or {}, overrides or {})
    found = con.violations(cand)
    ok = all(con.role_filter(i, r) for i, r in zip(cand.items, cand.roles)) \
        and set(con.require_slots) <= set(cand.roles) and con.candidate_filter(cand)
    assert ok == (not found), (ok, found)            # генератор і незалежна перевірка узгоджені
    return set(found)


def snapshot(rules):
    """Копія конфігурації й довідника для перевірки, що спільні правила не змінилися."""
    return copy.deepcopy(rules.cfg), {k: v for k, v in rules.reference.items()}


class RegistryTests(SimpleTestCase):
    """Склад реєстру параметрів, запропоновані значення й назви в інтерфейсі."""

    def test_23_parameters_in_four_groups(self):
        counts = {g: sum(p.group == g for p in ws.PARAMS) for g in ws.GROUPS}
        self.assertEqual(list(counts.values()), [4, 10, 7, 2])
        self.assertEqual(len(ws.BY_KEY), 23)
        self.assertFalse(ws.RETIRED_KEYS & set(ws.BY_KEY))
        for p in ws.PARAMS:
            self.assertIn(p.bound, ("нижче", "від", "до"), p.key)

    def test_suggested_values_are_current_configuration(self):
        v = ws.system_values()
        self.assertEqual((v["class_frost"], v["class_cold"], v["class_warm"], v["class_heat"]), (0, 10, 18, 25))
        self.assertEqual(v["shoes_cold"], 15)
        self.assertEqual((v["rain_mm"], v["snow_cm"]), (0.5, 0.5))
        self.assertEqual(set(v), set(ws.BY_KEY))
        for p in ws.PARAMS:
            self.assertTrue(math.isfinite(v[p.key]), p.key)
            self.assertIsNone(ws._check_number(p, v[p.key]), p.key)   # запропоновані значення проходять валідацію

    def test_linked_ranking_thresholds_equal_class_bounds(self):
        """Зв'язування порогів ранжування з межами класів не змінює поведінку із запропонованими значеннями."""
        v, rank_cfg = ws.system_values(), rk.load_ranking_config()
        for path, key in ws.RANKING_LINKS:
            self.assertEqual(ws._get(rank_cfg, path), v[key], path)

    def test_labels_have_no_technical_names(self):
        texts = [t for p in ws.PARAMS for t in (p.label, p.title)] + list(ws.GROUPS) + list(ws.GROUP_HINTS.values())
        for text in texts:
            for token in ("_", "T_", "json", "csv", "cold_limit", "hot_limit", "class"):
                self.assertNotIn(token, text)
            self.assertNotRegex(text, r"утеплення \d|рів(ень|ня)\s*\d|клас [A-Z]")


class ValidationTests(SimpleTestCase):
    """Перевірка введених значень, формату збережених налаштувань і порядку меж."""

    def test_bad_values_rejected(self):
        bad = {"class_cold": ["10", True, None, float("nan"), float("inf"), -float("inf"), [10], 10.25, 50.5, -50.5],
               "rain_mm": [0, -0.1, 100.1], "snow_cm": [0]}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ws.WeatherSettingsError) as ctx:
                    ws.validate_values({key: value})
                self.assertIn(key, ctx.exception.errors)

    def test_huge_numbers_rejected_without_exceptions(self):
        for value in (10 ** 400, -10 ** 400, 1e308, -1e308, 2 ** 1024):
            with self.subTest(value=value), self.assertRaises(ws.WeatherSettingsError):
                ws.validate_values({"class_cold": value})

    def test_form_input_parsing(self):
        self.assertIsNone(ws.parse_input("  "))
        self.assertEqual(ws.parse_input("12,5"), 12.5)
        self.assertEqual(ws.parse_input("-2.5"), -2.5)
        self.assertEqual(ws.parse_input("\u22123"), -3)
        for text in ("abc", "1e5", "nan", "inf", "1,2,3", "9" * 20, "--1", "1."):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ws.parse_input(text)

    def test_allowed_values(self):
        for values in ({"class_cold": 9.5}, {"class_frost": -50}, {"class_heat": 50}, {"rain_mm": 0.1},
                       {"class_warm": 11}, {"shorts_cold": 0}, {"class_frost": 0, "class_cold": 0.5}):
            with self.subTest(values=values):
                self.assertEqual(ws.validate_values(values), {k: float(v) for k, v in values.items()})

    def test_unknown_key_and_format(self):
        with self.assertRaises(ws.WeatherSettingsError):
            ws.validate_values({"rain_advisory_mm": 1})          # невикористовуваний параметр не входить до реєстру
        for key in ws.RETIRED_KEYS:                               # вилучені параметри з форми не приймаються
            with self.subTest(key=key), self.assertRaises(ws.WeatherSettingsError):
                ws.validate_values({key: 10})
        with self.assertRaises(ws.WeatherSettingsError):
            ws.validate_values([("class_cold", 5)])

    def test_order_of_effective_configuration(self):
        cases = [{"class_cold": 18}, {"class_frost": 10}, {"class_warm": 25}, {"class_heat": 17},
                 {"class_warm": 10}, {"class_cold": -1},
                 {"headwear_warm": 13}, {"scarf_warm": 17}, {"scarf_medium": 7}]
        for values in cases:
            with self.subTest(values=values), self.assertRaises(ws.WeatherSettingsError):
                ws.validate_values(values)
        ws.validate_values({"class_warm": 11})                  # тепло нижче 12 °C допустиме: прихований поріг не заважає
        ws.validate_values({"headwear_warm": 12, "headwear_medium": 12})        # нестрогий порядок: рівність допустима

    def test_stored_formats(self):
        for raw in ({}, None, {"version": 1, "mode": "system", "values": {"class_cold": 5}},
                    {"version": 1, "mode": "custom", "values": {}}):
            self.assertEqual(ws.active_values(SimpleNamespace(pk=1, weather_settings=raw)), {})
        bad = ([1], "custom", {"mode": "custom", "values": {"class_cold": 5}},           # без версії
               {"version": 2, "mode": "custom", "values": {"class_cold": 5}},             # невідома версія
               {"version": True, "mode": "custom", "values": {"class_cold": 5}},
               {"version": "1", "mode": "custom", "values": {"class_cold": 5}},
               {"version": 1, "mode": "other"}, {"version": 1, "mode": "custom", "values": [1]},
               {"version": 1, "mode": "custom", "values": {"class_cold": "x"}},
               {"version": 1, "mode": "custom", "values": {"nope": 1}},
               {"version": 1, "mode": "custom", "values": {"class_cold": 30}},
               {"version": 1, "mode": "custom", "values": {"class_cold": 10 ** 400}},
               {"version": 1, "mode": "custom", "values": {"warmer_outer": 9, "nope": 1}})
        for raw in bad:
            for call in (ws.active_values, ws.rules_for):         # обидва шляхи відхиляють і пишуть попередження
                with self.subTest(raw=raw, call=call.__name__), \
                        self.assertLogs("outfits.services.weather_settings", "WARNING"):
                    result = call(SimpleNamespace(pk=1, weather_settings=raw))
                    self.assertEqual(result, {} if call is ws.active_values else get_rules())

    def test_retired_keys_ignored_other_values_apply(self):
        """Збережені значення параметрів, яких уже немає в налаштуваннях, ігноруються без відхилення решти."""
        raw = {"version": 1, "mode": "custom", "values": {"class_cold": 5, "warmer_outer": 30,
                                                          "umbrella_probability": 500, "temperature_swing": 1,
                                                          "season_cold_override": "x"}}
        profile = SimpleNamespace(pk=1, weather_settings=raw)
        with self.assertNoLogs("outfits.services.weather_settings", "WARNING"):
            self.assertEqual(ws.active_values(profile), {"class_cold": 5})
            rules = ws.rules_for(profile)
        self.assertEqual(rules.cfg["class_cuts"]["M"], 5)
        base = get_rules()
        for path in (("season", "cold_override_t_low"), ("precipitation", "umbrella_probability"),
                     ("swing_advisory_c",)):
            self.assertEqual(ws._get(rules.cfg, path), ws._get(base.cfg, path), path)
        only_retired = SimpleNamespace(pk=1, weather_settings={"version": 1, "mode": "custom",
                                                               "values": {"warmer_outer": 9}})
        self.assertIs(ws.rules_for(only_retired, base), base)

class EffectiveRulesTests(SimpleTestCase):
    """Правила профілю: спільний об'єкт для запропонованих параметрів, копія для власних."""

    def test_suggested_mode_returns_shared_rules(self):
        base = get_rules()
        for profile in (None, SYSTEM, SimpleNamespace(pk=1, weather_settings={"version": 1, "mode": "system",
                                                                              "values": {"class_cold": 5}}),
                        custom()):
            self.assertIs(ws.rules_for(profile, base), base)
        rank_cfg = rk.load_ranking_config()
        self.assertIs(ws.ranking_config_for(base, rank_cfg), rank_cfg)

    def test_shared_rules_not_modified_and_users_isolated(self):
        base = get_rules()
        before_cfg, before_ref = snapshot(base)
        a = ws.rules_for(custom(class_cold=5, shoes_cold=12.5, rain_mm=1), base)
        b = ws.rules_for(custom(class_cold=7), base)
        self.assertEqual(base.cfg, before_cfg)
        self.assertEqual(base.reference, before_ref)
        self.assertIsNone(base.weather)
        self.assertEqual((a.cfg["class_cuts"]["M"], b.cfg["class_cuts"]["M"], base.cfg["class_cuts"]["M"]), (5, 7, 10))
        self.assertEqual(a.reference["shoes"].cold_limit, 12.5)                 # дробове значення без округлення
        self.assertEqual(b.reference["shoes"].cold_limit, 15)
        self.assertEqual(a.cfg["precipitation"]["rain_mm"], 1)
        self.assertIs(a.structure, base.structure)                              # структура й ролі - спільні
        self.assertIs(a.roles, base.roles)

    def test_ranking_links(self):
        rules = ws.rules_for(custom(class_warm=20, class_heat=27), get_rules())
        orig = rk.load_ranking_config()
        out = ws.ranking_config_for(rules, orig)
        self.assertEqual(len(ws.RANKING_LINKS), 4)
        self.assertEqual(out["cool_outer_priority"]["t_max_below"], 20)
        self.assertEqual(out["open_shoes_priority"]["t_min_below"], 20)
        self.assertEqual(out["warm_on_warm_priority"]["t_min_below"], 20)
        self.assertEqual(out["open_shoes_priority"]["t_max_below"], 27)
        # приховані пороги ранжування лишаються системними
        self.assertEqual(out["cool_outer_priority"]["fresh_t_min_below"], orig["cool_outer_priority"]["fresh_t_min_below"])
        self.assertEqual(out["warm_on_warm_priority"]["t_min_from"], orig["warm_on_warm_priority"]["t_min_from"])

    def test_warm_bound_below_hidden_threshold(self):
        """Межа «Тепло» 11 °C нижча за прихований поріг 12 °C: збереження й ранжування працюють без автоматичних
        змін інших порогів."""
        base, orig = get_rules(), rk.load_ranking_config()
        own = ws.rules_for(custom(class_warm=11), base)
        cfg = ws.ranking_config_for(own, orig)
        self.assertEqual(cfg["cool_outer_priority"]["t_max_below"], 11)
        self.assertEqual(cfg["cool_outer_priority"]["fresh_t_min_below"], orig["cool_outer_priority"]["fresh_t_min_below"])
        self.assertEqual(cfg["warm_on_warm_priority"]["t_min_from"], orig["warm_on_warm_priority"]["t_min_from"])
        cuts = own.cfg["class_cuts"]
        self.assertEqual(rk.weather_mode(SimpleNamespace(t_low=8, t_high=11.5), cuts, cfg["cool_outer_priority"]), "W")
        self.assertEqual(rk.weather_mode(SimpleNamespace(t_low=8, t_high=10.5), cuts, cfg["cool_outer_priority"]), "FRESH")
        self.assertEqual(rk.weather_mode(SimpleNamespace(t_low=8, t_high=12), base.cfg["class_cuts"],
                                         orig["cool_outer_priority"]), "FRESH")
        cand = candidate(("tshirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes"), ("jacket", "outer"))
        self.assertEqual(violations(own, cand, t_low=10.5, t_high=13, warmth={"jacket": 2}),
                         violations(base, cand, t_low=10.5, t_high=13, warmth={"jacket": 2}))
        self.assertEqual(orig, rk.load_ranking_config())                         # вихідний словник не змінено

    def test_custom_equal_to_suggested_behaves_as_before(self):
        """Власні значення, що дорівнюють запропонованим, дають ті самі рішення правил і ранжування."""
        base = get_rules()
        same = ws.rules_for(custom(**ws.system_values()), base)
        self.assertIsNot(same, base)
        self.assertEqual(ws.ranking_config_for(same, rk.load_ranking_config()), rk.load_ranking_config())
        scenarios = [
            (candidate(("tshirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes")), dict(t_low=8, t_high=12)),
            (candidate(("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes")), dict(t_low=14.5, t_high=26)),
            (candidate(("tshirt", "top"), ("sweater", "mid"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                       ("coat", "outer"), ("scarf", "accessory"), ("hat", "accessory"), ("gloves", "accessory")),
             dict(t_low=-3, t_high=4, warmth={"hat": 2, "scarf": 3})),
            (candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"), ("blazer", "outer")),
             dict(f=2, venue="indoor", commute=True)),
            (candidate(("tshirt", "top"), ("jeans", "bottom"), ("canvas_shoes", "shoes"), ("jacket", "outer")),
             dict(t_low=19, t_high=26, day=date(2026, 7, 15))),
        ]
        for cand, kw in scenarios:
            with self.subTest(kw=kw):
                self.assertEqual(violations(same, cand, **kw), violations(base, cand, **kw))


class ParameterEffectTests(SimpleTestCase):
    """Кожен із 23 параметрів фактично впливає на відповідну функціональність."""

    def changes(self, key, value, cand, **kw):
        base = get_rules()
        own = ws.rules_for(custom(**{key: value}), base)
        self.assertNotEqual(violations(base, cand, **kw), violations(own, cand, **kw), key)

    def test_rule_parameters(self):
        T, J, S = ("tshirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes")
        cases = [
            ("class_cold", 7, candidate(T, J, S), dict(t_low=8, t_high=12)),
            ("class_frost", -1, candidate(T, J, ("ankle_boots", "shoes"), ("jacket", "outer")),
             dict(t_low=-0.5, t_high=3, warmth={"jacket": 2})),
            ("class_warm", 19, candidate(T, J, S, ("coat", "outer")), dict(t_low=18.5, t_high=22)),
            ("class_heat", 26, candidate(("sweater", "top"), J, S), dict(t_low=20, t_high=25.5, warmth={"sweater": 3})),
            ("shorts_cold", 11, candidate(T, ("shorts", "bottom"), S), dict(t_low=11.5, t_high=20)),
            ("sneakers_cold", -1, candidate(T, J, S, ("coat", "outer")), dict(t_low=-0.5, t_high=3, warmth={"coat": 3})),
            ("canvas_shoes_cold", 7, candidate(T, J, ("canvas_shoes", "shoes"), ("jacket", "outer")),
             dict(t_low=7.5, t_high=12, warmth={"jacket": 2})),
            ("shoes_cold", 14, candidate(T, ("trousers", "bottom"), ("shoes", "shoes")), dict(t_low=14.5, t_high=20)),
            ("sandals_cold", 14, candidate(T, ("shorts", "bottom"), ("sandals", "shoes")), dict(t_low=14.5, t_high=24)),
            ("flat_sandals_cold", 14, candidate(T, ("shorts", "bottom"), ("flat_sandals", "shoes")),
             dict(t_low=14.5, t_high=24)),
            ("sweatshirt_hot", 25, candidate(("sweatshirt", "top"), J, S), dict(t_low=20, t_high=24.5)),
            ("hoodie_hot", 25, candidate(("hoodie", "top"), J, S), dict(t_low=20, t_high=24.5)),
            ("jacket_hot", 25, candidate(T, J, S, ("jacket", "outer")), dict(t_low=24.5, t_high=28, warmth={"jacket": 1})),
            ("tall_boots_hot", 21, candidate(T, J, ("tall_boots", "shoes")), dict(t_low=15, t_high=20.5)),
            ("warm_shoes", 11, candidate(T, J, ("ankle_boots", "shoes"), ("jacket", "outer")),
             dict(t_low=10.5, t_high=14, warmth={"ankle_boots": 3})),
            ("headwear_medium", 13, candidate(T, J, S, ("jacket", "outer"), ("hat", "accessory")),
             dict(t_low=12.5, t_high=16, warmth={"hat": 2})),
            ("headwear_warm", 7, candidate(T, J, S, ("jacket", "outer"), ("hat", "accessory")),
             dict(t_low=6.5, t_high=10, warmth={"hat": 3, "jacket": 2})),
            ("scarf_medium", 17, candidate(T, J, S, ("jacket", "outer"), ("scarf", "accessory")),
             dict(t_low=16.5, t_high=20, warmth={"scarf": 2})),
            ("scarf_warm", 9, candidate(T, J, S, ("jacket", "outer"), ("scarf", "accessory")),
             dict(t_low=8.5, t_high=12, warmth={"scarf": 3, "jacket": 2})),
            ("scarf_any", 23, candidate(T, J, S, ("scarf", "accessory")), dict(t_low=22.5, t_high=26)),
            ("gloves", 12, candidate(T, J, S, ("jacket", "outer"), ("gloves", "accessory")), dict(t_low=11.5, t_high=15)),
        ]
        for key, value, cand, kw in cases:
            with self.subTest(key):
                self.changes(key, value, cand, **kw)

    def test_precipitation(self):
        base = get_rules()
        info = PrecipitationInfo(rain_mm=0.4, snowfall_cm=0.4, probability_max=40)
        self.assertFalse(assess(info, base.cfg, "outdoor").rain)
        self.assertTrue(assess(info, ws.rules_for(custom(rain_mm=0.3), base).cfg, "outdoor").rain)
        self.assertFalse(assess(info, base.cfg, "outdoor").snow)
        self.assertTrue(assess(info, ws.rules_for(custom(snow_cm=0.3), base).cfg, "outdoor").snow)

    def test_retired_parameters_keep_system_behaviour(self):
        """Вилучені з інтерфейсу параметри (парасолька, добовий перепад, тепліший верхній одяг, сезонний виняток)
        і далі діють із системними значеннями, для користувача з власними значеннями."""
        base = get_rules()
        own = ws.rules_for(custom(class_cold=9), base)
        wet = PrecipitationInfo(rain_mm=2, snowfall_cm=0, probability_max=60)
        for rules in (base, own):
            self.assertTrue(assess(wet, rules.cfg, "outdoor").umbrella)
            ctx = cr.resolve_event_context(rules.cfg, date(2026, 10, 1), "walk", t_low=5, t_high=21)
            self.assertIn("Великий добовий перепад", " ".join(ctx.notes))
        self.assertEqual(ws.ranking_config_for(own, rk.load_ranking_config())["cool_outer_priority"]["fresh_t_min_below"],
                         rk.load_ranking_config()["cool_outer_priority"]["fresh_t_min_below"])

    def test_fractional_limit_in_message(self):
        own = ws.rules_for(custom(shoes_cold=14.5), get_rules())
        cand = candidate(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"))
        ctx = cr.ContextInput(formality=None, venue="outdoor", t_low=14.2, t_high=20)
        con = cr.build_constraints(list(cand.items), ctx, own.reference, own.cfg, {}, {})
        text = " ".join(con.violations(cand))
        self.assertIn("мінімальна температура 14,2 °C нижча за межу 14,5 °C", text)
        self.assertNotIn("T_low", text)      # фактична температура й межа без округлення
        self.assertEqual([cr.deg(x) for x in (10, 10.0, 14.5, -2.5, -0.04, 7.25)], ["10", "10", "14,5", "-2,5", "0", "7,2"])
        self.assertFalse(violations(own, cand, t_low=14.5, t_high=20))


class ProfileSettingsTests(TestCase):
    """Збереження налаштувань у профілі: лише відмінності, неактивні значення, помилкове збереження."""

    def setUp(self):
        User = get_user_model()
        self.a = User.objects.create_user(email="a@example.net", password="S3cure-pass-123").profile
        self.b = User.objects.create_user(email="b@example.net", password="S3cure-pass-123").profile

    def fresh(self, profile):
        profile.refresh_from_db()
        return profile

    def test_new_profile_uses_suggested(self):
        self.assertEqual(self.a.weather_settings, {})
        self.assertIs(ws.rules_for(self.a), get_rules())

    def test_save_settings_stores_only_differences(self):
        sv = ws.system_values()
        ws.save_settings(self.a, {**sv, "class_cold": 5})                      # усі поля форми, змінено одне
        self.assertEqual(self.fresh(self.a).weather_settings, {"version": 1, "mode": "custom", "values": {"class_cold": 5}})
        self.assertEqual(ws.rules_for(self.fresh(self.a)).cfg["class_cuts"]["M"], 5)
        self.assertIs(ws.rules_for(self.fresh(self.b)), get_rules())            # інший користувач не зачеплений
        ws.save_settings(self.a, {"class_cold": 6.5})                           # нове значення діє одразу
        self.assertEqual(ws.rules_for(self.fresh(self.a)).cfg["class_cuts"]["M"], 6.5)
        ws.save_settings(self.a, {"class_cold": 10})                            # рівне запропонованому - не перевизначення
        self.assertEqual(self.fresh(self.a).weather_settings, {"version": 1, "mode": "system", "values": {}})
        self.assertIs(ws.rules_for(self.fresh(self.a)), get_rules())
        ws.save_settings(self.a, {"class_cold": 5})
        ws.restore_suggested(self.a)
        self.assertEqual(self.fresh(self.a).weather_settings, {"version": 1, "mode": "system", "values": {}})

    def test_inactive_values_not_activated(self):
        self.a.weather_settings = {"version": 1, "mode": "system", "values": {"class_cold": 5, "shoes_cold": 15,
                                                                            "warmer_outer": 9}}
        self.a.save(update_fields=["weather_settings"])
        a = self.fresh(self.a)
        self.assertEqual(ws.inactive_count(a), 1)                               # рівне запропонованому й вилучене - не рахуються
        self.assertEqual(ws.effective_values(a)["class_cold"], 10)              # поля показують те, що діє
        self.assertIs(ws.rules_for(a), get_rules())
        ws.save_settings(a, ws.effective_values(a))                             # збереження без змін - запропоновані
        self.assertEqual(self.fresh(self.a).weather_settings["values"], {})
        self.assertEqual(ws.inactive_count(self.fresh(self.a)), 0)

    def test_invalid_save_changes_nothing(self):
        ws.save_settings(self.a, {"class_cold": 5})
        with self.assertRaises(ws.WeatherSettingsError):
            ws.save_settings(self.a, {"class_cold": 30})
        self.assertEqual(self.fresh(self.a).weather_settings["values"], {"class_cold": 5})


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class SubsystemConsistencyTests(TestCase):
    """Рекомендації, календар, капсули, повідомлення й зворотний зв'язок беруть ті самі власні значення."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        from outfits.tests import make_export
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = get_user_model().objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.profile = self.user.profile
        self.cuts, self.ranks, self.fb_cuts = [], [], []
        real_build, real_inputs = cr.build_constraints, None
        from outfits import feedback as fb
        from outfits.services import recommendation as rec
        real_inputs, real_fb = rec._ranking_inputs, fb.build

        def build(items, ctx, reference, cfg, *a, **k):
            self.cuts.append((cfg["class_cuts"]["M"], reference["shoes"].cold_limit))
            return real_build(items, ctx, reference, cfg, *a, **k)

        def inputs(*a, **k):
            out = real_inputs(*a, **k)
            self.ranks.append((out[0].class_cuts["M"], out[0].rank_cfg["cool_outer_priority"]["fresh_t_min_below"]))
            return out

        def fbuild(profile, current, cuts, *a, **k):
            self.fb_cuts.append(cuts["M"])
            return real_fb(profile, current, cuts, *a, **k)
        from outfits.services import day_outfits as do
        targets = [(cr, "build_constraints", build), (rec, "_ranking_inputs", inputs), (fb, "build", fbuild)]
        if hasattr(do, "_ranking_inputs"):              # імпортовано в модуль календаря напряму
            targets.append((do, "_ranking_inputs", inputs))
        for target, attr, new in targets:
            patcher = mock.patch.object(target, attr, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def own(self):
        ws.save_settings(self.profile, {"class_cold": 6.5, "shoes_cold": 12, "rain_mm": 0.2})
        self.profile.refresh_from_db()

    def assert_all(self, expected_cut, expected_shoes, expected_fresh):
        self.assertTrue(self.cuts)
        self.assertEqual(set(self.cuts), {(expected_cut, expected_shoes)})
        self.assertEqual(set(self.ranks), {(expected_cut, expected_fresh)})

    def test_recommendations_and_notes(self):
        from outfits.services.recommendation import RecommendationRequest, run
        req = RecommendationRequest(event="walk", day=date(2026, 10, 1), t_min=7, t_max=12,
                                    precipitation=PrecipitationInfo(rain_mm=0.3, snowfall_cm=0, probability_max=10))
        sys_res = run(self.profile, req, use_feedback=True)
        self.assert_all(10, 15, 12)
        self.assertFalse(any("дощ" in n for n in sys_res.weather_lines))
        self.cuts.clear(); self.ranks.clear(); self.fb_cuts.clear()
        self.own()
        res = run(self.profile, req, use_feedback=True)
        self.assertFalse(res.error)
        self.assert_all(6.5, 12, 12)
        self.assertTrue(any("дощ" in n for n in res.weather_lines))
        self.assertTrue(all(c == 6.5 for c in self.fb_cuts))

    def test_calendar_and_rule_check(self):
        from outfits.services.day_outfits import GroupEvent, run_group
        from outfits.services.recommendation import RecommendationRequest
        from planner.services.plans import rule_problems
        from planner.models import PlannerEvent
        self.own()
        req = RecommendationRequest(event="work", day=date(2026, 10, 1), t_min=7, t_max=12)
        run_group(self.profile, [GroupEvent(req, "Робота")], use_feedback=True)
        self.assert_all(6.5, 12, 12)
        self.assertTrue(self.fb_cuts and all(c == 6.5 for c in self.fb_cuts))
        self.cuts.clear()
        ev = PlannerEvent.objects.create(profile=self.profile, title="Подія", day=date(2026, 10, 1), event_type="work",
                                         start_time=time(9), end_time=time(18))
        from wardrobe.models import Item
        pick = {name: Item.objects.filter(profile=self.profile, subcategory__name=name).first()
                for name in ("Футболка", "Джинси", "Кросівки", "Куртка")}
        lines = [(pick["Футболка"], "top"), (pick["Джинси"], "bottom"), (pick["Кросівки"], "shoes"),
                 (pick["Куртка"], "outer")]
        rule_problems(self.profile, [ev], {ev.pk: (7, 12)}, lines)
        self.assertEqual(set(self.cuts), {(6.5, 12)})

    def test_capsules_grouping_and_problem(self):
        from capsules.engine.model import Need
        from capsules.engine.problem import CapsuleProblem
        from capsules.services_v3 import fetch_conditions
        from outfits import weather

        def fc(lat, lon, day, *a, **k):
            return SimpleNamespace(t_min=7.0, t_max=9.0)
        data = {"start": date(2026, 10, 1), "days": 2, "city_lat": 50.45, "city_lon": 30.52}
        with mock.patch.object(weather, "forecast", fc):
            sys_groups = fetch_conditions(data, self.profile)
            self.own()
            own_groups = fetch_conditions(data, self.profile)
        self.assertNotEqual([c.label for c, _ in sys_groups], [c.label for c, _ in own_groups])
        self.assertIn("холодно", sys_groups[0][0].label)                   # 7 °C < 10
        self.assertIn("прохолодно", own_groups[0][0].label)                # 7 °C >= 6,5
        self.cuts.clear(); self.ranks.clear()
        CapsuleProblem(self.profile, [Need(date(2026, 10, 1), "walk", 7, 9)])
        self.assert_all(6.5, 12, 12)
