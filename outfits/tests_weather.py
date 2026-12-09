"""Погода Open-Meteo: прогноз, пошук міста, сторінки погоди й координати профілю.

Усі відповіді сервісу імітуються, інтернет не потрібен.
"""
import io
import shutil
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from outfits import weather
from outfits.weather import WeatherError

User = get_user_model()
KYIV = ZoneInfo("Europe/Kyiv")
TODAY = date(2026, 3, 20)


def forecast_payload(first_day, days=2, value=lambda local: float(local.hour), drop=(), prob=lambda local: 10):
    """Погодинні дані як у відповіді Open-Meteo з timeformat=unixtime: кожна година UTC за вказані місцеві дні."""
    start = datetime.combine(first_day, time(0), KYIV).astimezone(timezone.utc)
    end = datetime.combine(first_day + timedelta(days=days), time(0), KYIV).astimezone(timezone.utc)
    times, temps, probs = [], [], []
    t = start
    while t < end:
        local = t.astimezone(KYIV).replace(tzinfo=None)
        if local not in drop:
            times.append(int(t.timestamp()))
            temps.append(value(local))
            probs.append(prob(local))
        t += timedelta(hours=1)
    return {"timezone": "Europe/Kyiv", "utc_offset_seconds": 7200,
            "hourly": {"time": times, "temperature_2m": temps, "precipitation_probability": probs}}


class ForecastServiceTests(TestCase):
    """Прогноз: температурне вікно, перехід на літній час, межі дат, неповні дані, повтор запиту й кеш."""

    def setUp(self):
        cache.clear()

    def run_fc(self, payload, day, start=None, end=None, today=TODAY):
        cache.clear()                                                     # кожна перевірка - зі своєю відповіддю
        with mock.patch.object(weather, "_get_json", return_value=payload) as get:
            return weather.forecast(50.1, 30.6, day, start, end, today=today), get

    def test_default_window_without_margin(self):
        fc, _ = self.run_fc(forecast_payload(TODAY), TODAY)
        self.assertEqual((fc.t_min, fc.t_max), (8, 20))
        self.assertEqual((fc.interval_start.hour, fc.interval_end.hour), (8, 20))
        self.assertFalse(fc.with_margin)

    def test_custom_interval_with_one_hour_margin(self):
        fc, _ = self.run_fc(forecast_payload(TODAY), TODAY, time(10), time(12))
        self.assertEqual((fc.t_min, fc.t_max), (9, 13))
        self.assertTrue(fc.with_margin)

    def test_interval_across_midnight(self):
        fc, _ = self.run_fc(forecast_payload(TODAY), TODAY, time(22), time(2))
        self.assertEqual((fc.t_min, fc.t_max), (0, 23))                  # 21:00 ... 03:00 наступного дня
        self.assertEqual(fc.interval_end.date(), TODAY + timedelta(days=1))

    def test_spring_dst_day_uses_local_time(self):
        dst = date(2026, 3, 29)                                           # 03:00 -> 04:00 у Києві
        fc, _ = self.run_fc(forecast_payload(dst), dst, today=dst)
        self.assertEqual((fc.t_min, fc.t_max), (8, 20))
        fc, _ = self.run_fc(forecast_payload(dst), dst, time(2), time(5), today=dst)
        self.assertEqual((fc.t_min, fc.t_max), (1, 6))                    # 01:00-06:00, години 03:00 не існує

    def test_autumn_dst_day_uses_local_time(self):
        dst = date(2026, 10, 25)                                          # 04:00 -> 03:00 у Києві
        fc, _ = self.run_fc(forecast_payload(dst), dst, today=dst)
        self.assertEqual((fc.t_min, fc.t_max), (8, 20))

    def test_precipitation_probability_is_max_over_window(self):
        payload = forecast_payload(TODAY, prob=lambda local: 70 if local.hour == 15 else (95 if local.hour == 23 else 5))
        fc, _ = self.run_fc(payload, TODAY)
        self.assertEqual(fc.precipitation_probability_max, 70)            # 23:00 поза 08:00-20:00

    def test_past_date_and_beyond_horizon_rejected(self):
        with self.assertRaisesRegex(WeatherError, "минулих"):
            self.run_fc(forecast_payload(TODAY), TODAY - timedelta(days=1))
        with self.assertRaisesRegex(WeatherError, "Прогноз доступний лише до"):
            self.run_fc(forecast_payload(TODAY), TODAY + timedelta(days=weather.FORECAST_DAYS_MAX))

    def test_partially_covered_interval_is_not_returned(self):
        payload = forecast_payload(TODAY, drop={datetime.combine(TODAY, time(14))})
        with self.assertRaisesRegex(WeatherError, "не покриває"):
            self.run_fc(payload, TODAY)
        payload = forecast_payload(TODAY, days=1)                         # ніч наступного дня відсутня
        with self.assertRaisesRegex(WeatherError, "не покриває"):
            self.run_fc(payload, TODAY, time(22), time(2))

    def test_incomplete_and_error_payloads(self):
        with self.assertRaisesRegex(WeatherError, "неповні"):
            self.run_fc({"timezone": "Europe/Kyiv", "hourly": {"time": [1, 2], "temperature_2m": [1]}}, TODAY)
        with self.assertRaisesRegex(WeatherError, "помилку"):
            self.run_fc({"error": True, "reason": "bad"}, TODAY)

    def test_network_failure_retries_once_then_reports(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")) as op:
            with self.assertRaisesRegex(WeatherError, "недоступний"):
                weather._get_json(weather.FORECAST_URL, {"a": 1})
            self.assertEqual(op.call_count, 2)

    def test_incomplete_response_is_not_cached(self):
        bad = {"timezone": "Europe/Kyiv", "hourly": {"time": [1], "temperature_2m": []}}
        with mock.patch.object(weather, "_get_json", side_effect=[bad, forecast_payload(TODAY)]) as get:
            with self.assertRaises(WeatherError):
                weather.forecast(50.1, 30.6, TODAY, today=TODAY)
            fc = weather.forecast(50.1, 30.6, TODAY, today=TODAY)
            self.assertEqual(get.call_count, 2)
        self.assertEqual((fc.t_min, fc.t_max), (8, 20))

    def test_forecast_is_cached_between_requests(self):
        payload = forecast_payload(TODAY)
        with mock.patch.object(weather, "_get_json", return_value=payload) as get:
            weather.forecast(50.1, 30.6, TODAY, today=TODAY)
            weather.forecast(50.1, 30.6, TODAY, today=TODAY)
            self.assertEqual(get.call_count, 1)


class GeocodeTests(TestCase):
    """Пошук міста: кілька варіантів на вибір, порожній запит і відсутність результатів."""

    def setUp(self):
        cache.clear()

    def test_several_places_returned_for_choice(self):
        data = {"results": [
            {"name": "Обухів", "admin1": "Київська область", "country": "Україна", "latitude": 50.1, "longitude": 30.6,
             "timezone": "Europe/Kyiv"},
            {"name": "Обухів", "admin1": "Інша область", "country": "Україна", "latitude": 49.0, "longitude": 31.0,
             "timezone": "Europe/Kyiv"}]}
        with mock.patch.object(weather, "_get_json", return_value=data):
            places = weather.geocode("Обухів")
        self.assertEqual([p.label for p in places], ["Обухів, Київська область, Україна", "Обухів, Інша область, Україна"])

    def test_not_found_and_empty(self):
        with mock.patch.object(weather, "_get_json", return_value={}):
            with self.assertRaisesRegex(WeatherError, "не знайдено"):
                weather.geocode("Неіснуюче")
        with self.assertRaisesRegex(WeatherError, "Вкажіть місто"):
            weather.geocode("  ")


class WeatherViewsAndProfileTests(TestCase):
    """Сторінки погоди потребують входу; прогноз не змінює профіль; місто зберігається в профілі."""

    def setUp(self):
        cache.clear()
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="me@example.com", password="S3cure-pass-123")
        self.client.force_login(self.user)

    def test_endpoints_require_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("outfits:weather_forecast")).status_code, 302)

    def test_forecast_endpoint_does_not_change_profile(self):
        payload = forecast_payload(TODAY)
        with mock.patch.object(weather, "_get_json", return_value=payload), \
                mock.patch("django.utils.timezone.localdate", return_value=TODAY):
            res = self.client.get(reverse("outfits:weather_forecast"),
                                  {"lat": "50.1", "lon": "30.6", "day": TODAY.isoformat()}).json()
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["t_min"], res["t_max"], res["interval"]), (8, 20, "08:00–20:00"))
        self.assertIn("Open-Meteo", res["attribution"])
        self.user.profile.refresh_from_db()
        self.assertIsNone(self.user.profile.base_lat)

    def test_end_time_without_start_rejected(self):
        res = self.client.get(reverse("outfits:weather_forecast"),
                              {"lat": "50.1", "lon": "30.6", "day": TODAY.isoformat(), "end": "12:00"}).json()
        self.assertFalse(res["ok"])

    def test_profile_saves_chosen_city_and_clears_old_coordinates(self):
        url = reverse("wardrobe:profile_parameters")
        with mock.patch.object(weather, "_get_json") as get:
            self.client.post(url, {"base_location_name": "Обухів, Київська область, Україна",
                                   "geo_label": "Обухів, Київська область, Україна", "geo_lat": "50.1", "geo_lon": "30.6"})
            get.assert_not_called()                                       # збереження не залежить від мережі
        profile = self.user.profile
        profile.refresh_from_db()
        self.assertEqual((float(profile.base_lat), float(profile.base_lon)), (50.1, 30.6))
        self.client.post(url, {"base_location_name": "Львів"})            # нове місто без вибору координат
        profile.refresh_from_db()
        self.assertEqual(profile.base_location_name, "Львів")
        self.assertIsNone(profile.base_lat)
        self.client.post(url, {"base_location_name": "Львів", "preferred_colors": []})  # інші параметри зберігаються
        profile.refresh_from_db()
        self.assertEqual(profile.base_location_name, "Львів")


try:
    from outfits.tests import MODEL_READY, make_export
except ImportError:  # pragma: no cover
    MODEL_READY = False


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix="weather-test-media-"))
class ManualEqualsAutoTests(TestCase):
    """З моделлю C: температури з прогнозу й ті самі температури, введені вручну, дають однакові рекомендації."""

    def test_same_temperatures_give_same_recommendations(self):
        from outfits.services.recommendation import RecommendationRequest, run
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        demo = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        day = date(2026, 7, 15)
        payload = forecast_payload(day, value=lambda local: 18.0 + local.hour / 2)
        with mock.patch.object(weather, "_get_json", return_value=payload):
            fc = weather.forecast(50.1, 30.6, day, today=day)
        auto = run(demo.profile, RecommendationRequest(event="walk", day=day, t_min=fc.t_min, t_max=fc.t_max))
        manual = run(demo.profile, RecommendationRequest(event="walk", day=day, t_min=22.0, t_max=28.0))
        self.assertEqual((fc.t_min, fc.t_max), (22.0, 28.0))
        ids = lambda r: [sorted(p.item.pk for p in o.items) for o in r.outfits]   # noqa: E731
        self.assertTrue(auto.outfits)
        self.assertEqual(ids(auto), ids(manual))
        self.assertEqual([o.logit for o in auto.outfits], [o.logit for o in manual.outfits])


class WeatherRefinementTests(TestCase):
    """Фільтр країн у пошуку, обидва поля часу або жодного, кешування лише повних відповідей."""

    CHERKASY = {"results": [
        {"id": 710791, "name": "Черкаси", "admin1": "Черкаська область", "country": "Україна", "country_code": "UA",
         "latitude": 49.44, "longitude": 32.06, "timezone": "Europe/Kyiv"},
        {"id": 1, "name": "Черкаси", "admin1": "Регіон", "country": "Росія", "country_code": "RU",
         "latitude": 55.0, "longitude": 40.0, "timezone": "Europe/Moscow"},
        {"id": 2, "name": "Черкаси", "admin1": "Регіон", "country": "", "country_code": "ru",
         "latitude": 56.0, "longitude": 41.0, "timezone": "Europe/Moscow"},
        {"id": 3, "name": "Cherkasy", "admin1": "Ontario", "country": "Канада", "country_code": "CA",
         "latitude": 43.0, "longitude": -79.0, "timezone": "America/Toronto"}]}

    def setUp(self):
        cache.clear()
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="me@example.com", password="S3cure-pass-123")
        self.client.force_login(self.user)

    def test_russian_results_are_filtered_but_other_countries_kept(self):
        with mock.patch.object(weather, "_get_json", return_value=self.CHERKASY):
            places = weather.geocode("Черкаси")
        self.assertEqual([p.label for p in places], ["Черкаси, Черкаська область, Україна", "Cherkasy, Ontario, Канада"])
        self.assertEqual(places[0].id, 710791)

    def test_endpoint_used_by_both_pages_filters_russia(self):
        with mock.patch.object(weather, "_get_json", return_value=self.CHERKASY):
            res = self.client.get(reverse("outfits:weather_geocode"), {"q": "Черкаси"}).json()
        self.assertEqual([r["label"] for r in res["results"]],
                         ["Черкаси, Черкаська область, Україна", "Cherkasy, Ontario, Канада"])
        self.assertTrue(all("Росія" not in r["label"] for r in res["results"]))
        self.assertEqual(res["results"][0]["id"], 710791)
        profile_page = self.client.get(reverse("wardrobe:profile_parameters"))
        self.assertContains(profile_page, reverse("outfits:weather_geocode"))       # той самий фільтрований сервіс

    def test_only_russian_results_means_not_found(self):
        only_ru = {"results": [r for r in self.CHERKASY["results"] if r["country_code"].upper() == "RU"]}
        with mock.patch.object(weather, "_get_json", return_value=only_ru):
            with self.assertRaisesRegex(WeatherError, "не знайдено"):
                weather.geocode("Черкаси")

    def test_time_both_or_neither(self):
        url = reverse("outfits:weather_forecast")
        base = {"lat": "50.1", "lon": "30.6", "day": TODAY.isoformat()}
        for extra in ({"start": "10:00"}, {"end": "12:00"}):
            res = self.client.get(url, {**base, **extra}).json()
            self.assertFalse(res["ok"])
            self.assertIn("обидва поля", res["message"])
        with mock.patch.object(weather, "_get_json", return_value=forecast_payload(TODAY)), \
                mock.patch("django.utils.timezone.localdate", return_value=TODAY):
            res = self.client.get(url, {**base, "start": "10:00", "end": "12:00"}).json()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["interval"], "09:00–13:00")
        self.assertTrue(res["with_margin"])

    def test_response_with_missing_values_is_not_cached_and_never_fills(self):
        gap = forecast_payload(TODAY)
        gap["hourly"]["temperature_2m"][14] = None                        # пропуск у даних сервісу
        with mock.patch.object(weather, "_get_json", side_effect=[gap, forecast_payload(TODAY)]) as get:
            with self.assertRaisesRegex(WeatherError, "не покриває"):
                weather.forecast(50.1, 30.6, TODAY, today=TODAY)
            fc = weather.forecast(50.1, 30.6, TODAY, today=TODAY)       # кеш не містить неповної відповіді
            self.assertEqual(get.call_count, 2)
        self.assertEqual((fc.t_min, fc.t_max), (8, 20))


class ProfileCoordinatesFormatTests(TestCase):
    """Координати міста в розмітці профілю записуються з крапкою незалежно від української локалі."""

    def test_profile_coordinates_rendered_with_dot_under_ukrainian_locale(self):
        call_command("load_reference_data", stdout=io.StringIO())
        user = User.objects.create_user(email="c@example.com", password="S3cure-pass-123")
        profile = user.profile
        profile.base_location_name, profile.base_lat, profile.base_lon = "Черкаси, Черкаська область, Україна", 49.44, 32.06
        profile.save()
        self.client.force_login(user)
        page = self.client.get(reverse("outfits:recommendations")).content.decode()
        self.assertIn('data-home-lat="49.44000"', page)
        self.assertIn('data-home-lon="32.06000"', page)
        self.assertNotIn('data-home-lat="49,44', page)
