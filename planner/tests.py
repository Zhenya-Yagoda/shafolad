"""Календарне планування: ручні події, перегляд періоду, денний план через run_group.

Перевіряється: перевірка форми, доступ лише власника, умови події (погода, опади, місто), групи дня, виклики
run_group (з підміною), відсутність записів у БД під час підбору, сторінки й екранування, інтеграція з моделлю C."""
import io
import shutil
import tempfile
import unittest
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from outfits.services.day_outfits import BASE_DRESS, GroupResult, Preference
from outfits.services.precipitation import PrecipitationInfo
from outfits.weather import WeatherError

from .forms import MAX_EVENTS_PER_DAY, PlannerEventForm
from .models import PlannerEvent
from .services import context as ctx_service
from .services import planning

User = get_user_model()
DAY = date(2026, 11, 24)


def make_event(profile, **kw):
    data = dict(title="Подія", day=DAY, event_type="work", start_time=time(9), end_time=time(18))
    data.update(kw)
    return PlannerEvent.objects.create(profile=profile, **data)


def fake_forecast(calls=None, t=(2.0, 6.0), rain=0.0, snow=0.0, error=None):
    def forecast(lat, lon, day, start=None, end=None):
        if calls is not None:
            calls.append((lat, lon, day, start, end))
        if error:
            raise WeatherError(error)
        from datetime import datetime
        s = datetime.combine(day, start or time(8))
        e = datetime.combine(day, end or time(20))
        return SimpleNamespace(t_min=t[0], t_max=t[1], interval_start=s, interval_end=e, rain_mm=rain,
                               snowfall_cm=snow, precipitation_probability_max=40)
    return forecast


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="plan@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="plan-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        self.client.force_login(self.user)


class FormTests(Base):
    """Перевірка форми події, обмеження кількості подій на день і обмеження БД."""

    def form(self, **kw):
        data = {"title": "Робота", "day": "2026-11-24", "event_type": "work", "start_time": "09:00",
                "end_time": "18:00", "included": "on"}
        data.update(kw)
        return PlannerEventForm(data, profile=self.profile)

    def test_valid_and_all_day(self):
        f = self.form()
        self.assertTrue(f.is_valid(), f.errors)
        f = self.form(all_day="on", start_time="", end_time="")
        self.assertTrue(f.is_valid(), f.errors)
        self.assertIsNone(f.cleaned_data["start_time"])

    def test_rejections(self):
        cases = [({"event_type": "rocket"}, "event_type"), ({"event_type": "walk", "formality": "3"}, "formality"),
                 ({"end_time": "08:00"}, "end_time"), ({"start_time": "22:00", "end_time": "01:00"}, "end_time"),
                 ({"end_time": ""}, "end_time"), ({"t_min": "5"}, "t_max"), ({"t_min": "8", "t_max": "2"}, "t_max"),
                 ({"place_name": "Київ"}, "place_name"), ({"title": "x" * 121}, "title"),
                 ({"place_name": "Київ", "place_lat": "95", "place_lon": "30"}, "place_lat")]
        for data, field in cases:
            f = self.form(**data)
            self.assertFalse(f.is_valid(), data)
            self.assertIn(field, f.errors, (data, f.errors))
        self.assertIn("через північ", str(self.form(start_time="22:00", end_time="01:00").errors))

    def test_place_and_max_events(self):
        f = self.form(place_name="Черкаси, Україна", place_lat="49.44", place_lon="32.06")
        self.assertTrue(f.is_valid(), f.errors)
        f = self.form(place_name="", place_lat="49.44", place_lon="32.06")
        self.assertTrue(f.is_valid())
        self.assertIsNone(f.cleaned_data["place_lat"])
        for _ in range(MAX_EVENTS_PER_DAY):
            make_event(self.profile)
        self.assertIn("day", self.form().errors)
        make_event(self.other.profile)
        self.assertEqual(PlannerEvent.objects.filter(profile=self.other.profile).count(), 1)

    def test_db_constraints(self):
        from django.db import IntegrityError, transaction
        for bad in ({"start_time": time(10), "end_time": time(9)}, {"start_time": time(10), "end_time": None},
                    {"t_min": Decimal("5"), "t_max": Decimal("1")}, {"formality": 4},
                    {"place_lat": Decimal("49.4"), "place_lon": None}, {"place_lat": Decimal("95"), "place_lon": Decimal("30")},
                    {"place_lat": Decimal("49.4"), "place_lon": Decimal("181")}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                make_event(self.profile, **bad)


class VenueRequiredTests(Base):
    """Ситуації без типового місця («Зустріч, побачення», «Інша подія»): місце обов'язкове."""

    def by_code(self):
        from outfits.services.recommendation import event_options
        return {e["code"]: e for e in event_options()}

    def test_form_requires_venue_only_without_default(self):
        base = {"title": "Побачення", "day": "2026-11-24", "all_day": "on", "included": "on"}
        for code in ("meeting", "other"):
            f = PlannerEventForm({**base, "event_type": code}, profile=self.profile)
            self.assertIn("venue", f.errors, code)
            f = PlannerEventForm({**base, "event_type": code, "venue": "indoor"}, profile=self.profile)
            self.assertTrue(f.is_valid(), f.errors)
        f = PlannerEventForm({**base, "event_type": "work"}, profile=self.profile)
        self.assertTrue(f.is_valid(), f.errors)

    def test_existing_event_without_venue_not_planned(self):
        calls = []
        e = make_event(self.profile, event_type="meeting", t_min=1, t_max=5)
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast(calls))
        self.assertIsNone(c.group_event)
        self.assertEqual(c.problem, ctx_service.VENUE_REQUIRED_MESSAGE)
        self.assertNotIn("без дороги", " ".join(c.weather_lines))
        self.assertEqual(calls, [])
        with mock.patch("outfits.services.day_outfits.run_group") as rg:
            r = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1")
        rg.assert_not_called()
        self.assertContains(r, "Місце події не вказано")
        page = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24")
        self.assertContains(page, "укажіть місце")


class SeparateOrderTests(Base):
    """Окремий образ: першим - варіант з іншою основою серед уже підібраних; решта порядку не змінюється."""

    @staticmethod
    def outfit(*parts):
        return SimpleNamespace(items=[SimpleNamespace(item=SimpleNamespace(pk=pk), role=role) for pk, role in parts])

    def plan(self, main_outfits, sep_outfits):
        make_event(self.profile, title="Робота", t_min=1, t_max=5, start_time=time(9), end_time=time(18))
        make_event(self.profile, title="Вечірка", event_type="party", t_min=1, t_max=4, separate_outfit=True,
                   start_time=time(19), end_time=time(22))
        results = iter([GroupResult(outfits=main_outfits), GroupResult(outfits=sep_outfits)])
        return planning.plan_day(self.profile, DAY, list(PlannerEvent.objects.filter(profile=self.profile)),
                                 run_group=lambda *a, **k: next(results), forecast=fake_forecast())

    def test_different_base_moved_first(self):
        main = self.outfit((1, "top"), (2, "bottom"), (9, "outer"), (8, "shoes"))
        same = self.outfit((1, "top"), (2, "bottom"), (9, "outer"), (7, "shoes"))     # та сама основа
        other = self.outfit((5, "full_body"), (9, "outer"), (8, "shoes"))              # куртка й взуття ті самі
        third = self.outfit((3, "top"), (2, "bottom"), (8, "shoes"))
        plan = self.plan([main], [same, other, third])
        sep = plan.groups[1]
        self.assertTrue(sep.separate)
        self.assertEqual(sep.result.outfits, [other, same, third])
        self.assertIn("іншою основою", sep.order_note)
        self.assertEqual(plan.groups[0].result.outfits, [main])                       # основний не змінено

    def test_already_different_or_none_available(self):
        main = self.outfit((1, "top"), (2, "bottom"))
        other = self.outfit((3, "top"), (2, "bottom"))
        plan = self.plan([main], [other, main])
        self.assertEqual(plan.groups[1].result.outfits, [other, main])
        self.assertEqual(plan.groups[1].order_note, "")
        PlannerEvent.objects.all().delete()
        same1, same2 = self.outfit((1, "top"), (2, "bottom"), (9, "outer")), self.outfit((1, "top"), (2, "bottom"))
        plan = self.plan([main], [same1, same2])
        self.assertEqual(plan.groups[1].result.outfits, [same1, same2])
        self.assertIn("Серед підібраних варіантів", plan.groups[1].order_note)


class AccessTests(Base):
    """Доступ лише власниці, безпечне повернення (next), перемикачі подій, екранування назв."""

    def test_owner_only(self):
        foreign = make_event(self.other.profile, title="Чужа")
        for name in ("planner:calendar_event_edit", "planner:calendar_event_delete"):
            self.assertEqual(self.client.get(reverse(name, args=[foreign.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("planner:calendar_event_toggle", args=[foreign.pk]),
                                          {"field": "included"}).status_code, 404)
        self.assertEqual(self.client.post(reverse("planner:calendar_event_delete", args=[foreign.pk])).status_code, 404)
        self.assertTrue(PlannerEvent.objects.filter(pk=foreign.pk, included=True).exists())
        page = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24")
        self.assertNotContains(page, "Чужа")
        with mock.patch("outfits.services.day_outfits.run_group") as rg:
            day = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1")
        self.assertNotContains(day, "Чужа")
        rg.assert_not_called()

    def test_login_required(self):
        self.client.logout()
        r = self.client.get(reverse("planner:calendar_period"))
        self.assertEqual(r.status_code, 302)

    def test_crud_and_toggle_with_safe_next(self):
        r = self.client.post(reverse("planner:calendar_event_new"),
                             {"title": "Пара", "day": "2026-11-24", "event_type": "study", "all_day": "on",
                              "included": "on", "next": "https://evil.example/x"})
        self.assertRedirects(r, reverse("planner:calendar_period") + "?start=2026-11-24")
        e = PlannerEvent.objects.get(profile=self.profile)
        self.assertEqual((e.source, e.type_source, e.external_id), ("manual", "user", ""))
        self.client.post(reverse("planner:calendar_event_toggle", args=[e.pk]), {"field": "separate_outfit"})
        e.refresh_from_db()
        self.assertTrue(e.separate_outfit)
        self.assertEqual(self.client.post(reverse("planner:calendar_event_toggle", args=[e.pk]),
                                          {"field": "title"}).status_code, 404)
        self.client.post(reverse("planner:calendar_event_delete", args=[e.pk]))
        self.assertFalse(PlannerEvent.objects.exists())

    def test_titles_escaped(self):
        make_event(self.profile, title="<script>alert(1)</script>", t_min=1, t_max=5)
        for url in (reverse("planner:calendar_period") + "?start=2026-11-24",
                    reverse("planner:calendar_day", args=["2026-11-24"])):
            html = self.client.get(url).content.decode()
            self.assertNotIn("<script>alert(1)</script>", html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)


class ContextTests(Base):
    """Умови події: ручна температура, прогноз для годин події й міста, невідомі опади, приміщення без дороги."""

    def by_code(self):
        from outfits.services.recommendation import event_options
        return {e["code"]: e for e in event_options()}

    def test_manual_temperature_has_priority_and_unknown_precipitation(self):
        calls = []
        e = make_event(self.profile, t_min=Decimal("1.5"), t_max=Decimal("5"), venue="outdoor")
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast(calls))
        self.assertEqual(c.weather, ctx_service.WEATHER_MANUAL)
        self.assertEqual(calls, [])
        req = c.group_event.request
        self.assertEqual((req.t_min, req.t_max, req.precipitation), (1.5, 5.0, None))
        self.assertIn("Опади не враховано", " ".join(c.weather_lines))

    def test_forecast_for_event_hours_and_place(self):
        calls = []
        self.profile.base_lat, self.profile.base_lon, self.profile.base_location_name = 50.45, 30.52, "Київ"
        self.profile.save()
        e = make_event(self.profile, venue="indoor_commute", start_time=time(9, 30), end_time=time(17))
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast(calls, rain=1.2))
        self.assertEqual(calls, [(50.45, 30.52, DAY, time(9, 30), time(17))])
        self.assertEqual(c.weather, ctx_service.WEATHER_OK)
        self.assertEqual(c.group_event.request.precipitation, PrecipitationInfo(1.2, 0.0, 40))
        self.assertEqual((c.group_event.request.t_min, c.group_event.request.venue), (2.0, "indoor_commute"))
        e2 = make_event(self.profile, place_name="Черкаси", place_lat=Decimal("49.44"), place_lon=Decimal("32.06"),
                        start_time=None, end_time=None, event_type="walk")
        calls.clear()
        ctx_service.build(e2, self.profile, self.by_code(), forecast=fake_forecast(calls))
        self.assertEqual(calls, [(49.44, 32.06, DAY, None, None)])

    def test_unknown_precipitation_from_forecast(self):
        self.profile.base_lat, self.profile.base_lon = 50.45, 30.52
        self.profile.save()
        e = make_event(self.profile, venue="outdoor")
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast(rain=None, snow=None))
        self.assertEqual(c.group_event.request.precipitation, PrecipitationInfo(None, None, 40))
        self.assertIn("Опади не враховано", " ".join(c.weather_lines))

    def test_indoor_without_commute_needs_no_weather(self):
        calls = []
        e = make_event(self.profile, event_type="meeting", venue="indoor")
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast(calls))
        self.assertEqual(c.weather, ctx_service.WEATHER_NOT_NEEDED)
        self.assertEqual(calls, [])
        r = c.group_event.request
        self.assertEqual((r.t_min, r.t_max, r.precipitation, r.venue), (None, None, None, "indoor"))
        # правила не використовують погоду для такої події
        from outfits.services.engine import get_rules
        from outfits.services.recommendation import context_for
        ctx = context_for(r, get_rules())
        self.assertFalse(ctx.weather_active or ctx.travel_active)

    def test_unavailable_without_city_or_forecast(self):
        e = make_event(self.profile, venue="outdoor")
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast())
        self.assertEqual(c.weather, ctx_service.WEATHER_UNAVAILABLE)
        self.assertIsNone(c.group_event)
        self.assertIn("Немає міста", c.problem)
        self.profile.base_lat, self.profile.base_lon = 50.45, 30.52
        self.profile.save()
        c = ctx_service.build(e, self.profile, self.by_code(), forecast=fake_forecast(error="Прогноз доступний лише до …"))
        self.assertIsNone(c.group_event)
        self.assertIn("Прогноз доступний лише", c.problem)


class PlanningTests(Base):
    """Групи дня, побажання для групи, неплановані групи й відсутність записів у БД під час підбору."""

    def run_plan(self, events, preferences=None):
        calls = []

        def run_group(profile, group_events, preference=None):
            calls.append(([g.label for g in group_events], preference))
            return GroupResult(outfits=[])
        plan = planning.plan_day(self.profile, DAY, events, preferences=preferences, run_group=run_group,
                                 forecast=fake_forecast())
        return plan, calls

    def test_groups_and_preferences(self):
        a = make_event(self.profile, title="Робота", t_min=1, t_max=5, start_time=time(9), end_time=time(18))
        b = make_event(self.profile, title="Дзвінок", event_type="meeting", venue="indoor", start_time=time(19),
                       end_time=time(20))
        c = make_event(self.profile, title="Вечеря", event_type="dining", t_min=2, t_max=4, separate_outfit=True,
                       start_time=time(20), end_time=time(22))
        d = make_event(self.profile, title="Не треба", included=False, t_min=1, t_max=2)
        events = list(PlannerEvent.objects.filter(profile=self.profile))
        key_main, key_sep = planning.group_key([a, b]), planning.group_key([c])
        plan, calls = self.run_plan(events, {key_sep: Preference(base=BASE_DRESS)})
        self.assertEqual([g.key for g in plan.groups], [key_main, key_sep])
        self.assertEqual(len(calls), 2)
        self.assertEqual([len(x[0]) for x in calls], [2, 1])
        self.assertIsNone(calls[0][1])
        self.assertEqual(calls[1][1], Preference(base=BASE_DRESS))
        self.assertEqual(plan.skipped, [d])

    def test_group_without_weather_not_planned(self):
        make_event(self.profile, title="Прогулянка", event_type="walk", venue="outdoor")       # немає міста
        make_event(self.profile, title="Дзвінок", event_type="meeting", venue="indoor")
        plan, calls = self.run_plan(list(PlannerEvent.objects.filter(profile=self.profile)))
        self.assertEqual(calls, [])
        self.assertTrue(plan.groups[0].blocked)
        self.assertIn("Прогулянка", plan.groups[0].blocked[0])

    def test_planning_writes_nothing(self):
        from outfits.models import OutfitRating, WearRecord
        make_event(self.profile, t_min=1, t_max=5)
        before = (PlannerEvent.objects.count(), WearRecord.objects.count(), OutfitRating.objects.count())
        stamp = PlannerEvent.objects.get().updated_at
        self.run_plan(list(PlannerEvent.objects.filter(profile=self.profile)))
        self.assertEqual((PlannerEvent.objects.count(), WearRecord.objects.count(), OutfitRating.objects.count()),
                         before)
        self.assertEqual(PlannerEvent.objects.get().updated_at, stamp)


class CardTests(Base):
    """Картка денного образу: місце для дошки образу й кнопка запису використання."""

    def outfit_result(self):
        from outfits.services.recommendation import OutfitView
        return GroupResult(outfits=[OutfitView(1, 0.5, [], ["пояснення"], {}, 0.0)])

    def test_board_venue(self):
        from .views import _board_venue
        group = lambda *keys: SimpleNamespace(events=[SimpleNamespace(venue_key=k) for k in keys])
        self.assertEqual(_board_venue(group("indoor_commute", "outdoor")), "outdoor")     # повний комплект
        self.assertEqual(_board_venue(group("indoor_commute", "indoor", "outdoor")), "outdoor")
        self.assertEqual(_board_venue(group("indoor_commute", "indoor")), "indoor_commute")
        self.assertEqual(_board_venue(group("indoor_commute")), "indoor_commute")
        self.assertEqual(_board_venue(group("outdoor")), "outdoor")
        self.assertEqual(_board_venue(group("indoor")), "indoor")

    @override_settings(OUTFIT_VISUALIZATION_ENABLED=True)
    def test_mixed_group_board_data_without_road_mode(self):
        import json
        import re
        make_event(self.profile, title="Робота", venue="indoor_commute", t_min=1, t_max=5)
        make_event(self.profile, title="Прогулянка", event_type="walk", venue="outdoor", t_min=0, t_max=3,
                   start_time=time(19), end_time=time(20))
        with mock.patch("outfits.services.day_outfits.run_group", return_value=self.outfit_result()):
            html = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1").content.decode()
        data = re.search(r'<script id="sl-board-data-[^"]+" type="application/json">(.*?)</script>', html).group(1)
        self.assertEqual(json.loads(data)["venue"], "outdoor")
        self.assertIn("data-board-open=", html)

    @override_settings(OUTFIT_VISUALIZATION_ENABLED=True)
    def test_board_caption_is_human_readable(self):
        import json
        import re
        from outfits.services.recommendation import OutfitView
        make_event(self.profile, title="Робота", t_min=1, t_max=5)
        make_event(self.profile, title="Вечірка", event_type="party", t_min=1, t_max=4, separate_outfit=True,
                   start_time=time(19), end_time=time(22))
        result = lambda: GroupResult(outfits=[OutfitView(1, 0.5, [], [], {}, 0.0), OutfitView(2, 0.5, [], [], {}, 0.0)])
        with mock.patch("outfits.services.day_outfits.run_group", side_effect=lambda *a, **k: result()):
            html = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1").content.decode()
        blocks = re.findall(r'<script id="(sl-board-data-[^"]+)" type="application/json">(.*?)</script>', html)
        captions = [json.loads(b)["rank"] for _, b in blocks]
        self.assertEqual(captions, ["на 24 листопада", "на 24 листопада, альтернатива 1",
                                    "на 24 листопада (окремий образ)", "на 24 листопада (окремий образ), альтернатива 1"])
        ids = [i for i, _ in blocks]
        self.assertEqual(len(ids), len(set(ids)))                                   # ідентифікатори унікальні
        for _, b in blocks:
            self.assertNotRegex(json.loads(b)["rank"], r"\d{8}g\d")

    def test_wear_button_only_for_today_and_past(self):
        today = timezone.localdate()
        for day, shown in ((today - timedelta(days=1), True), (today, True), (today + timedelta(days=1), False)):
            make_event(self.profile, day=day, t_min=1, t_max=5)
            with mock.patch("outfits.services.day_outfits.run_group", return_value=self.outfit_result()):
                r = self.client.get(reverse("planner:calendar_day", args=[day.isoformat()]) + "?run=1")
            self.assertEqual("data-planner-wear" in r.content.decode(), shown, day)
            self.assertContains(r, "Рекомендований образ")


class PageTests(Base):
    """Сторінки дня, плану, періоду й фрагмент дня: підбір лише на запит, побажання, межі періоду."""

    def test_day_runs_only_on_request_and_passes_preferences(self):
        e = make_event(self.profile, t_min=1, t_max=5)
        key = planning.group_key([e])
        with mock.patch("outfits.services.day_outfits.run_group", return_value=GroupResult(outfits=[])) as rg:
            r = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]))
            self.assertContains(r, "Підібрати образи")
            rg.assert_not_called()
            self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + f"?run=1&pref_base_{key}=dress")
            self.assertEqual(rg.call_args.kwargs["preference"], Preference(base=BASE_DRESS))
            self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) +
                            f"?run=1&pref_item_{key}=abc&pref_base_{key}=evil")
            self.assertIsNone(rg.call_args.kwargs["preference"])
        self.assertEqual(self.client.get(reverse("planner:calendar_day", args=["24-11-2026"])).status_code, 404)

    def test_plan_page_lists_selected_days_without_running(self):
        make_event(self.profile, t_min=1, t_max=5)
        with mock.patch("outfits.services.day_outfits.run_group") as rg:
            r = self.client.get(reverse("planner:calendar_plan") + "?day=2026-11-25&day=2026-11-24&day=bad&day=2026-11-24")
            rg.assert_not_called()
        self.assertEqual([d["day"] for d in r.context["days"]], [date(2026, 11, 24), date(2026, 11, 25)])
        self.assertContains(r, reverse("planner:calendar_day_fragment", args=["2026-11-24"]))
        many = "&".join(f"day={(DAY + timedelta(days=k)).isoformat()}" for k in range(15))
        self.assertRedirects(self.client.get(reverse("planner:calendar_plan") + "?" + many),
                             reverse("planner:calendar_period"))
        self.assertRedirects(self.client.get(reverse("planner:calendar_plan")), reverse("planner:calendar_period"))

    def test_add_more_keeps_day(self):
        r = self.client.post(reverse("planner:calendar_event_new"),
                             {"title": "Пара", "day": "2026-11-24", "event_type": "study", "all_day": "on",
                              "included": "on", "add_more": "1", "next": "/planner/?start=2026-11-24"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith(reverse("planner:calendar_event_new") + "?day=2026-11-24"))
        self.assertIn("next=", r["Location"])
        form = self.client.get(r["Location"])
        self.assertEqual(str(form.context["form"].initial["day"]), "2026-11-24")
        self.assertContains(form, "Зберегти й додати ще")
        page = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24")
        self.assertContains(page, "Додати подію")

    def test_fragment_is_partial(self):
        make_event(self.profile, t_min=1, t_max=5)
        # «сьогодні» = день події: панель побажань показується лише для сьогоднішнього або майбутнього дня
        with mock.patch("django.utils.timezone.localdate", return_value=DAY), \
                mock.patch("outfits.services.day_outfits.run_group",
                           return_value=GroupResult(status="impossible", reasons=["Немає речей"])) as rg:
            r = self.client.get(reverse("planner:calendar_day_fragment", args=["2026-11-24"]))   # без run - без підбору
            rg.assert_not_called()
            self.assertContains(r, "Образ ще не підібрано")
            r = self.client.get(reverse("planner:calendar_day_fragment", args=["2026-11-24"]) + "?run=1")
        self.assertNotContains(r, "<html")
        self.assertContains(r, "Немає речей")
        self.assertContains(r, "data-pref-panel>")          # «Побажання до образу» - закрита панель
        self.assertNotContains(r, "<optgroup")              # перелік речей у фрагменті не повторюється

    def test_fragment_past_day_has_no_pref_panel(self):
        make_event(self.profile, t_min=1, t_max=5)
        # день події вже минув: підтвердження й побажання недоступні, причина відсутності образу лишається
        with mock.patch("django.utils.timezone.localdate", return_value=DAY + timedelta(days=1)), \
                mock.patch("outfits.services.day_outfits.run_group",
                           return_value=GroupResult(status="impossible", reasons=["Немає речей"])):
            r = self.client.get(reverse("planner:calendar_day_fragment", args=["2026-11-24"]) + "?run=1")
        self.assertNotContains(r, "<html")
        self.assertContains(r, "Немає речей")
        self.assertNotContains(r, "data-pref-panel")

    def test_period_navigation_and_limits(self):
        r = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24&days=14")
        self.assertEqual(len(r.context["rows"]), 14)
        r = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24&days=99")
        self.assertEqual(len(r.context["rows"]), 7)
        r = self.client.get(reverse("planner:calendar_period"))
        self.assertEqual(r.context["rows"][0]["day"], timezone.localdate())
        self.assertContains(r, "Календар")


try:
    from outfits.tests import MODEL_READY, make_export
except Exception:  # pragma: no cover
    MODEL_READY = False
TMP_MEDIA = tempfile.mkdtemp(prefix="planner-test-media-")


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class IntegrationTests(TestCase):
    """З моделлю C: одна група дня, а після позначки «окремий образ» - дві."""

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
        self.user = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.profile = self.user.profile
        self.client.force_login(self.user)

    def test_day_one_group_then_separate(self):
        make_event(self.profile, title="Робота", t_min=1, t_max=5, venue="indoor_commute")
        make_event(self.profile, title="Дзвінок", event_type="meeting", venue="indoor", start_time=time(19),
                   end_time=time(20))
        walk = make_event(self.profile, title="Прогулянка", event_type="walk", t_min=-1, t_max=3,
                          start_time=time(7), end_time=time(8))
        r = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1")
        plan = r.context["plan"]
        self.assertEqual(len(plan.groups), 1)
        self.assertEqual(plan.groups[0].result.status, "ok")
        self.assertTrue(plan.groups[0].result.outfits)
        self.assertContains(r, "Рекомендований образ")
        walk.separate_outfit = True
        walk.save()
        r = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1")
        self.assertEqual(len(r.context["plan"].groups), 2)
        self.assertTrue(all(g.result.status == "ok" for g in r.context["plan"].groups))
