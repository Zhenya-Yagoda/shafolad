"""Тестування серверної частини підтвердження образів, заміни, навігації та кешування.

Використовуються підмінений генератор із чинними правилами підбору (як у tests_plans)
та тестовий прогноз погоди.

Перевіряються одиночне й групове підтвердження (confirm_many), незалежність транзакцій,
захист від перезаписування планів і повторних виборів, умови заміни, відповіді JSON
та перенаправлення з одноразовим підсумком.

Також перевіряються режими завантаження фрагментів, отримання стану підтверджень
без запуску моделі C та запиту погоди, заголовки кешування й навігаційні посилання.
Виконання JavaScript у браузері ці тести не перевіряють.
"""
import json
from datetime import time, timedelta
from urllib.parse import urlencode

from django.urls import reverse

from .models import PlannedOutfit, PlannedOutfitItem, PlannerEvent
from .services import plans as plan_service
from . import tests_plans as base
from .tests_plans import DAY, RUNS, forecast_of

DAY2 = DAY + timedelta(days=1)
DAY3 = DAY + timedelta(days=2)
FETCH = {"HTTP_X_REQUESTED_WITH": "fetch"}


class BatchConfirmTests(base.PlanTests):
    """Групове й одиночне підтвердження, заміна, PRG, кешування, режими фрагмента й навігація."""

    # успадковує setUp і допоміжні методи; тести tests_plans тут не повторюються
    test_confirm_recommended_and_alternative_independent_slots = None
    test_new_run_does_not_change_plan_and_marks_same = None
    test_replace_only_with_explicit_consent = None
    test_same_outfit_on_several_days_allowed = None
    test_token_rejections = None
    test_stale_recommendation_rejected = None
    test_past_day_view_only = None
    test_cancel_and_access = None
    test_event_changes_mark_review = None
    test_item_changes_mark_review_and_deletion_keeps_snapshot = None
    test_weather_change_rules_and_info = None
    test_effective_state_without_weather = None
    test_period_page_no_weather_requests = None
    test_overview_skips_confirmed_slots_only = None
    test_weather_checked_only_by_button = None
    test_check_button_on_past_day_does_nothing = None
    test_event_delete_page_warns = None

    def fragment(self, day, **params):
        url = reverse("planner:calendar_day_fragment", args=[day.isoformat()])
        return self.client.get(url + ("?" + urlencode(params) if params else ""))

    def fragment_groups(self, day):
        r = self.fragment(day, run=1)
        self.assertEqual(r.status_code, 200)
        return r.context["plan"].groups

    def batch(self, choices, fetch=True, **extra):
        data = {"pick": [uid for uid, _ in choices]}
        for uid, token in choices:
            data[f"choice_{uid}"] = token
        data.update(extra)
        r = self.client.post(reverse("planner:calendar_plan_confirm"), data, **(FETCH if fetch else {}))
        return r.json() if fetch else r

    def three_days(self):
        for d in (DAY, DAY2, DAY3):
            self.event(day=d, t_min=1, t_max=5)
        self.event(title="Вечірка", event_type="party", t_min=0, t_max=3, separate_outfit=True,
                   start_time=time(19), end_time=time(22))
        return {d: self.fragment_groups(d) for d in (DAY, DAY2, DAY3)}

    # ---------------------------------------------------------------- групове збереження
    def test_batch_saves_only_picked_with_chosen_variant(self):
        groups = self.three_days()
        main1, sep1 = groups[DAY]
        main2 = groups[DAY2][0]
        alt = main2.result.outfits[1]
        before = self.wear_counts()
        res = self.batch([(main1.form_uid, main1.result.outfits[0].confirm_token),
                          (main2.form_uid, alt.confirm_token)])
        self.assertEqual([r["status"] for r in res["results"]], ["saved", "saved"])
        self.assertTrue(all(r["html"] and "Підтверджено й збережено" in r["html"] for r in res["results"]))
        self.assertIn("Збережено: 2", res["summary"])
        plans = {(p.day, p.slot): p for p in PlannedOutfit.objects.all()}
        self.assertEqual(set(plans), {(DAY, "main"), (DAY2, "main")})          # непозначені - не збережено
        p2 = plans[(DAY2, "main")]
        self.assertEqual((p2.source, p2.shown_position, p2.stream), ("alternative", 2, alt.keys["stream"]))
        self.assertEqual([(ln.item_id, ln.role) for ln in p2.lines.all()], [(x.item.pk, x.role) for x in alt.items])
        self.assertEqual(self.wear_counts(), before)

    def test_partial_success_reports_reasons_and_writes_nothing_for_failed(self):
        groups = self.three_days()
        g1, g2, g3 = groups[DAY][0], groups[DAY2][0], groups[DAY3][0]
        e2 = PlannerEvent.objects.get(day=DAY2)
        e2.venue = "outdoor"                                                     # подію змінено після підбору
        e2.save()
        ok1, item = next((o, x.item) for x in g3.result.outfits[0].items for o in g1.result.outfits
                         if x.item.pk not in {y.item.pk for y in o.items})
        item.status = "temporarily_unavailable"                                  # річ стала недоступною
        item.save()
        res = self.batch([(g1.form_uid, ok1.confirm_token),
                          (g2.form_uid, g2.result.outfits[0].confirm_token),
                          (g3.form_uid, g3.result.outfits[0].confirm_token)])
        status = {r["day"]: r for r in res["results"]}
        self.assertEqual(status[DAY.isoformat()]["status"], "saved")
        self.assertEqual(status[DAY2.isoformat()]["status"], "rejected")
        self.assertIn("Події дня змінилися", status[DAY2.isoformat()]["message"])
        self.assertEqual(status[DAY3.isoformat()]["status"], "rejected")
        self.assertIn("не можна підтвердити", status[DAY3.isoformat()]["message"])
        self.assertIn("Не збережено: 2", res["summary"])
        self.assertEqual(list(PlannedOutfit.objects.values_list("day", flat=True)), [DAY])
        self.assertEqual(PlannedOutfitItem.objects.exclude(plan__day=DAY).count(), 0)   # без часткових записів

    def test_existing_plans_not_overwritten_and_resubmit_is_safe(self):
        groups = self.three_days()
        g = groups[DAY][0]
        rec, alt = g.result.outfits[0], g.result.outfits[1]
        self.batch([(g.form_uid, rec.confirm_token)])
        first = PlannedOutfit.objects.get()
        stamp = first.updated_at
        res = self.batch([(g.form_uid, rec.confirm_token)])                      # повторне надсилання
        self.assertEqual(res["results"][0]["status"], "already")
        res = self.batch([(g.form_uid, alt.confirm_token)])                      # інший склад для того самого слота
        self.assertEqual(res["results"][0]["status"], "other_exists")
        self.assertIn("Замінити образ", res["results"][0]["message"])
        self.assertTrue(res["results"][0]["html"])                               # картка показує наявний план
        first.refresh_from_db()
        self.assertEqual((PlannedOutfit.objects.count(), first.updated_at), (1, stamp))
        self.assertEqual(frozenset(first.lines.values_list("item_id", "role")), plan_service.outfit_signature(rec))

    def test_two_choices_for_one_slot_in_one_request(self):
        g = self.three_days()[DAY][0]
        data = {"token": [g.result.outfits[0].confirm_token, g.result.outfits[1].confirm_token]}
        res = self.client.post(reverse("planner:calendar_plan_confirm"), data, **FETCH).json()
        self.assertEqual([r["status"] for r in res["results"]], ["saved", "rejected"])
        self.assertEqual(PlannedOutfit.objects.count(), 1)

    def test_same_outfit_on_different_days_and_independent_slots(self):
        groups = self.three_days()
        g1, s1 = groups[DAY]
        g2 = groups[DAY2][0]
        res = self.batch([(g1.form_uid, g1.result.outfits[0].confirm_token),
                          (s1.form_uid, s1.result.outfits[0].confirm_token),
                          (g2.form_uid, g2.result.outfits[0].confirm_token)])
        self.assertTrue(all(r["status"] == "saved" for r in res["results"]))
        self.assertEqual(PlannedOutfit.objects.filter(day=DAY).count(), 2)
        a = frozenset(PlannedOutfit.objects.get(day=DAY, slot="main").lines.values_list("item_id", "role"))
        b = frozenset(PlannedOutfit.objects.get(day=DAY2, slot="main").lines.values_list("item_id", "role"))
        self.assertEqual(a, b)

    def test_empty_and_too_many(self):
        res = self.client.post(reverse("planner:calendar_plan_confirm"), {}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "rejected")
        res = self.client.post(reverse("planner:calendar_plan_confirm"),
                               {"token": ["x"] * (plan_service.MAX_CHOICES + 1)}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "rejected")
        self.assertIn(str(plan_service.MAX_CHOICES), res["results"][0]["message"])
        self.assertEqual(PlannedOutfit.objects.count(), 0)

    # ---------------------------------------------------------------- заміна
    def test_replace_on_plan_page_needs_explicit_consent(self):
        g = self.three_days()[DAY][0]
        self.batch([(g.form_uid, g.result.outfits[0].confirm_token)])
        first = PlannedOutfit.objects.get()
        RUNS.clear()
        r = self.fragment(DAY, replace="main")
        self.assertEqual(len(RUNS), 1)                                          # лише слот заміни
        self.assertContains(r, "Підтвердити заміну")
        self.assertContains(r, "Так, замінити підтверджений образ")
        self.assertNotContains(r, 'name="pick"')                                # не потрапляє до групового збереження
        token = r.context["g"].result.outfits[1].confirm_token
        url = reverse("planner:calendar_plan_confirm")
        res = self.client.post(url, {"token": token, "replace": first.pk}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "rejected")               # без згоди
        res = self.client.post(url, {"token": token, "replace": first.pk + 7, "replace_ok": "1"}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "other_exists")           # не той план
        res = self.client.post(url, {"pick": ["a", "b"], "choice_a": token, "choice_b": token,
                                     "replace": first.pk, "replace_ok": "1"}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "rejected")               # заміна - лише одного образу
        self.assertEqual(PlannedOutfit.objects.get().pk, first.pk)
        res = self.client.post(url, {"token": token, "replace": first.pk, "replace_ok": "1"}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "replaced")
        self.assertEqual(PlannedOutfit.objects.get().shown_position, 2)
        self.assertEqual(self.fragment(DAY, replace="event-999").status_code, 404)

    def test_day_page_confirm_form_for_confirmed_slot_requires_consent(self):
        self.event(t_min=1, t_max=5)
        g = self.groups()[0]
        self.confirm(g.result.outfits[0].confirm_token)
        page = self.day_page()
        self.assertContains(page, 'name="replace_ok"')
        self.assertContains(page, "Підтвердити заміну")
        self.assertContains(page, f'name="replace" value="{PlannedOutfit.objects.get().pk}"')

    # ---------------------------------------------------------------- PRG, кеш, стан, навігація
    def test_post_redirect_get_with_one_time_result(self):
        groups = self.three_days()
        g = groups[DAY][0]
        plan_url = reverse("planner:calendar_plan") + "?day=" + DAY.isoformat()
        r = self.batch([(g.form_uid, g.result.outfits[0].confirm_token)], fetch=False, next=plan_url)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r["Location"], plan_url)
        RUNS.clear()
        page = self.client.get(plan_url)
        self.assertContains(page, "Збережено: 1")
        self.assertEqual(RUNS, [])                                               # без run - без підбору
        self.assertNotContains(self.client.get(plan_url), "Збережено: 1")       # підсумок - один раз
        r = self.batch([(g.form_uid, "зіпсований")], fetch=False, next="https://evil.example/")
        self.assertEqual(r["Location"], reverse("planner:calendar_period"))     # небезпечний next не приймається

    def test_cache_headers_and_status_endpoint_without_model_or_weather(self):
        g = self.three_days()[DAY][0]
        self.batch([(g.form_uid, g.result.outfits[0].confirm_token)])
        calls = []
        self.weather = forecast_of(calls=calls)
        RUNS.clear()
        plan_url = reverse("planner:calendar_plan") + "?day=" + DAY.isoformat()
        for url, mode in ((plan_url, "no-cache"), (reverse("planner:calendar_day", args=[DAY.isoformat()]), "no-cache"),
                          (reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]), "no-store"),
                          (reverse("planner:calendar_plan_status") + "?day=" + DAY.isoformat(), "no-store")):
            r = self.client.get(url)
            self.assertIn(mode, r["Cache-Control"], url)              # сторінки - перевірка; фрагменти - без кешу
            self.assertIn("private", r["Cache-Control"], url)
        self.assertEqual((RUNS, calls), ([], []))
        status = json.loads(self.client.get(reverse("planner:calendar_plan_status") + f"?day={DAY}&day={DAY2}").content)
        plan = PlannedOutfit.objects.get()
        self.assertEqual(status["days"][DAY.isoformat()]["main"]["plan"], plan.pk)
        self.assertIn("Підтверджено й збережено", status["days"][DAY.isoformat()]["main"]["html"])
        self.assertEqual(status["days"][DAY2.isoformat()], {})
        self.client.force_login(self.other)
        status = json.loads(self.client.get(reverse("planner:calendar_plan_status") + f"?day={DAY}").content)
        self.assertEqual(status["days"][DAY.isoformat()], {})                   # чужі плани не видно

    def test_fragment_modes(self):
        self.three_days()
        RUNS.clear()
        r = self.fragment(DAY)                                                   # лише склад і стан
        self.assertEqual(RUNS, [])
        self.assertContains(r, "Образ ще не підібрано")
        self.assertNotContains(r, 'name="pick"')
        r = self.fragment(DAY, run=1)
        self.assertEqual(len(RUNS), 2)
        self.assertContains(r, 'name="pick"', count=2)
        self.assertContains(r, "Не вибрано")
        self.assertContains(r, "Вибрати інший (варіантів:")

    def test_navigation_links(self):
        self.event(t_min=1, t_max=5)
        plan_url = reverse("planner:calendar_plan") + "?day=" + DAY.isoformat()
        RUNS.clear()
        r = self.client.get(plan_url)
        self.assertEqual(RUNS, [])                                               # сторінка плану сама не підбирає
        self.assertContains(r, "До календаря")
        self.assertContains(r, "Переглянути день")
        self.assertContains(r, plan_url.replace("&", "&amp;") + "&amp;run=1")
        day = self.day_page(run=False)
        self.assertContains(day, "До плану на вибрані дні")
        self.assertContains(day, f'href="{plan_url}"')
        period = self.client.get(reverse("planner:calendar_period") + f"?start={DAY}")
        self.assertContains(period, "До плану на вибрані дні")
        self.assertContains(period, 'name="run" value="1"')


class V4LabelsAndStateTests(BatchConfirmTests):
    """Розмежування вибору днів (календар) і вибору образів (план), стан актуальності для «Назад»."""
    test_batch_saves_only_picked_with_chosen_variant = None
    test_partial_success_reports_reasons_and_writes_nothing_for_failed = None
    test_existing_plans_not_overwritten_and_resubmit_is_safe = None
    test_two_choices_for_one_slot_in_one_request = None
    test_same_outfit_on_different_days_and_independent_slots = None
    test_empty_and_too_many = None
    test_replace_on_plan_page_needs_explicit_consent = None
    test_day_page_confirm_form_for_confirmed_slot_requires_consent = None
    test_post_redirect_get_with_one_time_result = None
    test_cache_headers_and_status_endpoint_without_model_or_weather = None
    test_fragment_modes = None
    test_navigation_links = None

    def test_day_pick_and_outfit_pick_are_different_actions(self):
        self.three_days()
        period = self.client.get(reverse("planner:calendar_period") + f"?start={DAY}")
        self.assertContains(period, 'name="day"')
        self.assertContains(period, "Підібрати образи для вибраних днів")
        self.assertNotContains(period, 'name="pick"')
        r = self.fragment(DAY, run=1)                     # робота й окрема вечірка - дві окремі галочки
        self.assertContains(r, "Зберегти цей образ", count=2)
        self.assertContains(r, 'name="pick"', count=2)
        self.assertNotContains(r, 'name="day"')
        groups = r.context["plan"].groups
        res = self.batch([(groups[1].form_uid, groups[1].result.outfits[0].confirm_token)])   # лише вечірка
        self.assertEqual(res["results"][0]["status"], "saved")
        self.assertEqual(list(PlannedOutfit.objects.values_list("slot", flat=True)), [groups[1].slot])
        r = self.fragment(DAY, run=1)
        self.assertContains(r, 'name="pick"', count=1)    # основний образ ще можна зберегти

    def test_state_change_without_new_plan_is_visible_to_back_navigation(self):
        g = self.three_days()[DAY][0]
        self.batch([(g.form_uid, g.result.outfits[0].confirm_token)])
        plan = PlannedOutfit.objects.get()
        status = lambda: json.loads(self.client.get(reverse("planner:calendar_plan_status") + f"?day={DAY}").content)
        before = status()["days"][DAY.isoformat()]["main"]
        self.assertEqual((before["plan"], before["state"]), (plan.pk, "ok"))
        self.assertIn('data-state="ok"', before["html"])
        page = self.day_page(run=False)
        self.assertContains(page, f'data-plans="main:{plan.pk}:ok"')
        calls = []
        self.weather = forecast_of(calls=calls)
        RUNS.clear()
        e = PlannerEvent.objects.get(day=DAY, separate_outfit=False)
        e.formality = 2                                   # склад плану той самий, стан - «потребує перевірки»
        e.save()
        after = status()["days"][DAY.isoformat()]["main"]
        self.assertEqual((after["plan"], after["state"]), (plan.pk, "review"))
        self.assertIn('data-state="review"', after["html"])
        self.assertEqual((RUNS, calls), ([], []))          # без моделі C і без прогнозу
        self.assertContains(self.day_page(run=False), f'data-plans="main:{plan.pk}:review"')
