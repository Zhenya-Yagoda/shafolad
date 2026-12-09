"""Тестування спільних механізмів формування та збереження капсул.

1. Синтетичні перевірки: нижня межа кількості речей та формування погодних умов.
2. Прогноз погоди: відповідність дат, групування за температурними класами, оброблення помилок.
3. Інтеграційні перевірки: відповідність м'яких ключів ранжуванню образів, формальність речей,
   ізоляція даних користувачів, захист речей від видалення, незмінність збереженого складу капсули
   після зміни статусу речей та атомарність заміни.
4. Перевірка параметрів алгоритму, груп аксесуарів та локального покращення.
"""

import io
import json
import re
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from capsules.engine.model import Need

from .forms_v3 import encode_json
from .tests_v3 import MODEL_READY, TMP_MEDIA_V3, CapsuleV3RealTests, form_data

User = get_user_model()


# ---------------------------------------------------------------------- 1. синтетичні
class LowerBoundFormulaTests(unittest.TestCase):
    """Мінімальна кількість речей основи для m різних основ (доданок нижньої межі)."""

    def test_min_base_items(self):
        from capsules.engine.bounds_universal import min_base_items
        self.assertEqual(min_base_items(5, 9, 9, 9), 5)
        self.assertEqual(min_base_items(4, 9, 9, 9), 4)
        self.assertEqual(min_base_items(2, 9, 9, 9), 2)
        self.assertEqual(min_base_items(2, 9, 9, 0), 3)
        self.assertEqual(min_base_items(5, 9, 1, 0), 6)
        self.assertIsNone(min_base_items(5, 2, 2, 0))
        self.assertEqual(min_base_items(0, 0, 0, 0), 0)


class ConditionTests(unittest.TestCase):
    """Погодні умови капсул: технічна дата сезону, перевірка ручних умов, групування прогнозу."""

    CUTS = {"H": 25, "W": 18, "M": 6, "C": 0}

    def test_technical_season_day_is_single_season(self):
        from capsules.engine.requirements import technical_season_day
        from outfits.engine.context_rules import seasons_of
        cfg = json.loads((Path(settings.BASE_DIR) / "outfits/engine/configs/context_rules.json")
                         .read_text(encoding="utf-8"))
        for season in ("winter", "spring", "summer", "autumn"):
            self.assertEqual(seasons_of(technical_season_day(season, 2026), cfg), frozenset({season}))

    def test_conditions_validation(self):
        from capsules.engine.requirements import manual_condition, season_condition
        with self.assertRaises(ValueError):
            manual_condition(20, 10, "summer")
        with self.assertRaises(ValueError):
            season_condition("monsoon")
        c = season_condition("winter")
        self.assertIsNone(c.t_min)
        self.assertIn("без температури", c.label)

    def test_forecast_grouping_by_rule_classes_with_envelope(self):
        from capsules.engine.requirements import forecast_conditions
        daily = [(date(2026, 11, 16), 2.0, 5.0), (date(2026, 11, 17), 3.0, 4.0),
                 (date(2026, 11, 18), 8.0, 14.0), (date(2026, 11, 19), 7.0, 19.0)]
        groups = forecast_conditions(daily, self.CUTS)
        self.assertEqual([n for _, n in groups], [2, 1, 1])
        cold = groups[0][0]
        self.assertEqual((cold.t_min, cold.t_max), (2.0, 5.0))
        self.assertEqual(cold.days, (date(2026, 11, 16), date(2026, 11, 17)))
        self.assertIn("2 дн.", cold.label)
        self.assertIn("тепло вдень", groups[2][0].label)


# ---------------------------------------------------------------------- 2. прогноз капсул
class FetchConditionsTests(SimpleTestCase):
    """fetch_conditions: дні, межі класів правил, помилки прогнозу."""

    def data(self, days=4):
        return {"start": date(2026, 11, 18), "days": days, "city_lat": 49.44, "city_lon": 32.06}

    def test_days_and_grouping_follow_context_rule_cuts(self):
        from outfits.services.engine import get_rules
        from capsules.engine.requirements import forecast_conditions
        from capsules.services_v3 import fetch_conditions
        temps = {date(2026, 11, 18): (1.8, 9.8), date(2026, 11, 19): (7.6, 11.9),
                 date(2026, 11, 20): (2.0, 9.0), date(2026, 11, 21): (-0.2, 4.6)}
        asked = []

        def forecast(lat, lon, day):
            asked.append((lat, lon, day))
            return SimpleNamespace(t_min=temps[day][0], t_max=temps[day][1])
        with mock.patch("outfits.weather.forecast", side_effect=forecast):
            got = fetch_conditions(self.data())
        self.assertEqual(asked, [(49.44, 32.06, date(2026, 11, 18) + timedelta(days=i)) for i in range(4)])
        cfg = get_rules().cfg
        expected = forecast_conditions([(d, *temps[d]) for d in sorted(temps)], cfg["class_cuts"], cfg=cfg)
        self.assertEqual([(c.label, c.t_min, c.t_max, c.days, n) for c, n in got],
                         [(c.label, c.t_min, c.t_max, c.days, n) for c, n in expected])
        self.assertEqual(sum(n for _, n in got), 4)

    def test_errors_are_user_messages(self):
        from outfits import weather
        from capsules.services_v3 import CapsuleInputError, fetch_conditions
        with mock.patch("outfits.weather.forecast", side_effect=weather.WeatherError("немає зв'язку")):
            with self.assertRaisesRegex(CapsuleInputError, r"Прогноз на 18\.11\.2026 недоступний"):
                fetch_conditions(self.data(1))
        with mock.patch("outfits.weather.forecast", return_value=SimpleNamespace(t_min=5, t_max=None)):
            with self.assertRaisesRegex(CapsuleInputError, "неповні або некоректні"):
                fetch_conditions(self.data(1))
        with mock.patch("outfits.weather.forecast", return_value=SimpleNamespace(t_min=9, t_max=3)):
            with self.assertRaisesRegex(CapsuleInputError, "неповні або некоректні"):
                fetch_conditions(self.data(1))

    def test_form_forecast_mode_uses_fetch_conditions(self):
        from capsules.services_v3 import conditions_from_form
        data = dict(self.data(2), weather_mode="forecast", city="Черкаси", city_label="Черкаси, Україна")
        with mock.patch("outfits.weather.forecast", return_value=SimpleNamespace(t_min=2, t_max=5)):
            conds, note = conditions_from_form(data)
        self.assertEqual(len(conds), 1)
        self.assertEqual(conds[0].days, (date(2026, 11, 18), date(2026, 11, 19)))
        self.assertIn("Черкаси, Україна", note)


class CapsuleConfigurationTests(SimpleTestCase):
    """Перевірка параметрів локального пошуку та груп аксесуарів."""

    def test_configuration(self):
        from capsules import forms_v3
        from capsules.engine import local_search

        self.assertEqual(local_search.MAX_PASSES, 3)
        self.assertEqual(list(forms_v3.ACCESSORY_LABELS), [
            "bag", "headwear", "scarf", "gloves", "eyewear", "belt",
            "earrings", "necklace", "bracelet", "ring", "watch",
        ])

class LocalSearchTests(SimpleTestCase):
    """improve(): вилучення зайвих речей без втрати покриття й обмін «річ на річ»."""

    def problem(self, value):
        class Ev:
            def __init__(self, S):
                self.S = frozenset(S)
                self.cov, self.cost = value(self.S)

            def cover_key(self):
                return (self.cov,)

            def key(self):
                return (-self.cov, self.cost)
        return SimpleNamespace(evaluate=lambda S: Ev(S), priority="compact"), Ev

    def test_removes_redundant_and_swaps_for_better_key(self):
        from capsules.engine.local_search import improve

        # покриття = кількість різних «груп» речей; вартість = сума номерів речей
        def value(S):
            return len({i // 10 for i in S}), sum(S)
        pr, Ev = self.problem(value)
        S = frozenset({11, 12, 21})
        S2, ev = improve(pr, S, Ev(S), swap_ids=[1, 13, 20])
        self.assertEqual(ev.cov, 2)                     # покриття не втрачено
        # 11 вилучено як зайву (12 тримає ту саму групу), потім 12 → 1 і 21 → 13 - дешевші за тим самим покриттям
        self.assertEqual(S2, frozenset({1, 13}))

    def test_max_passes_limit(self):
        from capsules.engine.local_search import improve
        calls = []

        def value(S):
            calls.append(S)
            return 1, 0
        pr, Ev = self.problem(value)
        improve(pr, frozenset({1}), Ev(frozenset({1})), swap_ids=[], max_passes=1)
        self.assertEqual(len(calls), 2)                 # початкова оцінка + одна спроба вилучення


# ---------------------------------------------------------------------- 3. справжній конвеєр
@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA_V3, OUTFIT_VISUALIZATION_ENABLED=True)
class CoreMechanismTests(TestCase):
    """З моделлю C: м'які ключі, формальність, ізоляція користувачів, захист речей, збереження й заміна капсули."""

    setUp = CapsuleV3RealTests.setUp
    post = CapsuleV3RealTests.post

    def save(self, resp, **extra):
        data = {"token": resp.context["draft_token"], "title": "", "mode": "new"}
        data.update(extra)
        return self.client.post(reverse("capsules:save"), data)

    def saved(self, title="Капсула", **post):
        from capsules.models import Capsule
        resp = self.post(**post)
        self.save(resp, title=title)
        return resp, Capsule.objects.get(profile=self.profile, title=title)

    def test_soft_keys_follow_ranking_order(self):
        from capsules.engine.problem import CapsuleProblem
        from outfits.services.ranking import (event_key, open_shoes_key, preference_key, warm_on_warm_key,
                                              weather_key)
        pr = CapsuleProblem(self.profile, [Need(date(2026, 11, 3), "walk", 8, 12, "outdoor")])
        outs, _ = pr.outfits_of([i.id for i in pr.core])
        self.assertTrue(outs)
        inp = pr.need_ctx[0].inputs
        for o in outs[:50]:
            self.assertEqual(pr.soft(0, o.candidate),
                             tuple(weather_key(o.candidate, inp)) + (open_shoes_key(o.candidate, inp),
                                                                     warm_on_warm_key(o.candidate, inp))
                             + tuple(preference_key(o.candidate, inp)) + (event_key(o.candidate, inp),))

    def test_formality_follows_confirmed_item_limits(self):
        from wardrobe.models import Item
        pk = {}
        for it in Item.objects.filter(profile=self.profile).select_related("subcategory"):
            pk.setdefault(it.subcategory.name, it.pk)
        names = ("Светр", "Джинси", "Кросівки")
        if not all(n in pk for n in names):
            self.skipTest("у тестовому гардеробі немає потрібних речей")
        items = ",".join(str(pk[n]) for n in names)
        out = io.StringIO()
        call_command("capsule_check", email=self.user.email, event="ceremony", day="2026-09-14", t_min=12, t_max=25,
                     venue="indoor_commute", items=items, stdout=out)
        self.assertIn("цільова формальність 3", out.getvalue())
        self.assertNotIn("ДОПУСТИМИЙ", out.getvalue())
        Item.objects.filter(pk__in=[pk[n] for n in names]).update(formality_min=1, formality_max=3)
        out = io.StringIO()
        call_command("capsule_check", email=self.user.email, event="ceremony", day="2026-09-14", t_min=12, t_max=25,
                     venue="indoor_commute", items=items, stdout=out)
        self.assertIn("ДОПУСТИМИЙ", out.getvalue())
        self.assertIn("(підтверджена)", out.getvalue())

    def test_only_own_items_and_foreign_user_gets_nothing(self):
        resp = self.post()
        result = resp.context["result"]
        own = set(self.profile.items.values_list("pk", flat=True))
        used = {it.pk for it, _ in result.items} | {it.pk for it in result.accessories}
        self.assertTrue(used and used <= own)
        other = User.objects.create_user(email="capsule-core-other@example.net", password="S3cure-pass-123")
        self.client.force_login(other)
        data = form_data(outfits="3", dressy=None, weather_mode="manual", excluded=",".join(map(str, sorted(own))),
                         manual_conditions=encode_json([{"t_min": 4, "t_max": 10}]))
        page = self.client.post(reverse("capsules:builder"), data)
        self.assertEqual(page.status_code, 200)
        foreign = page.context.get("result")
        if foreign is not None:                          # порожній гардероб: жодної речі, жодного комплекту
            self.assertEqual(list(foreign.items) + list(foreign.accessories), [])
            self.assertFalse(foreign.fully_covered)

    def test_isolation_between_users(self):
        from capsules.models import Capsule
        resp, cap = self.saved()
        other = User.objects.create_user(email="capsule-core-iso@example.net", password="S3cure-pass-123")
        self.client.force_login(other)
        self.assertEqual(self.client.get(cap.get_absolute_url()).status_code, 404)
        self.assertEqual(self.client.post(reverse("capsules:delete", args=[cap.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("capsules:builder") + f"?from={cap.pk}").status_code, 404)
        r = self.save(resp)                              
        self.assertRedirects(r, reverse("capsules:builder"))
        self.assertNotContains(self.client.get(reverse("capsules:list")), cap.title)
        self.assertEqual(Capsule.objects.count(), 1)

    def test_database_rejects_foreign_item(self):
        from django.db import IntegrityError, transaction
        from capsules.models import CapsuleItem
        from wardrobe.models import Item
        _, cap = self.saved()
        other = User.objects.create_user(email="capsule-core-db@example.net", password="S3cure-pass-123")
        foreign = Item.objects.filter(profile=self.profile).first()
        foreign.pk = None
        foreign.profile = other.profile
        foreign.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            CapsuleItem.objects.create(capsule=cap, item=foreign, profile=self.profile)

    def test_delete_capsule_keeps_items_and_item_is_protected_while_saved(self):
        from capsules.models import Capsule
        from wardrobe.models import Item
        resp, cap = self.saved(title="Захищена капсула")
        item = resp.context["result"].items[0][0]
        r = self.client.post(reverse("wardrobe:item_delete", args=[item.pk]), follow=True)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())
        self.assertContains(r, "Захищена капсула")
        self.assertContains(r, f'href="{cap.get_absolute_url()}"')
        before = Item.objects.count()
        self.client.post(reverse("capsules:delete", args=[cap.pk]))
        self.assertFalse(Capsule.objects.filter(pk=cap.pk).exists())
        self.assertEqual(Item.objects.count(), before)

    def test_status_change_keeps_snapshot_and_reform_uses_current_status(self):
        from wardrobe.models import STATUS_TEMPORARILY_UNAVAILABLE, Item
        resp, cap = self.saved()
        item = resp.context["result"].items[0][0]
        before = list(cap.lines.values_list("item_id", flat=True))
        Item.objects.filter(pk=item.pk).update(status=STATUS_TEMPORARILY_UNAVAILABLE)
        page = self.client.get(cap.get_absolute_url())
        self.assertContains(page, "тимчасово недоступний")
        self.assertEqual(list(cap.lines.values_list("item_id", flat=True)), before)
        again = self.post().context["result"]
        self.assertNotIn(item.pk, {it.pk for it, _ in again.items} | {it.pk for it in again.accessories})

    def test_saved_view_does_not_recompute(self):
        resp, cap = self.saved()
        with mock.patch("capsules.engine.universal.solve_universal", side_effect=AssertionError("перерахунок")), \
             mock.patch("capsules.services_v3.form_universal", side_effect=AssertionError("перерахунок")):
            page = self.client.get(cap.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        shown = {it.pk for it, _ in resp.context["result"].items}
        self.assertEqual({it.pk for it, _ in page.context["result"].items}, shown)

    def test_reform_and_atomic_replace(self):
        from capsules.models import Capsule, CapsuleOutfitItem
        _, cap = self.saved(title="Стара")
        page = self.client.get(reverse("capsules:builder") + f"?from={cap.pk}")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["form"].initial["replace_id"], cap.pk)
        self.assertContains(page, "Сформувати повторно капсулу «Стара»")
        resp = self.post(replace_id=str(cap.pk),
                         manual_conditions=encode_json([{"t_min": 2, "t_max": 6}]))
        self.assertEqual(resp.context["draft_title"], "Стара")
        old_lines = sorted(cap.lines.values_list("item_id", flat=True))
        old_needs = sorted(cap.needs.values_list("t_min", flat=True))
        with mock.patch.object(CapsuleOutfitItem.objects, "bulk_create", side_effect=RuntimeError("збій")):
            with self.assertRaises(RuntimeError):
                self.save(resp, mode="replace", replace_id=str(cap.pk))
        cap.refresh_from_db()
        self.assertEqual(sorted(cap.lines.values_list("item_id", flat=True)), old_lines)     # не змінилася
        self.assertEqual(sorted(cap.needs.values_list("t_min", flat=True)), old_needs)
        self.save(resp, mode="replace", replace_id=str(cap.pk), title="Стара")
        self.assertEqual(Capsule.objects.filter(profile=self.profile).count(), 1)
        self.assertEqual(set(Capsule.objects.get(pk=cap.pk).needs.values_list("t_min", flat=True)), {2.0})
        resp3 = self.post(replace_id=str(cap.pk))
        self.save(resp3, mode="new")                                     # або окремою капсулою
        self.assertEqual(Capsule.objects.filter(profile=self.profile).count(), 2)

    def test_list_page(self):
        self.saved(title="Моя поїздка")
        page = self.client.get(reverse("capsules:list"))
        self.assertContains(page, "Моя поїздка")
        self.assertContains(page, "Сформувати знову")

    def test_recommendations_page_visualization_unchanged(self):
        r = self.client.get(reverse("outfits:recommendations"),
                            {"event": "work", "day": "2026-10-20", "t_min": "6", "t_max": "10", "venue": "indoor_commute"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content.decode().count("data-board-open="), len(r.context["result"].outfits))
