"""Опади в «Образах на день»: дані Open-Meteo, пороги, м'який ключ ранжування, порада щодо парасольки.

Відповіді Open-Meteo імітуються (інтернет не потрібен). Інтеграційні тести з моделлю C перевіряють, що без опадів
порядок рекомендацій не змінюється, а жорсткі правила (набір допустимих кандидатів) не залежать від опадів.
"""
import io
import shutil
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from outfits import weather
from outfits.services.precipitation import PrecipitationInfo, assess
from outfits.tests import MODEL_READY, make_export
from outfits.tests_weather import TODAY, forecast_payload

CFG = {"precipitation": {"rain_mm": 0.5, "snow_cm": 0.5, "umbrella_probability": 50,
                         "open_shoe_codes": ["sandals", "flat_sandals"], "rain_outer_codes": ["raincoat"],
                         "snow_outer_min_warmth": 2}}


def payload(day, rain=0.0, showers=0.0, snow=0.0, prob=10, units=None, **kw):
    data = forecast_payload(day, prob=lambda local: prob, **kw)
    n = len(data["hourly"]["time"])
    for name, value in (("rain", rain), ("showers", showers), ("snowfall", snow)):
        data["hourly"][name] = [value(i) if callable(value) else value for i in range(n)]
    data["hourly_units"] = units or {"rain": "mm", "showers": "mm", "snowfall": "cm"}
    return data


class PrecipitationDataTests(SimpleTestCase):
    """Суми за інтервал події з погодинних полів rain, showers (мм) і snowfall (см)."""

    def fc(self, data, start=None, end=None):
        cache.clear()
        with mock.patch.object(weather, "_get_json", return_value=data) as get:
            out = weather.forecast(50.1, 30.6, TODAY, start, end, today=TODAY)
        return out, get.call_args[0][1]

    def test_requests_rain_showers_snowfall_in_mm(self):
        fc, params = self.fc(payload(TODAY, rain=0.1, showers=0.05, snow=0.02))
        self.assertIn("rain", params["hourly"].split(","))
        self.assertIn("showers", params["hourly"].split(","))
        self.assertIn("snowfall", params["hourly"].split(","))
        self.assertNotIn("precipitation", params["hourly"].split(","))
        self.assertEqual(params["precipitation_unit"], "mm")
        # Інтервал 08:00-20:00: мітки 09:00 ... 20:00 (кожна - сума за попередню годину) - 12 годин.
        self.assertAlmostEqual(fc.rain_mm, 12 * 0.15, places=2)
        self.assertAlmostEqual(fc.snowfall_cm, 12 * 0.02, places=2)

    def test_custom_interval_counts_overlapping_hours_only(self):
        fc, _ = self.fc(payload(TODAY, rain=1.0), time(10), time(12))    # з запасом 09:00-13:00 -> 4 години
        self.assertEqual(fc.rain_mm, 4.0)

    def test_missing_values_wrong_units_and_absent_fields_mean_no_data(self):
        gap = payload(TODAY, rain=0.3)
        gap["hourly"]["rain"][14] = None                                  # пропуск усередині інтервалу
        self.assertIsNone(self.fc(gap)[0].rain_mm)
        inch = payload(TODAY, rain=0.3, units={"rain": "inch", "showers": "inch", "snowfall": "inch"})
        fc = self.fc(inch)[0]
        self.assertIsNone(fc.rain_mm)
        self.assertIsNone(fc.snowfall_cm)
        old = forecast_payload(TODAY)                                     # відповідь без полів опадів
        fc = self.fc(old)[0]
        self.assertEqual((fc.rain_mm, fc.snowfall_cm), (None, None))
        self.assertIsNotNone(fc.t_min)                                    # температура працює як раніше

    def test_missing_units_mean_no_data(self):
        """Регресія: без hourly_units (або без одиниць конкретного поля) одиниці не вважаються правильними."""
        data = payload(TODAY, rain=0.3, snow=0.2)
        del data["hourly_units"]
        fc = self.fc(data)[0]
        self.assertEqual((fc.rain_mm, fc.snowfall_cm), (None, None))
        data = payload(TODAY, rain=0.3, snow=0.2, units={"rain": "mm", "showers": "mm"})   # немає одиниць снігу
        fc = self.fc(data)[0]
        self.assertAlmostEqual(fc.rain_mm, 3.6, places=2)
        self.assertIsNone(fc.snowfall_cm)
        data = payload(TODAY, rain=0.3, showers=0.1, units={"rain": "mm", "snowfall": "cm"})  # немає одиниць злив
        self.assertIsNone(self.fc(data)[0].rain_mm)

    def test_non_numeric_values_mean_no_data(self):
        data = payload(TODAY, rain=0.3)
        data["hourly"]["rain"][14] = "0.3"
        self.assertIsNone(self.fc(data)[0].rain_mm)

    def test_missing_hourly_stamp_in_interval_means_no_data(self):
        """Регресія: бракує погодинної мітки, потрібної для суми (година після кінця неповного інтервалу),
        хоча для температури інтервал покрито повністю."""
        lo, hi = datetime(2026, 3, 20, 9, 30), datetime(2026, 3, 20, 13, 30)
        hours = [datetime(2026, 3, 20, h) for h in range(0, 24)]
        full = [(t, 5.0, 10) for t in hours]
        data = {"hourly": {"rain": [1.0] * 24, "snowfall": [0.0] * 24},
                "hourly_units": {"rain": "mm", "snowfall": "cm"}}
        self.assertEqual(weather.precipitation_sums(data, full, lo, hi, "Europe/Kyiv"), (5.0, 0.0))   # 10:00-14:00
        gap = [r for r in full if r[0].hour != 14]
        data_gap = {"hourly": {"rain": [1.0] * 23, "snowfall": [0.0] * 23}, "hourly_units": data["hourly_units"]}
        self.assertEqual(weather.precipitation_sums(data_gap, gap, lo, hi, "Europe/Kyiv"), (None, None))
        inner = [r for r in full if r[0].hour != 11]
        self.assertEqual(weather.precipitation_sums(data_gap, inner, lo, hi, "Europe/Kyiv"), (None, None))
        # Години, якої не існує через перехід на літній час (29.03.2026, 03:00 у Києві), не вимагаються.
        dst = [(datetime(2026, 3, 29, h), 5.0, 10) for h in range(0, 24) if h != 3]
        data_dst = {"hourly": {"rain": [0.5] * 23, "snowfall": [0.0] * 23}, "hourly_units": data["hourly_units"]}
        rain, _ = weather.precipitation_sums(data_dst, dst, datetime(2026, 3, 29, 1), datetime(2026, 3, 29, 5),
                                             "Europe/Kyiv")
        self.assertEqual(rain, 1.5)                                       # 02:00, 04:00, 05:00

    def test_model_without_showers_uses_rain_only(self):
        data = payload(TODAY, rain=0.1)
        data["hourly"]["showers"] = [None] * len(data["hourly"]["time"])
        self.assertAlmostEqual(self.fc(data)[0].rain_mm, 1.2, places=2)


class PrecipitationThresholdTests(SimpleTestCase):
    """Пороги дощу й снігу, порада щодо парасольки й відсутні дані."""

    def test_thresholds_are_inclusive_and_types_independent(self):
        a = assess(PrecipitationInfo(0.5, 0.0, 10), CFG)
        self.assertEqual((a.rain, a.snow, a.umbrella), (True, False, False))
        a = assess(PrecipitationInfo(0.49, 0.49, 90), CFG)
        self.assertEqual((a.rain, a.snow, a.umbrella), (False, False, False))
        self.assertTrue(any("невеликі опади" in n for n in a.notes))
        a = assess(PrecipitationInfo(0.0, 0.5, 90), CFG)
        self.assertEqual((a.rain, a.snow, a.umbrella), (False, True, False))   # парасолька - лише за дощу
        a = assess(PrecipitationInfo(2.0, 1.0, 80), CFG)
        self.assertEqual((a.rain, a.snow, a.umbrella), (True, True, True))
        self.assertTrue(any("парасольку" in n and "80 %" in n for n in a.notes))

    def test_umbrella_probability_threshold(self):
        self.assertFalse(assess(PrecipitationInfo(1.0, 0.0, 49), CFG).umbrella)
        self.assertTrue(assess(PrecipitationInfo(1.0, 0.0, 50), CFG).umbrella)
        self.assertFalse(assess(PrecipitationInfo(1.0, 0.0, None), CFG).umbrella)

    def test_missing_data(self):
        self.assertEqual(assess(None, CFG).notes, [])
        a = assess(PrecipitationInfo(None, None, 70), CFG)
        self.assertEqual((a.rain, a.snow, a.umbrella), (False, False, False))
        self.assertTrue(any("недоступні" in n for n in a.notes))
        a = assess(PrecipitationInfo(None, 1.0, 70), CFG)
        self.assertEqual((a.rain, a.snow), (False, True))
        self.assertTrue(any("Немає даних про дощ" in n for n in a.notes))

    def test_config_holds_thresholds(self):
        from outfits.services.engine import get_rules
        p = get_rules().cfg["precipitation"]
        self.assertEqual((p["rain_mm"], p["snow_cm"], p["umbrella_probability"]), (0.5, 0.5, 50))


class PrecipitationKeyTests(SimpleTestCase):
    """М'який ключ ранжування за опадами: закрите взуття, плащ, теплий верхній одяг, порядок після температури."""

    # Умовні межі класів для тестових даних (не чинна конфігурація).
    CUTS = {"H": 25, "W": 18, "M": 6, "C": 0}

    def inputs(self, rain=False, snow=False, venue="outdoor", t=(8, 12)):
        from outfits.services.ranking import RankingInputs
        reference = {"raincoat": SimpleNamespace(w_typ=2), "jacket": SimpleNamespace(w_typ=2),
                     "denim_jacket": SimpleNamespace(w_typ=1), "coat": SimpleNamespace(w_typ=3)}
        ctx = SimpleNamespace(t_low=t[0], t_high=t[1], event="walk", rain=rain, snow=snow)
        return RankingInputs(ctx=ctx, venue_key=venue, reference=reference, rank_cfg={}, class_cuts=self.CUTS,
                             precip_cfg=CFG["precipitation"])

    @staticmethod
    def cand(*pairs):
        items = [SimpleNamespace(id=f"i{k}", code=code) for k, (code, _) in enumerate(pairs)]
        return SimpleNamespace(items=items, roles=[r for _, r in pairs])

    def key(self, cand, **kw):
        from outfits.services.ranking import precipitation_key
        return precipitation_key(cand, self.inputs(**kw))

    def test_rain_prefers_closed_shoes_then_raincoat(self):
        raincoat_sandals = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("sandals", "shoes"), ("raincoat", "outer"))
        jacket_boots = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("jacket", "outer"))
        raincoat_boots = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("raincoat", "outer"))
        keys = [self.key(c, rain=True) for c in (raincoat_boots, jacket_boots, raincoat_sandals)]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(keys[0], (0, 0, 0))

    def test_snow_prefers_warm_outer_by_warmth(self):
        light = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("denim_jacket", "outer"))
        warm = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("coat", "outer"))
        self.assertLess(self.key(warm, snow=True), self.key(light, snow=True))
        self.assertEqual(self.key(warm, snow=True), (0, 0, 0))

    def test_mixed_applies_both(self):
        coat = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("coat", "outer"))
        raincoat = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("raincoat", "outer"))
        self.assertEqual(self.key(coat, rain=True, snow=True), (0, 1, 0))
        self.assertEqual(self.key(raincoat, rain=True, snow=True), (0, 0, 0))   # плащ має утеплення 2

    def test_neutral_without_precipitation_indoor_or_unknown(self):
        sandals = self.cand(("tshirt", "top"), ("jeans", "bottom"), ("sandals", "shoes"))
        self.assertEqual(self.key(sandals), (0, 0, 0))
        self.assertEqual(self.key(sandals, rain=True, venue="indoor"), (0, 0, 0))
        self.assertEqual(self.key(sandals, rain=True, venue="unknown"), (0, 0, 0))
        self.assertNotEqual(self.key(sandals, rain=True, venue="indoor_commute"), (0, 0, 0))

    def test_temperature_priority_comes_first(self):
        """У теплу погоду (T_max >= 18) утеплювальний плащ програє легкому образу вже за погодним ключем."""
        from outfits.services.ranking import model_key, sort_key
        raincoat = SimpleNamespace(candidate=self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                                                       ("raincoat", "outer")), logit=9.0)
        light = SimpleNamespace(candidate=self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes")),
                                logit=1.0)
        inp = self.inputs(rain=True, t=(19, 24))
        inp.rank_cfg = {"heat_heavy_layer_codes": []}
        self.assertLess(model_key(light, inp), model_key(raincoat, inp))
        self.assertLess(sort_key(light, inp), sort_key(raincoat, inp))
        cold = self.inputs(rain=True, t=(8, 12))                          # прохолодно: обидва ключі погоди рівні
        no_outer = SimpleNamespace(candidate=self.cand(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"),
                                                       ("jacket", "outer")), logit=9.0)
        self.assertLess(model_key(raincoat, cold), model_key(no_outer, cold))


class ForecastDetectionTests(SimpleTestCase):
    """Опади враховуються лише тоді, коли температури у формі взято з того самого прогнозу."""

    def detect(self, params, t_min, t_max, fc=None, error=False):
        from outfits.views import _forecast_precipitation
        fc = fc or SimpleNamespace(t_min=5.0, t_max=9.0, rain_mm=1.2, snowfall_cm=0.0, precipitation_probability_max=70)
        data = {"t_min": t_min, "t_max": t_max, "day": TODAY}
        side = weather.WeatherError("немає") if error else None
        with mock.patch("outfits.weather.forecast", return_value=fc, side_effect=side) as m:
            return _forecast_precipitation(params, data), m

    PARAMS = {"w_auto": "x", "w_lat": "50.1", "w_lon": "30.6", "w_start": "", "w_end": ""}

    def test_forecast_temperatures_enable_precipitation(self):
        info, m = self.detect(self.PARAMS, 5.0, 9.0)
        self.assertEqual(info, PrecipitationInfo(1.2, 0.0, 70))
        self.assertEqual(m.call_args[0][:3], (50.1, 30.6, TODAY))

    def test_manual_or_edited_temperatures_ignore_precipitation(self):
        self.assertIsNone(self.detect(dict(self.PARAMS, w_auto=""), 5.0, 9.0)[0])
        self.assertIsNone(self.detect(self.PARAMS, 6.0, 9.0)[0])
        self.assertIsNone(self.detect(self.PARAMS, None, None)[0])
        self.assertIsNone(self.detect(dict(self.PARAMS, w_lat="x"), 5.0, 9.0)[0])
        self.assertIsNone(self.detect(dict(self.PARAMS, w_start="10:00"), 5.0, 9.0)[0])

    def test_unavailable_forecast_gives_no_effect(self):
        info, _ = self.detect(self.PARAMS, 5.0, 9.0, error=True)
        self.assertEqual(info, PrecipitationInfo())
        self.assertFalse(assess(info, CFG).rain)


TMP_MEDIA = tempfile.mkdtemp(prefix="precip-test-media-")


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class PrecipitationPipelineTests(TestCase):
    """З моделлю C: опади змінюють лише порядок образів, а не набір допустимих; капсули опадів не враховують."""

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
        self.user = get_user_model().objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.profile = self.user.profile

    def req(self, precipitation=None, t=(4, 9)):
        from outfits.services.recommendation import RecommendationRequest
        return RecommendationRequest(event="walk", day=date(2026, 10, 20), t_min=t[0], t_max=t[1],
                                     precipitation=precipitation)

    @staticmethod
    def order(res):
        return [(sorted(p.item.pk for p in o.items), o.keys.get("stream")) for o in res.outfits]

    def test_no_precipitation_keeps_order_and_rules(self):
        from outfits.services.recommendation import run
        base = run(self.profile, self.req())
        dry = run(self.profile, self.req(PrecipitationInfo(0.0, 0.0, 20)))
        weak = run(self.profile, self.req(PrecipitationInfo(0.3, 0.2, 90)))
        unknown = run(self.profile, self.req(PrecipitationInfo()))
        self.assertTrue(base.outfits)
        for other in (dry, weak, unknown):
            self.assertEqual(self.order(other), self.order(base))
        self.assertEqual(base.weather_lines, [])

    def test_rain_and_snow_change_only_ranking_not_admissibility(self):
        from outfits.services.recommendation import run
        base = run(self.profile, self.req())
        for info in (PrecipitationInfo(3.0, 0.0, 80), PrecipitationInfo(0.0, 2.0, 80), PrecipitationInfo(3.0, 2.0, 80)):
            res = run(self.profile, self.req(info))
            self.assertEqual(res.candidates, base.candidates)              # жорсткі правила ті самі
            self.assertTrue(res.weather_lines)
            first = res.outfits[0].keys
            same_weather = [o.keys["precipitation"] for o in res.outfits if o.keys["weather"] == first["weather"]
                            and o.keys.get("stream") == first.get("stream")]
            self.assertEqual(first["precipitation"], min(same_weather))
        rain = run(self.profile, self.req(PrecipitationInfo(3.0, 0.0, 80)))
        self.assertTrue(any("парасольку" in n for n in rain.weather_lines))

    def test_capsules_do_not_use_precipitation(self):
        from capsules.engine.requirements import manual_condition
        from capsules.engine.universal import Occasion, UniversalProblem, UniversalSpec
        pr = UniversalProblem(self.profile, UniversalSpec(2, (manual_condition(4, 9, "autumn"),), (Occasion("walk"),)))
        self.assertTrue(all(not nc.inputs.ctx.rain and not nc.inputs.ctx.snow for nc in pr.need_ctx))

    def test_page_shows_advice_only_for_forecast_temperatures(self):
        self.client.force_login(self.user)
        fc = SimpleNamespace(t_min=4.0, t_max=9.0, rain_mm=2.5, snowfall_cm=0.0, precipitation_probability_max=80)
        params = {"event": "walk", "day": "2026-10-20", "t_min": "4", "t_max": "9", "w_auto": "k",
                  "w_lat": "50.1", "w_lon": "30.6", "w_label": "Київ", "w_start": "", "w_end": ""}
        with mock.patch("outfits.weather.forecast", return_value=fc):
            page = self.client.get(reverse("outfits:recommendations"), params)
            self.assertContains(page, "Рекомендовано взяти парасольку")
            self.assertContains(page, "Очікується дощ")
            manual = self.client.get(reverse("outfits:recommendations"), dict(params, t_min="5"))
        self.assertNotContains(manual, "парасольку")
