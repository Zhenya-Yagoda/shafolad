"""Тестування компактного відображення варіантів, панелі побажань та скасування підтверджених образів.

Використовуються підмінений генератор із чинними правилами підбору та тестовий прогноз погоди.
Перевіряються доступність усіх варіантів групи, єдина панель деталей, відповідність даних дошки
вибраному варіанту та відображення панелі побажань.

Скасування через fetch перевіряється щодо належності плану користувачу, незалежності інших планів
та можливості повторного підбору лише відповідної групи.
Виконання JavaScript у браузері ці тести не перевіряють.
"""
import json
import re
from datetime import time

from django.urls import reverse

from .models import PlannedOutfit
from .tests_plans import DAY
from . import tests_plans_ui as ui                    # модуль
from .tests_plans_ui import DAY2, FETCH


class CompactChoiceTests(ui.BatchConfirmTests):
    """Усі варіанти групи у фрагменті, одна панель перегляду, панелі побажань і заміни."""

    locals().update({name: None for name in dir(ui.BatchConfirmTests) if name.startswith("test_")})

    def group_html(self, html, uid):
        start = html.index(f'data-uid="{uid}"')
        nxt = html.find('class="sl-planner-summary-group sl-group"', start + 1)
        return html[start:nxt if nxt != -1 else len(html)]

    def test_all_variants_available_with_single_detail_panel(self):
        groups = self.three_days()
        html = self.fragment(DAY, run=1).content.decode()
        for g in groups[DAY]:
            part = self.group_html(html, g.form_uid)
            n = len(g.result.outfits)
            self.assertGreater(n, 1)
            self.assertEqual(part.count('data-choice-radio'), n)                  # рекомендований і всі альтернативи
            self.assertEqual(part.count('data-choice-view'), n)                   # перегляд будь-якого варіанта
            self.assertEqual(part.count('data-choice-thumbs'), n)             # склад кожного варіанта
            self.assertEqual(part.count('<template data-choice-notes>'), n)
            self.assertEqual(part.count('data-choice-detail'), 1)                 # одна панель перегляду
            self.assertEqual(part.count('data-board-open='), 1)                   # «Дошка образу» - один раз
            self.assertEqual(part.count('<summary>Чому цей образ</summary>'), 1)  # пояснення - один раз
            self.assertIn("Рекомендований образ", part)
            for k in range(1, n):
                self.assertIn(f"Альтернатива {k}", part)
            # кожен варіант має власні дані дошки саме зі своїм складом
            for o in g.result.outfits:
                self.assertIn(f'data-board-id="{o.board_id}"', part)
                data = re.search(rf'<script id="sl-board-data-{o.board_id}" type="application/json">(.*?)</script>',
                                 part, re.S)
                self.assertIsNotNone(data, o.board_id)
                ids = sorted(i["id"] for i in json.loads(data.group(1))["items"])
                self.assertEqual(ids, sorted(p.item.pk for p in o.items))
            # спочатку панель показує вибраний (рекомендований) варіант
            first = g.result.outfits[0]
            # обидва атрибути - в одному елементі, у будь-якому порядку
            board = re.escape(first.board_id)
            self.assertRegex(part, rf'<[a-z]+\b(?=[^>]*\bdata-board-open="{board}")'
                                   r'(?=[^>]*\bdata-detail-board\b)[^>]*>')
            # склад: назва й колір речей видно в рядку варіанта
            item = first.items[0].item
            self.assertIn(item.subcategory.name, part)
            # вибір лише позначає намір; галочка «Зберегти цей образ» не позначена за замовчуванням
            self.assertNotIn('data-pick checked', part)

    def test_pref_panel_is_prominent(self):
        self.three_days()
        html = self.fragment(DAY, run=1).content.decode()
        self.assertEqual(html.count('sl-pref-toggle'), 2)
        self.assertIn("Побажання до образу", html)
        self.assertIn("основа або конкретна річ", html)
        self.assertIn("data-pref-panel>", html)                                   # закрита за замовчуванням

    def test_replace_panel_has_compact_variants(self):
        groups = self.three_days()
        g = groups[DAY][0]
        self.batch([(g.form_uid, g.result.outfits[0].confirm_token)])
        html = self.fragment(DAY, replace="main").content.decode()
        self.assertIn("data-replace-panel", html)
        self.assertIn("data-choice-detail", html)
        self.assertEqual(html.count("data-board-open="), 1)
        self.assertGreater(html.count("data-choice-view"), 1)


class InlineCancelTests(ui.BatchConfirmTests):
    """Скасування підтвердженого образу через fetch або без JavaScript, лише власником відповідного плану."""

    locals().update({name: None for name in dir(ui.BatchConfirmTests) if name.startswith("test_")})

    def saved_two(self):
        groups = self.three_days()
        main1, sep1 = groups[DAY]
        main2 = groups[DAY2][0]
        res = self.batch([(main1.form_uid, main1.result.outfits[0].confirm_token),
                          (sep1.form_uid, sep1.result.outfits[0].confirm_token),
                          (main2.form_uid, main2.result.outfits[1].confirm_token)])
        self.assertEqual([r["status"] for r in res["results"]], ["saved", "saved", "saved"])
        return groups

    def cancel(self, pk, fetch=True):
        return self.client.post(reverse("planner:calendar_plan_cancel", args=[pk]), {}, **(FETCH if fetch else {}))

    def test_confirmed_block_has_inline_cancel_with_fallback(self):
        self.saved_two()
        plan = PlannedOutfit.objects.get(day=DAY, slot="main")
        html = self.fragment(DAY).content.decode()
        url = reverse("planner:calendar_plan_cancel", args=[plan.pk])
        self.assertIn(f'data-cancel-open="{url}"', html)
        self.assertIn(f'href="{url}', html)                                       # без скрипта - сторінка підтвердження
        self.assertIn("data-cancel-box hidden", html)
        self.assertIn("Так, скасувати", html)

    def test_cancel_only_this_plan(self):
        self.saved_two()
        main1 = PlannedOutfit.objects.get(day=DAY, slot="main")
        others = set(PlannedOutfit.objects.exclude(pk=main1.pk).values_list("pk", "slot", "day", "shown_position"))
        r = self.cancel(main1.pk)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual((data["day"], data["slot"]), (DAY.isoformat(), "main"))
        self.assertEqual(data["rerun"], reverse("planner:calendar_day_fragment", args=[DAY.isoformat()])
                         + "?refine=main")
        self.assertFalse(PlannedOutfit.objects.filter(pk=main1.pk).exists())
        self.assertEqual(set(PlannedOutfit.objects.values_list("pk", "slot", "day", "shown_position")), others)
        # повторне скасування - зрозуміла відмова, нічого не змінюється
        again = self.cancel(main1.pk)
        self.assertEqual(again.status_code, 404)
        self.assertFalse(again.json()["ok"])
        self.assertIn("не знайдено", again.json()["message"])
        self.assertEqual(PlannedOutfit.objects.count(), 2)

    def test_foreign_plan_denied(self):
        self.saved_two()
        plan = PlannedOutfit.objects.get(day=DAY, slot="main")
        self.client.force_login(self.other)
        r = self.cancel(plan.pk)
        self.assertEqual(r.status_code, 404)
        self.assertFalse(r.json()["ok"])
        self.assertEqual(self.cancel(plan.pk, fetch=False).status_code, 404)
        self.assertEqual(self.client.get(reverse("planner:calendar_plan_cancel", args=[plan.pk])).status_code, 404)
        self.assertTrue(PlannedOutfit.objects.filter(pk=plan.pk).exists())

    def test_rerun_after_cancel_returns_only_this_group(self):
        self.saved_two()
        main1 = PlannedOutfit.objects.get(day=DAY, slot="main")
        rerun = self.cancel(main1.pk).json()["rerun"]
        sep = PlannedOutfit.objects.get(day=DAY, separate=True)
        r = self.client.get(rerun, **FETCH)
        html = r.content.decode()
        self.assertEqual(html.count("data-group "), 1)
        self.assertIn('data-slot="main"', html)
        self.assertIn('name="pick"', html)                                         # знову можна вибрати
        self.assertNotIn("Підтверджено й збережено", html)
        self.assertTrue(PlannedOutfit.objects.filter(pk=sep.pk).exists())          # окремий образ не змінено
        self.assertEqual(PlannedOutfit.objects.count(), 2)

    def test_non_js_cancel_unchanged(self):
        self.saved_two()
        plan = PlannedOutfit.objects.get(day=DAY, slot="main")
        url = reverse("planner:calendar_plan_cancel", args=[plan.pk])
        self.assertContains(self.client.get(url), "Скасувати підтвердження образу?")
        plan_url = reverse("planner:calendar_plan") + f"?day={DAY}"
        r = self.client.post(url, {"next": plan_url})
        self.assertRedirects(r, plan_url, fetch_redirect_response=False)
        self.assertEqual(PlannedOutfit.objects.count(), 2)


class PreviewNotesTests(ui.BatchConfirmTests):
    """Пояснення «Чому цей образ» кожного варіанта - у його прихованому шаблоні; панель спочатку показує пояснення
    вибраного (рекомендованого) варіанта; без пояснень блок прихований."""
    locals().update({name: None for name in dir(ui.BatchConfirmTests) if name.startswith("test_")})

    def test_notes_per_variant(self):
        from unittest import mock
        from outfits.services.day_outfits import GroupResult
        from outfits.services.recommendation import OutfitView
        self.event(t_min=1, t_max=5)
        outs = [OutfitView(1, 0.5, [], ["Пояснення першого"], {"stream": "C"}, 0.0),
                OutfitView(2, 0.4, [], ["Пояснення другого", "Ще рядок"], {"stream": "P"}, 0.0),
                OutfitView(3, 0.3, [], [], {"stream": "C"}, 0.0)]
        with mock.patch("outfits.services.day_outfits.run_group", return_value=GroupResult(outfits=outs)):
            html = self.fragment(DAY, run=1).content.decode()
        templates = re.findall(r"<template data-choice-notes>(.*?)</template>", html, re.S)
        self.assertEqual(len(templates), 3)
        self.assertIn("Пояснення першого", templates[0])
        self.assertIn("Пояснення другого", templates[1])
        self.assertIn("Ще рядок", templates[1])
        self.assertNotIn("Пояснення першого", templates[1])
        self.assertEqual(templates[2].strip(), "")
        detail = html[html.index("data-choice-detail"):]
        self.assertIn("Пояснення першого", detail[:detail.index("</details>")])
        self.assertNotIn('data-detail-why hidden', detail[:400])
        self.assertEqual(html.count("<summary>Чому цей образ</summary>"), 1)
