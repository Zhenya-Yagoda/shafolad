"""Тестування підтвердження, заміни, скасування та перевірки актуальності образів календаря.

run_group підмінено генератором з однаковими оцінками та чинними правилами multi_context.combine.
Модель C не запускається, використовуються підмінені дані прогнозу погоди.

Перевіряються:
- незалежність основного й окремих образів, збереження складу та параметрів рекомендації;
- валідність токенів, належність і доступність речей, актуальність подій;
- умови підтвердження та заміни планів, незалежність від повторного підбору;
- незалежність підтвердження й скасування від записів використання одягу;
- актуальність планів за змін подій, речей і погоди, пріоритет станів перевірки;
- запит погоди для перевірки актуальності лише за явною дією користувача;
- пропуск підтверджених слотів під час підбору на кілька днів;
- обмеження доступу за власником та використання методу POST для зміни планів.
"""
import io
import shutil
import tempfile
from datetime import date, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from outfits.services.day_outfits import GroupResult
from outfits.tests import make_export

from .models import PlannedOutfit, PlannedOutfitEvent, PlannedOutfitItem, PlannerEvent
from .services import plans as plan_service

User = get_user_model()
TODAY = date(2026, 11, 20)
DAY = date(2026, 11, 24)
TMP_MEDIA = tempfile.mkdtemp(prefix="planner-plans-test-media-")
RUNS = []


def timezone_aware(dt):
    from django.utils import timezone as tz
    return tz.make_aware(dt)


def engine_run_group(profile, group_events, preference=None):
    """Замість run_group: ті самі правила й генератор, однакові оцінки (без моделі C)."""
    from wardrobe.digitization import config as digit_config
    from outfits.engine import context_rules as cr
    from outfits.engine import multi_context as mc
    from outfits.engine import outfit_generator as og
    from outfits.services.engine import get_rules
    from outfits.services.items import build_wardrobe
    from outfits.services.recommendation import ROLE_LABELS, OutfitItem, OutfitView, context_for
    RUNS.append([g.label for g in group_events])
    rules = get_rules()
    cfg = rules.cfg
    w = build_wardrobe(profile, digit_config.fashionclip_revision())
    parts = []
    for ge in group_events:
        ctx = context_for(ge.request, rules)
        parts.append(mc.Part(ctx, cr.build_constraints(w.items, ctx, rules.reference, cfg, w.confirmed_warmth,
                                                       w.overrides), ge.label))
    combined = mc.combine(parts, cfg)
    r = og.generate(w.items, rules.structure, lambda cs: [0.0] * len(cs), top_n=None, max_candidates=3000, seed=42,
                    **combined.generator_kwargs())
    outs = []
    ordered = sorted(r.outfits, key=lambda o: (len(o.candidate.items), [i.id for i in o.candidate.items]))
    for n, o in enumerate(ordered[:6], start=1):
        c = o.candidate
        _, removable = cr.split_outfit(c, cfg)
        rem = {i.id for i, _ in removable}
        items = [OutfitItem(w.by_id[i.id], role, ROLE_LABELS.get(role, role), i.id in rem)
                 for i, role in zip(c.items, c.roles)]
        outs.append(OutfitView(n, 0.0, items, [], {"stream": "C" if n % 2 else "P"}, 0.0))
    return GroupResult(outfits=outs)


def forecast_of(t=(20.0, 24.0), error=None, calls=None):
    def forecast(lat, lon, day, start=None, end=None):
        if calls is not None:
            calls.append(day)
        if error:
            from outfits.weather import WeatherError
            raise WeatherError(error)
        from datetime import datetime
        return SimpleNamespace(t_min=t[0], t_max=t[1], interval_start=datetime.combine(day, start or time(8)),
                               interval_end=datetime.combine(day, end or time(20)), rain_mm=0.0, snowfall_cm=0.0,
                               precipitation_probability_max=10)
    return forecast


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class PlanTests(TestCase):
    """Підтверджені образи на тестовому гардеробі без моделі C (run_group і прогноз підмінено)."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        from pathlib import Path
        make_export(Path(tmp) / "export")
        self.user = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(Path(tmp) / "export"), stdout=io.StringIO())
        self.profile = self.user.profile
        self.profile.base_lat, self.profile.base_lon = Decimal("50.45"), Decimal("30.52")
        self.profile.base_location_name = "Київ"
        self.profile.save()
        self.other = User.objects.create_user(email="other@example.net", password="S3cure-pass-123")
        self.client.force_login(self.user)
        self.weather = forecast_of()
        for target, value in (("django.utils.timezone.localdate", lambda *a, **k: TODAY),
                              ("outfits.services.day_outfits.run_group", engine_run_group),
                              ("outfits.weather.forecast", lambda *a, **k: self.weather(*a, **k))):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        RUNS.clear()

    # ---------------------------------------------------------------- допоміжне
    def event(self, **kw):
        data = dict(title="Робота", day=DAY, event_type="work", start_time=time(9), end_time=time(18))
        data.update(kw)
        return PlannerEvent.objects.create(profile=self.profile, **data)

    def day_page(self, day=DAY, run=True):
        url = reverse("planner:calendar_day", args=[day.isoformat()]) + ("?run=1" if run else "")
        return self.client.get(url)

    def groups(self, day=DAY):
        r = self.day_page(day)
        self.assertEqual(r.status_code, 200)
        return r.context["plan"].groups

    def confirm(self, token, replace=None, consent=True):
        data = {"token": token}
        if replace is not None:
            data["replace"] = str(replace)
            if consent:
                data["replace_ok"] = "1"
        return self.client.post(reverse("planner:calendar_plan_confirm"), data)

    def wear_counts(self):
        from outfits.models import WearRecord, WearRecordItem
        return WearRecord.objects.count(), WearRecordItem.objects.count()

    @staticmethod
    def pick(outfits, without_outer=False):
        for o in outfits:
            if not without_outer or all(p.role != "outer" for p in o.items):
                return o
        raise AssertionError("немає потрібного образу: " + repr([[(p.item.subcategory.name, p.role) for p in o.items]
                                                                  for o in outfits]))

    # ---------------------------------------------------------------- підтвердження
    def test_confirm_recommended_and_alternative_independent_slots(self):
        self.event(title="Робота", t_min=1, t_max=5)
        self.event(title="Вечірка", event_type="party", t_min=0, t_max=3, separate_outfit=True,
                   start_time=time(19), end_time=time(22))
        before = self.wear_counts()
        main, sep = self.groups()
        self.assertEqual((main.slot, sep.slot[:6]), ("main", "event-"))
        rec = main.result.outfits[0]
        alt = sep.result.outfits[1]
        self.assertEqual(self.confirm(rec.confirm_token).status_code, 302)
        self.assertEqual(self.confirm(alt.confirm_token).status_code, 302)
        plans = {p.slot: p for p in PlannedOutfit.objects.filter(profile=self.profile)}
        self.assertEqual(set(plans), {"main", sep.slot})
        m, s = plans["main"], plans[sep.slot]
        self.assertEqual((m.source, m.shown_position, m.stream), ("recommended", 1, "C"))
        self.assertEqual((s.source, s.shown_position, s.stream, s.rank), ("alternative", 2, "P", alt.rank))
        self.assertTrue(s.separate)
        for plan, outfit in ((m, rec), (s, alt)):
            self.assertEqual([(ln.item_id, ln.role, ln.removable) for ln in plan.lines.all()],
                             [(p.item.pk, p.role, bool(p.removable)) for p in outfit.items])
            self.assertEqual(plan.review_state, "ok")
        self.assertEqual(PlannedOutfitEvent.objects.filter(plan=m).count(), 1)
        self.assertEqual(self.wear_counts(), before)                       # підтвердження - не запис використання
        page = self.day_page(run=False)
        self.assertContains(page, "Підтверджені образи")
        self.assertContains(page, "альтернатива 1")

    def test_new_run_does_not_change_plan_and_marks_same(self):
        self.event(t_min=1, t_max=5)
        g = self.groups()[0]
        self.confirm(g.result.outfits[1].confirm_token)
        plan = PlannedOutfit.objects.get()
        stamp, lines = plan.updated_at, list(plan.lines.values_list("item_id", "role"))
        self.weather = forecast_of(t=(2.0, 5.0))
        r = self.day_page()
        plan.refresh_from_db()
        self.assertEqual((plan.updated_at, list(plan.lines.values_list("item_id", "role"))), (stamp, lines))
        g = r.context["plan"].groups[0]
        self.assertTrue(g.result.outfits[1].same_as_confirmed)
        self.assertFalse(g.result.outfits[0].same_as_confirmed)
        self.assertContains(r, "Поточна рекомендація")
        self.assertContains(r, "збігається з підтвердженим")

    def test_replace_only_with_explicit_consent(self):
        self.event(t_min=1, t_max=5)
        outs = self.groups()[0].result.outfits
        self.confirm(outs[0].confirm_token)
        first = PlannedOutfit.objects.get()
        r = self.client.post(reverse("planner:calendar_plan_confirm"), {"token": outs[1].confirm_token}, follow=True)
        self.assertContains(r, "вже підтверджено інший образ")          # звичайне підтвердження не замінює
        self.assertEqual(PlannedOutfit.objects.get().pk, first.pk)
        self.confirm(outs[1].confirm_token, replace=first.pk, consent=False)   # без явної згоди
        self.assertEqual(PlannedOutfit.objects.get().pk, first.pk)
        self.confirm(outs[1].confirm_token, replace=first.pk + 999)      # не той план
        self.assertEqual(PlannedOutfit.objects.get().pk, first.pk)
        self.confirm(outs[1].confirm_token, replace=first.pk)
        plan = PlannedOutfit.objects.get()
        self.assertNotEqual(plan.pk, first.pk)
        self.assertEqual(plan.shown_position, 2)
        self.assertEqual(PlannedOutfitItem.objects.filter(plan_id=first.pk).count(), 0)

    def test_same_outfit_on_several_days_allowed(self):
        day2 = DAY + timedelta(days=1)
        self.event(t_min=1, t_max=5)
        self.event(day=day2, t_min=1, t_max=5)
        a = self.groups(DAY)[0].result.outfits[0]
        b = self.groups(day2)[0].result.outfits[0]
        self.assertEqual(plan_service.outfit_signature(a), plan_service.outfit_signature(b))
        self.confirm(a.confirm_token)
        self.confirm(b.confirm_token)
        sigs = [frozenset(p.lines.values_list("item_id", "role")) for p in PlannedOutfit.objects.order_by("day")]
        self.assertEqual(len(sigs), 2)
        self.assertEqual(sigs[0], sigs[1])

    def test_token_rejections(self):
        self.event(t_min=1, t_max=5)
        o = self.groups()[0].result.outfits[0]
        payload = signing.loads(o.confirm_token, salt=plan_service.TOKEN_SALT)
        cases = [
            o.confirm_token[:-3] + "abc",                                                    # підроблений
            signing.dumps({**payload, "items": payload["items"][:-1]}, salt="other"),         # інша сіль
            signing.dumps({**payload, "p": self.other.profile.pk}, salt=plan_service.TOKEN_SALT, compress=True),
            signing.dumps({**payload, "d": "2026-11-19"}, salt=plan_service.TOKEN_SALT, compress=True),  # минулий день
        ]
        for token in cases:
            self.confirm(token)
            self.assertEqual(PlannedOutfit.objects.count(), 0)
        with mock.patch("django.core.signing.time.time", return_value=__import__("time").time() + 7 * 3600):
            r = self.client.post(reverse("planner:calendar_plan_confirm"), {"token": o.confirm_token}, follow=True)
        self.assertContains(r, "надто давно")                                                # прострочений
        self.assertEqual(PlannedOutfit.objects.count(), 0)
        self.assertEqual(self.client.get(reverse("planner:calendar_plan_confirm")).status_code, 405)
        self.client.force_login(self.other)
        r = self.confirm(o.confirm_token)                                                    # чужий
        self.assertEqual(PlannedOutfit.objects.count(), 0)
        self.assertEqual(r.status_code, 302)

    def test_stale_recommendation_rejected(self):
        e = self.event(t_min=1, t_max=5)
        o = self.groups()[0].result.outfits[0]
        added = self.event(title="Дзвінок", event_type="meeting", venue="indoor", start_time=time(19), end_time=time(20))
        r = self.client.post(reverse("planner:calendar_plan_confirm"), {"token": o.confirm_token}, follow=True)
        self.assertContains(r, "Події дня змінилися після підбору")
        self.assertEqual(PlannedOutfit.objects.count(), 0)                # група змінилася
        added.delete()
        e.venue = "outdoor"
        e.save()
        self.confirm(o.confirm_token)
        self.assertEqual(PlannedOutfit.objects.count(), 0)                # змінено місце
        e.venue = ""
        e.save()
        item = o.items[0].item
        item.status = "temporarily_unavailable"
        item.save()
        r = self.client.post(reverse("planner:calendar_plan_confirm"), {"token": o.confirm_token}, follow=True)
        self.assertContains(r, "не можна підтвердити")
        self.assertEqual(PlannedOutfit.objects.count(), 0)                # річ недоступна
        item.status = "available"
        item.save()
        self.confirm(o.confirm_token)
        self.assertEqual(PlannedOutfit.objects.count(), 1)

    def test_past_day_view_only(self):
        past = TODAY - timedelta(days=1)
        self.event(day=past, t_min=1, t_max=5)
        g = self.groups(past)[0]
        self.assertTrue(all(o.confirm_token == "" for o in g.result.outfits))
        self.assertNotContains(self.day_page(past), "Підтвердити цей образ")

    # ---------------------------------------------------------------- скасування й доступ
    def test_cancel_and_access(self):
        self.event(t_min=1, t_max=5)
        self.confirm(self.groups()[0].result.outfits[0].confirm_token)
        plan = PlannedOutfit.objects.get()
        before = self.wear_counts()
        url = reverse("planner:calendar_plan_cancel", args=[plan.pk])
        self.assertContains(self.client.get(url), "Скасувати підтвердження образу?")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(self.client.post(reverse("planner:calendar_plan_check", args=[DAY.isoformat()])).status_code,
                         302)
        self.assertFalse(self.client.get(reverse("planner:calendar_day", args=[DAY.isoformat()])).context["plan_views"])
        self.client.force_login(self.user)
        self.client.post(url)
        self.assertEqual(PlannedOutfit.objects.count(), 0)
        self.assertEqual(PlannerEvent.objects.count(), 1)
        self.assertEqual(self.wear_counts(), before)

    # ---------------------------------------------------------------- актуальність
    def confirmed(self, **event_kw):
        e = self.event(**event_kw)
        o = self.groups()[0].result.outfits[0]
        self.confirm(o.confirm_token)
        return e, PlannedOutfit.objects.get(slot="main")

    def state(self, deep=True):
        plan = PlannedOutfit.objects.get(slot="main")
        events = list(PlannerEvent.objects.filter(profile=self.profile))
        res = plan_service.check(plan, events, deep=deep, forecast=self.weather)
        return res.state, res

    def test_event_changes_mark_review(self):
        e, _ = self.confirmed(t_min=1, t_max=5)
        self.assertEqual(self.state()[0], "ok")
        extra = self.event(title="Дзвінок", event_type="meeting", venue="indoor", start_time=time(19), end_time=time(20))
        state, res = self.state(deep=False)
        self.assertEqual(state, "review")
        self.assertIn("До групи додано подію «Дзвінок».", res.reasons)
        extra.separate_outfit = True                     # нова окрема група - свій слот, основний план знову без змін
        extra.save()
        self.assertEqual(self.state()[0], "ok")
        sep = [g for g in self.groups() if g.separate][0]
        self.confirm(sep.result.outfits[0].confirm_token)
        self.assertEqual(PlannedOutfit.objects.count(), 2)
        e.formality = 2
        e.save()
        state, res = self.state(deep=False)
        self.assertEqual(state, "review")
        self.assertTrue(any("формальність" in r for r in res.reasons))
        e.formality = None
        e.separate_outfit = True                          # перегрупування: основний план лишається з попередженням
        e.save()
        state, res = self.state(deep=False)
        self.assertIn("Подію «Робота» позначено як окремий образ.", res.reasons)
        self.assertEqual(PlannedOutfit.objects.count(), 2)
        e.separate_outfit = False
        e.day = DAY + timedelta(days=2)
        e.save()
        self.assertTrue(any("перенесено" in r for r in self.state(deep=False)[1].reasons))
        e.delete()
        state, res = self.state(deep=False)
        self.assertIn("Подію «Робота» видалено.", res.reasons)
        plan = PlannedOutfit.objects.get(slot="main")
        self.assertEqual(plan.lines.count(), len(plan.lines.all()))
        self.assertIsNone(plan.event_links.get().event_id)
        self.assertEqual(plan.event_links.get().snapshot["title"], "Робота")

    def test_item_changes_mark_review_and_deletion_keeps_snapshot(self):
        from wardrobe.models import PREF_EXCLUDED, ProfileSubcategory
        _, plan = self.confirmed(t_min=1, t_max=5)
        line = plan.lines.first()
        item = line.item
        item.status = "retired"
        item.save()
        self.assertEqual(self.state(deep=False)[0], "review")
        item.status = "available"
        item.save()
        ProfileSubcategory.objects.create(profile=self.profile, subcategory=item.subcategory, preference=PREF_EXCLUDED)
        self.assertTrue(any("виключено" in r for r in self.state(deep=False)[1].reasons))
        ProfileSubcategory.objects.all().delete()
        label = line.label
        item.delete()                                      # річ не захищена планом
        line.refresh_from_db()
        self.assertIsNone(line.item_id)
        state, res = self.state()
        self.assertEqual(state, "review")
        self.assertIn(f"Річ «{label}» видалено з гардероба.", res.reasons)
        page = self.day_page(run=False)
        self.assertContains(page, "річ видалено з гардероба")
        self.assertNotContains(page, reverse("outfits:wear_create"))         # майбутній день і неповний склад

    def test_weather_change_rules_and_info(self):
        self.weather = forecast_of(t=(20.0, 24.0))
        self.confirmed(title="Прогулянка", event_type="walk", venue="outdoor", start_time=time(10), end_time=time(12))
        plan = PlannedOutfit.objects.get()
        self.assertTrue(plan.lines.filter(role="outer").exists())
        self.weather = forecast_of(t=(19.0, 23.0))                    # змінився, але правила виконуються
        state, res = self.state()
        self.assertEqual(state, "ok")
        self.assertTrue(any("змінилася" in i for i in res.info))
        self.weather = forecast_of(t=(33.0, 37.0))                    # спека: куртка й светр більше не допустимі
        state, res = self.state()
        self.assertEqual(state, "review")
        self.assertTrue(res.rule_reasons)
        self.weather = forecast_of(error="Сервіс погоди недоступний.")
        state, res = self.state()
        self.assertEqual(state, "unchecked")
        plan_service.save_check(PlannedOutfit.objects.get(), res)
        ev = PlannerEvent.objects.get()
        ev.start_time = time(11)                                        # відома причина важливіша за «не перевірено»
        ev.save()
        state, res = self.state()
        self.assertEqual(state, "review")
        quick = plan_service.check(PlannedOutfit.objects.get(), [ev], deep=False)
        self.assertEqual(plan_service.effective(PlannedOutfit.objects.get(), quick).state, "review")

    def test_effective_state_without_weather(self):
        self.confirmed(title="Прогулянка", event_type="walk", venue="outdoor", start_time=time(10), end_time=time(12))
        plan = PlannedOutfit.objects.get()
        self.weather = forecast_of(error="Сервіс погоди недоступний.")
        plan_service.save_check(plan, self.state()[1])
        plan.refresh_from_db()
        res = plan_service.effective(plan, plan_service.check(plan, list(PlannerEvent.objects.all()), deep=False))
        self.assertEqual(res.state, "unchecked")

    # ---------------------------------------------------------------- сторінки
    def test_period_page_no_weather_requests(self):
        self.confirmed(title="Прогулянка", event_type="walk", venue="outdoor", start_time=time(10), end_time=time(12))
        calls = []
        self.weather = forecast_of(calls=calls)
        r = self.client.get(reverse("planner:calendar_period") + f"?start={DAY.isoformat()}")
        self.assertEqual(calls, [])
        self.assertContains(r, "підтверджено")
        PlannerEvent.objects.update(start_time=time(11))
        r = self.client.get(reverse("planner:calendar_period") + f"?start={DAY.isoformat()}")
        self.assertContains(r, "потребує перевірки")
        self.assertEqual(calls, [])

    def test_overview_skips_confirmed_slots_only(self):
        self.event(t_min=1, t_max=5)
        sep_event = self.event(title="Вечірка", event_type="party", t_min=0, t_max=3, separate_outfit=True,
                               start_time=time(19), end_time=time(22))
        main = self.groups()[0]
        self.confirm(main.result.outfits[0].confirm_token)
        RUNS.clear()
        r = self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?run=1")
        self.assertEqual(len(RUNS), 1)                                   # лише окремий (непідтверджений) образ
        self.assertIn("Вечірка", RUNS[0][0])
        groups = r.context["plan"].groups
        self.assertTrue(groups[0].skipped_confirmed)
        self.assertIsNone(groups[0].result)
        self.assertContains(r, "Підтверджено й збережено")
        self.assertEqual(PlannedOutfit.objects.count(), 1)
        sep = [g for g in self.groups() if g.separate][0]
        self.confirm(sep.result.outfits[0].confirm_token)
        RUNS.clear()
        self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?run=1")
        self.assertEqual(RUNS, [])
        self.assertEqual(PlannedOutfit.objects.filter(slot=f"event-{sep_event.pk}").count(), 1)

    def test_weather_checked_only_by_button(self):
        self.weather = forecast_of(t=(20.0, 24.0))
        self.confirmed(title="Прогулянка", event_type="walk", venue="outdoor", start_time=time(10), end_time=time(12))
        plan = PlannedOutfit.objects.get()
        self.assertIsNone(plan.checked_at)                                  # після підтвердження погоду не перевіряли
        lines = list(plan.lines.values_list("item_id", "role", "removable"))
        calls = []
        self.weather = forecast_of(t=(33.0, 37.0), calls=calls)          # спека: план уже не відповідає правилам
        later = __import__("datetime").datetime.now() + timedelta(hours=3)
        with mock.patch("django.utils.timezone.now", return_value=timezone_aware(later)):
            page = self.day_page(run=False)
        self.assertEqual(calls, [])                                          # відкриття сторінки - без прогнозу
        self.assertEqual(page.context["plan_views"][0].state, "ok")
        self.assertContains(page, "погоду після підтвердження не перевіряли")
        self.client.get(reverse("planner:calendar_period") + f"?start={DAY.isoformat()}")
        self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]))
        self.assertEqual(calls, [])
        r = self.client.post(reverse("planner:calendar_plan_check", args=[DAY.isoformat()]), follow=True)
        self.assertEqual(len(calls), 1)                                      # лише кнопка
        self.assertContains(r, "Склад образів не змінено")
        plan.refresh_from_db()
        self.assertEqual(plan.review_state, "review")
        self.assertIsNotNone(plan.checked_at)
        self.assertEqual(list(plan.lines.values_list("item_id", "role", "removable")), lines)
        page = self.day_page(run=False)                                      # збережений результат перевірки
        self.assertEqual(page.context["plan_views"][0].state, "review")
        self.assertContains(page, "потребує перевірки")
        self.assertEqual(len(calls), 1)
        self.assertEqual(PlannedOutfit.objects.count(), 1)

    def test_check_button_on_past_day_does_nothing(self):
        e, plan = self.confirmed(t_min=1, t_max=5)
        PlannedOutfit.objects.filter(pk=plan.pk).update(day=TODAY - timedelta(days=1))
        e.day = TODAY - timedelta(days=1)
        e.save()
        calls = []
        self.weather = forecast_of(calls=calls)
        r = self.client.post(reverse("planner:calendar_plan_check", args=[e.day.isoformat()]), follow=True)
        self.assertContains(r, "Минулий день")
        self.assertEqual(calls, [])
        self.assertIsNone(PlannedOutfit.objects.get().checked_at)

    def test_event_delete_page_warns(self):
        e, _ = self.confirmed(t_min=1, t_max=5)
        r = self.client.get(reverse("planner:calendar_event_delete", args=[e.pk]))
        self.assertContains(r, "входить до підтвердженого образу")
