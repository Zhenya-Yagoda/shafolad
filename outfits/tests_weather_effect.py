"""Практична перевірка дії персональних погодних параметрів у реальних механізмах: рекомендації образів, календар
(денний підбір і перевірка збереженого плану) та капсули. Невеликий детермінований тестовий гардероб (16 речей з
outfits.tests.make_export), порівняння «до/після» зміни одного параметра за однакових інших умов.

Допустимість перевіряється за всіма оціненими кандидатами (capture) або допустимими образами капсули, а не лише за
першими образами, тож ранжування й диверсифікація не приховують дії параметра. Реальні дані користувача не
використовуються: тестова БД і тимчасовий MEDIA_ROOT."""
import copy
import io
import shutil
import tempfile
import unittest
from datetime import date, time
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from outfits.services import weather_settings as ws
from outfits.services.engine import get_rules
from outfits.services.precipitation import PrecipitationInfo
from outfits.services.recommendation import RecommendationRequest, run
from outfits.tests import MODEL_READY, TMP_MEDIA, make_export


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class WeatherParameterEffectTests(TestCase):
    """Зміна одного параметра змінює рекомендації, календар або капсули так, як очікується."""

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
        User = get_user_model()
        self.user = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.other = User.objects.create_user(email="other@example.com", password="S3cure-pass-123")
        from outfits.services.items import build_wardrobe
        from wardrobe.digitization import config as digit_config
        self.code_of = {i.id: i.code for i in build_wardrobe(self.profile, digit_config.fashionclip_revision()).items}

    @property
    def profile(self):
        self.user.profile.refresh_from_db()            # як новий запит: значення з БД
        return self.user.profile

    def save(self, **values):
        ws.save_settings(self.profile, values)

    # ---------------------------------------------------------------- рекомендації: усі оцінені кандидати
    def candidates(self, day, t_min, t_max, event="walk", **kw):
        cap = []
        res = run(self.profile, RecommendationRequest(event=event, day=day, t_min=t_min, t_max=t_max, **kw),
                  capture=cap, use_feedback=False)
        return res, [{self.code_of[i] for i in ids} for ids, _ in cap]

    def with_code(self, day, t_min, t_max, code):
        return any(code in c for c in self.candidates(day, t_min, t_max)[1])

    def assert_param_admits(self, values, day, t_min, t_max, code):
        """Без параметра річ не потрапляє в жоден кандидат, із ним - потрапляє; після відновлення - знову ні."""
        self.assertFalse(self.with_code(day, t_min, t_max, code), "до зміни")
        self.save(**values)
        self.assertTrue(self.with_code(day, t_min, t_max, code), "після зміни")
        ws.restore_suggested(self.profile)
        self.assertFalse(self.with_code(day, t_min, t_max, code), "після відновлення")

    def test_sneakers_lower_limit(self):
        self.assert_param_admits({"sneakers_cold": -10}, date(2026, 1, 20), -5, 2, "sneakers")

    def test_shoes_lower_limit(self):
        self.assert_param_admits({"shoes_cold": 10}, date(2026, 10, 1), 12, 16, "shoes")

    def test_warm_shoes_limit(self):
        from wardrobe.models import Item
        Item.objects.filter(profile=self.profile, subcategory__name="Черевики").update(warmth=3)
        self.assert_param_admits({"warm_shoes": 14}, date(2026, 10, 1), 12, 18, "ankle_boots")

    def test_jacket_upper_limit(self):
        self.assert_param_admits({"jacket_hot": 26}, date(2026, 9, 10), 25, 30, "jacket")

    def test_scarf_upper_limit(self):
        self.assert_param_admits({"scarf_any": 25}, date(2026, 9, 10), 23, 28, "scarf")

    def test_cold_bound_requires_outer(self):
        outer = {"coat", "jacket"}
        _, before = self.candidates(date(2026, 10, 1), 8, 14)
        self.assertTrue(before and all(c & outer for c in before))           # холодно: верхній одяг обов'язковий
        self.save(class_cold=5)
        _, after = self.candidates(date(2026, 10, 1), 8, 14)
        self.assertTrue(any(not (c & outer) for c in after))                 # прохолодно: можна без нього

    def test_warm_bound_changes_ranking(self):
        """Межа «Тепло» через пов'язаний поріг ранжування: за 12…17 °C спочатку образи з верхнім одягом, а з межею
        16 °C (день уже теплий) - без нього. Допустимість не змінюється."""
        def top(res):
            return {x.role for x in res.outfits[0].items}
        before, cand_before = self.candidates(date(2026, 10, 1), 12, 17)
        self.assertIn("outer", top(before))
        self.save(class_warm=16)
        after, cand_after = self.candidates(date(2026, 10, 1), 12, 17)
        self.assertNotIn("outer", top(after))
        self.assertEqual(sorted(map(sorted, cand_before)), sorted(map(sorted, cand_after)))

    def test_rain_threshold_changes_ranking(self):
        from wardrobe.models import STATUS_RETIRED, Item
        Item.objects.filter(profile=self.profile, subcategory__name__in=["Черевики", "Туфлі"]).update(status=STATUS_RETIRED)
        rain = PrecipitationInfo(rain_mm=0.3, snowfall_cm=0, probability_max=60)

        def shoes():
            res, _ = self.candidates(date(2026, 5, 20), 18, 26, precipitation=rain)
            return res, [next(x.item.subcategory.name for x in o.items if x.role == "shoes") for o in res.outfits]
        res, before = shoes()
        self.assertFalse(any("дощ" in n.lower() for n in res.weather_lines))
        self.assertNotEqual(before, sorted(before, key=lambda s: s == "Босоніжки"))     # босоніжки серед перших
        self.save(rain_mm=0.2)
        res, after = shoes()
        self.assertTrue(any("Очікується дощ" in n for n in res.weather_lines))
        self.assertEqual(after, sorted(after, key=lambda s: s == "Босоніжки"))          # за дощу - після закритого
        self.assertEqual(sorted(before), sorted(after))                                 # ті самі образи

    def test_snow_threshold(self):
        snow = PrecipitationInfo(rain_mm=0, snowfall_cm=0.3, probability_max=60)
        res, _ = self.candidates(date(2026, 1, 20), -3, 1, precipitation=snow)
        self.assertFalse(any("сніг" in n.lower() for n in res.weather_lines))
        self.save(snow_cm=0.2)
        res, _ = self.candidates(date(2026, 1, 20), -3, 1, precipitation=snow)
        self.assertTrue(any("Очікується сніг" in n for n in res.weather_lines))

    # ---------------------------------------------------------------- календар
    def test_calendar_day_selection_and_saved_plan(self):
        from outfits.services.day_outfits import GroupEvent, run_group
        from planner.models import PlannerEvent
        from planner.services.plans import rule_problems
        from wardrobe.models import Item
        req = RecommendationRequest(event="walk", day=date(2026, 1, 20), t_min=-5, t_max=2)

        def day_has_sneakers():
            cap = []
            run_group(self.profile, [GroupEvent(req, "Прогулянка")], capture=cap, use_feedback=False)
            return any(self.code_of[i] == "sneakers" for c in cap for i, _ in c)
        ev = PlannerEvent.objects.create(profile=self.user.profile, title="Прогулянка", day=date(2026, 1, 20),
                                         event_type="walk", start_time=time(10), end_time=time(12))
        pick = {n: Item.objects.filter(profile=self.user.profile, subcategory__name=n).first()
                for n in ("Футболка", "Джинси", "Кросівки", "Пальто")}
        lines = [(pick["Футболка"], "top"), (pick["Джинси"], "bottom"), (pick["Кросівки"], "shoes"),
                 (pick["Пальто"], "outer")]
        self.assertFalse(day_has_sneakers())
        self.assertTrue(rule_problems(self.profile, [ev], {ev.pk: (-5, 2)}, lines))     # збережений план не проходить
        self.save(sneakers_cold=-10)
        self.assertTrue(day_has_sneakers())
        self.assertEqual(rule_problems(self.profile, [ev], {ev.pk: (-5, 2)}, lines), [])

    # ---------------------------------------------------------------- капсули
    def test_capsule_problem(self):
        from capsules.engine.model import Need
        from capsules.engine.problem import CapsuleProblem

        def capsule_sneaker_outfits():
            prob = CapsuleProblem(self.profile, [Need(date(2026, 1, 20), "walk", -5, 2)])
            outfits, _ = prob.outfits_of(prob.items)
            return [o for o in outfits if prob.admissible(0, o.candidate)
                    and any(i.code == "sneakers" for i in o.candidate.items)]
        self.assertEqual(capsule_sneaker_outfits(), [])
        self.save(sneakers_cold=-10)
        self.assertTrue(capsule_sneaker_outfits())

    # ---------------------------------------------------------------- форма → БД → нова операція, ізоляція
    def test_saved_through_form_used_by_next_operation_and_isolated(self):
        base = get_rules()
        cfg, ref = copy.deepcopy(base.cfg), copy.deepcopy(base.reference)
        self.client.force_login(self.user)
        data = {"weather_action": "save", **{f"w_{p.key}": ws.format_value(v) for p, v in
                                             ((p, ws.system_values()[p.key]) for p in ws.PARAMS)}}
        data["w_sneakers_cold"] = "-10"
        self.client.post(reverse("wardrobe:profile_parameters"), data)
        self.assertTrue(self.with_code(date(2026, 1, 20), -5, 2, "sneakers"))     # одразу нове значення
        self.assertEqual(self.other.profile.weather_settings, {})                  # інший користувач не зачеплений
        self.assertIs(ws.rules_for(self.other.profile), base)
        self.assertEqual(base.cfg, cfg)                                             # глобальна конфігурація незмінна
        self.assertEqual(base.reference, ref)
        self.client.post(reverse("wardrobe:profile_parameters"), {"weather_action": "restore"})
        self.assertFalse(self.with_code(date(2026, 1, 20), -5, 2, "sneakers"))    # відновлення діє одразу
