"""Тестування побажань до образу на сторінці «План на вибрані дні».

Використовується спільний зі сторінкою дня механізм передавання побажань
(planner.views._preferences -> day_outfits.run_group).

Тести з підміненим генератором перевіряють повторний підбір лише вибраної групи,
пріоритет конкретної речі над типом основи, збереження підтверджених образів,
оброблення застарілих подій і відсутніх результатів, незалежність вибору інших груп
та підтвердження уточненого образу.

Інтеграційні тести з моделлю C перевіряють підбір образу з бажаною річчю або сукнею,
а також оброблення чужих і недоступних речей.
"""
import io
import shutil
import tempfile
import unittest
from datetime import time
from pathlib import Path
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from outfits.services.day_outfits import BASE_DRESS, GroupResult
from outfits.tests import MODEL_READY, make_export

from . import tests_plans as base
from .models import PlannedOutfit, PlannerEvent
from .services.planning import group_key
from .tests_plans import DAY, RUNS, engine_run_group

FETCH = {"HTTP_X_REQUESTED_WITH": "fetch"}
PREFS = []


def recording_run_group(profile, group_events, preference=None):
    PREFS.append(preference)
    res = engine_run_group(profile, group_events, preference=preference)
    if preference is not None and preference.item_pk is not None:          # як справжній механізм: річ - у кожному
        res.outfits = [o for o in res.outfits if any(p.item.pk == preference.item_pk for p in o.items)]
        res.preference_note = "бажана річ"
        if not res.outfits:
            return GroupResult(status="impossible", reasons=["З бажаною річчю жоден образ не відповідає вимогам."],
                               preference_note="бажана річ")
    return res


class PlanPreferenceTests(base.PlanTests):
    """Повторний підбір однієї групи з побажанням без моделі C."""

    # спільні setUp і допоміжні методи; власні тести tests_plans тут не повторюються
    locals().update({name: None for name in dir(base.PlanTests) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        from unittest import mock
        p = mock.patch("outfits.services.day_outfits.run_group", recording_run_group)
        p.start()
        self.addCleanup(p.stop)
        PREFS.clear()

    def two_groups(self):
        self.work = self.event(title="Робота", t_min=1, t_max=5)
        self.party = self.event(title="Вечірка", event_type="party", t_min=0, t_max=3, separate_outfit=True,
                                start_time=time(19), end_time=time(22))
        r = self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?run=1")
        return r.context["plan"].groups

    def refine(self, slot, members, *, mode="refine", **pref):
        key = group_key(members)
        params = {mode: slot}
        if "item" in pref:
            params[f"pref_item_{key}"] = pref["item"]
        if "base" in pref:
            params[f"pref_base_{key}"] = pref["base"]
        RUNS.clear()
        PREFS.clear()
        return self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?" + urlencode(params))

    def batch(self, choices):
        data = {"pick": [uid for uid, _ in choices]}
        for uid, token in choices:
            data[f"choice_{uid}"] = token
        return self.client.post(reverse("planner:calendar_plan_confirm"), data, **FETCH).json()

    def test_panel_is_closed_and_lazy_by_default(self):
        self.two_groups()
        r = self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?run=1")
        html = r.content.decode()
        self.assertEqual(html.count("data-pref-panel>"), 2)                      # закрита панель у кожній групі
        self.assertIn("Побажання до образу", html)
        self.assertIn("?refine=main", html)
        self.assertNotIn("<optgroup", html)                                     # перелік речей - один на сторінку
        plan_page = self.client.get(reverse("planner:calendar_plan") + f"?day={DAY}")
        self.assertContains(plan_page, 'id="planner-pref-items"')
        self.assertContains(plan_page, "<optgroup")

    def test_refine_runs_only_target_group_with_base(self):
        main, sep = self.two_groups()
        r = self.refine(sep.slot, [self.party], base=BASE_DRESS)
        self.assertEqual(len(RUNS), 1)                                          # лише вечірка
        self.assertIn("Вечірка", RUNS[0][0])
        self.assertEqual((PREFS[0].base, PREFS[0].item_pk), (BASE_DRESS, None))
        self.assertEqual(r.context["g"].slot, sep.slot)
        self.assertContains(r, 'data-slot="%s"' % sep.slot)
        self.assertNotContains(r, 'data-slot="main"')                           # інші групи не повертаються
        self.assertContains(r, 'name="pick"', count=1)
        # панель побажань із поточним побажанням відкрита
        self.assertRegex(r.content.decode(), r"<details\b[^>]*\bdata-pref-panel\b[^>]*\sopen\b[^>]*>")
        self.assertEqual(PlannedOutfit.objects.count(), 0)                      # нічого не збережено

    def test_item_has_priority_over_base(self):
        main, _ = self.two_groups()
        item = main.result.outfits[0].items[0].item
        r = self.refine("main", [self.work], item=str(item.pk), base=BASE_DRESS)
        self.assertEqual((PREFS[0].item_pk, PREFS[0].base), (item.pk, None))
        self.assertContains(r, "Підібрано з побажанням: бажана річ")
        for o in r.context["g"].result.outfits:
            self.assertIn(item.pk, {p.item.pk for p in o.items})

    def test_no_results_explained_and_panel_kept(self):
        main, _ = self.two_groups()
        other = get_user_model().objects.get(email="other@example.net")         # річ, якої немає в образах групи
        from wardrobe.models import Item
        absent = Item.objects.filter(profile=self.profile).exclude(
            pk__in=[p.item.pk for o in main.result.outfits for p in o.items]).order_by("pk").first()
        pk = absent.pk if absent is not None else 999999
        r = self.refine("main", [self.work], item=str(pk))
        self.assertContains(r, "З бажаною річчю жоден образ")
        self.assertContains(r, "Інші групи подій це не змінило")
        self.assertContains(r, "data-pref-panel")                               # можна спробувати інше побажання
        self.assertNotContains(r, 'name="pick"')
        self.assertTrue(other)

    def test_other_group_choice_independent_and_refined_outfit_saved(self):
        main, sep = self.two_groups()
        main_token = main.result.outfits[1].confirm_token                     # вибір основної групи до уточнення
        r = self.refine(sep.slot, [self.party], base=BASE_DRESS)
        refined = r.context["g"].result.outfits[0]
        res = self.batch([(main.form_uid, main_token), (sep.form_uid, refined.confirm_token)])
        self.assertEqual([x["status"] for x in res["results"]], ["saved", "saved"])
        plans = {p.slot: p for p in PlannedOutfit.objects.all()}
        self.assertEqual(plans["main"].shown_position, 2)
        self.assertEqual(frozenset(plans[sep.slot].lines.values_list("item_id", "role")),
                         frozenset((p.item.pk, p.role) for p in refined.items))

    def test_confirmed_group_not_refined_but_replace_with_preference_needs_consent(self):
        main, _ = self.two_groups()
        self.batch([(main.form_uid, main.result.outfits[0].confirm_token)])
        plan = PlannedOutfit.objects.get()
        r = self.refine("main", [self.work], base=BASE_DRESS)                  # звичайне уточнення
        self.assertEqual(RUNS, [])
        self.assertContains(r, "Підтверджено й збережено")
        self.assertNotContains(r, 'name="pick"')
        r = self.refine("main", [self.work], mode="replace", item=str(main.result.outfits[1].items[0].item.pk))
        self.assertEqual(len(RUNS), 1)
        self.assertIsNotNone(PREFS[0].item_pk)
        self.assertContains(r, "Так, замінити підтверджений образ")
        self.assertContains(r, "data-pref-panel")
        token = r.context["g"].result.outfits[0].confirm_token
        url = reverse("planner:calendar_plan_confirm")
        res = self.client.post(url, {"token": token, "replace": plan.pk}, **FETCH).json()
        self.assertEqual(res["results"][0]["status"], "rejected")              # без згоди
        res = self.client.post(url, {"token": token, "replace": plan.pk, "replace_ok": "1"}, **FETCH).json()
        self.assertIn(res["results"][0]["status"], ("replaced", "other_exists"))
        self.assertEqual(PlannedOutfit.objects.count(), 1)

    def test_stale_events_after_refine(self):
        main, sep = self.two_groups()
        r = self.refine(sep.slot, [self.party], base=BASE_DRESS)
        token = r.context["g"].result.outfits[0].confirm_token
        self.party.separate_outfit = False                                     # групування змінилося
        self.party.save()
        r = self.refine(sep.slot, [self.party], base=BASE_DRESS)
        self.assertContains(r, "Цю групу подій зараз не знайдено")
        self.assertEqual(RUNS, [])
        res = self.batch([(sep.form_uid, token)])
        self.assertEqual(res["results"][0]["status"], "rejected")
        self.assertIn("Події дня змінилися", res["results"][0]["message"])

    def test_other_user_cannot_refine_foreign_group(self):
        self.two_groups()
        RUNS.clear()
        self.client.force_login(self.other)
        r = self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?refine=main")
        self.assertContains(r, "Цю групу подій зараз не знайдено")              # чужих подій не видно
        self.assertEqual(RUNS, [])


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=base.TMP_MEDIA)
class PlanPreferenceIntegrationTests(TestCase):
    """Справжній run_group: той самий механізм побажань, що й на сторінці дня."""

    def setUp(self):
        from unittest import mock
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        User = get_user_model()
        self.user = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.other = User.objects.create_user(email="other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        self.client.force_login(self.user)
        p = mock.patch("django.utils.timezone.localdate", lambda *a, **k: base.TODAY)
        p.start()
        self.addCleanup(p.stop)
        self.work = PlannerEvent.objects.create(profile=self.profile, title="Робота", day=DAY, event_type="work",
                                                start_time=time(9), end_time=time(18), t_min=12, t_max=16)

    def refine(self, **params):
        key = group_key([self.work])
        q = {"refine": "main"}
        q.update({f"pref_{k}_{key}": v for k, v in params.items()})
        return self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?" + urlencode(q))

    def test_item_and_base_and_rejections(self):
        from wardrobe.models import Item
        r = self.client.get(reverse("planner:calendar_day_fragment", args=[DAY.isoformat()]) + "?run=1")
        g = r.context["plan"].groups[0]
        self.assertEqual(g.result.status, "ok")
        item = g.result.outfits[-1].items[0].item
        r = self.refine(item=str(item.pk), base="dress")                      # річ має пріоритет
        g = r.context["g"]
        self.assertEqual(g.result.status, "ok", g.result.reasons)
        self.assertTrue(all(item.pk in {p.item.pk for p in o.items} for o in g.result.outfits))
        r = self.refine(base="dress")
        g = r.context["g"]
        if g.result.status == "ok":
            self.assertTrue(all(any(p.role == "full_body" for p in o.items) for o in g.result.outfits))
        else:
            self.assertTrue(g.result.reasons)
        foreign = Item.objects.get(pk=item.pk)                                 # така сама річ, але іншої користувачки
        foreign.pk = None
        foreign.profile = self.other.profile
        foreign.save()
        r = self.refine(item=str(foreign.pk))
        self.assertNotEqual(r.context["g"].result.status, "ok")
        self.assertContains(r, "Бажана річ недоступна")
        item.status = "temporarily_unavailable"
        item.save()
        r = self.refine(item=str(item.pk))
        # Недоступну річ перелік побажань не пропонує; якщо статус змінився після відкриття сторінки, наявний
        # механізм run_group не дає жодного образу з нею (пояснення - його власне, загальне).
        self.assertNotEqual(r.context["g"].result.status, "ok")
        self.assertTrue(r.context["g"].result.reasons)
        self.assertNotContains(r, 'name="pick"')
