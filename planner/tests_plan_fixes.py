"""Календар: «Підібрати інший» лише для однієї групи, причини невідповідності побажаної
речі, стани варіантів (рекомендований / деталі в панелі / вибрано) і ШІ-візуалізація підтвердженого образу.

Модель C підмінено генератором з тими самими правилами (tests_plans), погода - тестовим прогнозом, звернення до
Gemini (outfit_genai.client.generate) - підмінено: реальних запитів немає. Поведінку скрипта в браузері ці тести
не перевіряють.
"""
import io
import re
import shutil
import tempfile
from datetime import date
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import PlannedOutfit
from .tests_plans import DAY, RUNS
from . import tests_plans_ui as ui                    # модуль
from .tests_plans_ui import DAY2, FETCH

ROOT = Path(__file__).resolve().parent


def _nulled(cls):
    return {name: None for name in dir(cls) if name.startswith("test_")}


class DayReplaceTests(ui.BatchConfirmTests):
    """«Підібрати інший» у картці підтвердженого образу на сторінці дня: підбирається лише слот цієї картки
    (і на сервері, і в посиланні), інші групи дня не перебудовуються."""
    locals().update(_nulled(ui.BatchConfirmTests))

    def saved_day(self):
        groups = self.three_days()
        main1, sep1 = groups[DAY]
        res = self.batch([(main1.form_uid, main1.result.outfits[0].confirm_token),
                          (sep1.form_uid, sep1.result.outfits[0].confirm_token)])
        self.assertEqual([r["status"] for r in res["results"]], ["saved", "saved"])
        return PlannedOutfit.objects.get(day=DAY, slot="main"), PlannedOutfit.objects.get(day=DAY, separate=True)

    def day_url(self, **params):
        from urllib.parse import urlencode
        return reverse("planner:calendar_day", args=[DAY.isoformat()]) + ("?" + urlencode(params) if params else "")

    def test_card_button_targets_only_its_slot(self):
        main, sep = self.saved_day()
        html = self.client.get(self.day_url()).content.decode()
        frag = reverse("planner:calendar_day_fragment", args=[DAY.isoformat()])
        for plan in (main, sep):
            card = html[html.index(f'id="plan-{plan.pk}"'):]
            card = card[:card.index("</article>")]
            self.assertIn(f'?run=1&amp;replace={plan.slot}"', card)                  # без скрипта - лише цей слот
            self.assertIn(f'data-day-replace="{frag}?replace={plan.slot}"', card)   # зі скриптом - фрагмент заміни
            self.assertIn("data-replace-box", card)
            self.assertNotRegex(card, r'\?run=1"')                         # без підбору всього дня

    def test_server_runs_only_this_group(self):
        main, sep = self.saved_day()
        before = set(PlannedOutfit.objects.values_list("pk", "slot", "shown_position"))
        RUNS.clear()
        r = self.client.get(self.day_url(run=1, replace="main"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(RUNS), 1)                                   # лише основний образ
        self.assertNotIn("Вечірка", RUNS[0][0])
        groups = r.context["plan"].groups
        self.assertEqual([g.slot for g in groups if not g.not_run], ["main"])
        self.assertTrue(all(g.result is None for g in groups if g.not_run))        # окремий образ не перебудовано
        html = r.content.decode()
        self.assertEqual(html.count("data-day-group"), 1)
        self.assertIn("Інші групи цього дня не перебудовувалися", html)
        self.assertIn("Підтвердити заміну", html)
        self.assertEqual(set(PlannedOutfit.objects.values_list("pk", "slot", "shown_position")), before)
        # окремий образ теж лише сам
        RUNS.clear()
        self.client.get(self.day_url(run=1, replace=sep.slot))
        self.assertEqual(len(RUNS), 1)
        self.assertIn("Вечірка", RUNS[0][0])

    def test_preference_in_replace_mode_stays_in_group(self):
        self.saved_day()
        r = self.client.get(self.day_url(run=1, replace="main"))
        key = next(g.key for g in r.context["plan"].groups if g.slot == "main")
        self.assertContains(r, '<input type="hidden" name="replace" value="main">')
        RUNS.clear()
        r = self.client.get(self.day_url(run=1, replace="main", **{f"pref_base_{key}": "separates"}))
        self.assertEqual(len(RUNS), 1)
        self.assertEqual([g.slot for g in r.context["plan"].groups if not g.not_run], ["main"])

    def test_unknown_or_foreign_slot_runs_nothing(self):
        self.saved_day()
        RUNS.clear()
        r = self.client.get(self.day_url(run=1, replace="sep-999"), follow=True)
        self.assertEqual(RUNS, [])
        self.assertIsNone(r.context["plan"])
        self.assertContains(r, "Підтвердженого образу для заміни немає")
        self.client.force_login(self.other)
        RUNS.clear()
        self.client.get(self.day_url(run=1, replace="main"))
        self.assertEqual(RUNS, [])

    def test_fragment_replace_isolated_and_confirm_returns_day_card(self):
        main, sep = self.saved_day()
        RUNS.clear()
        html = self.fragment(DAY, replace="main").content.decode()
        self.assertEqual(len(RUNS), 1)
        self.assertIn('data-confirm-url="' + reverse("planner:calendar_plan_confirm") + '"', html)
        self.assertIn("csrfmiddlewaretoken", html)
        tokens = re.findall(r'name="replace_token_[^"]+" value="([^"]+)"', html)
        self.assertGreater(len(tokens), 1)
        r = self.client.post(reverse("planner:calendar_plan_confirm"),
                             {"token": tokens[1], "replace": main.pk, "replace_ok": "1", "view": "day"}, **FETCH)
        row = r.json()["results"][0]
        self.assertEqual(row["status"], "replaced")
        new = PlannedOutfit.objects.get(day=DAY, slot="main")
        self.assertIn(f'id="plan-{new.pk}"', row["card_html"])
        self.assertIn(f'data-plan="{new.pk}"', row["card_html"])
        self.assertIn("data-day-replace", row["card_html"])
        self.assertEqual(new.shown_position, 2)
        self.assertTrue(PlannedOutfit.objects.filter(pk=sep.pk).exists())            # інший образ не змінено

    def test_day_page_has_pref_items_for_replace_panel(self):
        self.saved_day()
        html = self.client.get(self.day_url()).content.decode()
        self.assertIn('<template id="planner-pref-items">', html)
        self.assertIn("<optgroup", html[html.index('<template id="planner-pref-items">'):])


class ChoiceStateTests(ui.BatchConfirmTests):
    """Перевіряє незалежність станів рекомендованого, переглянутого та вибраного варіантів.
    Деталі й вибір позначаються лише в одному рядку відповідно, без виділення решти варіантів
    або всієї групи.
    """
    locals().update(_nulled(ui.BatchConfirmTests))

    def test_only_one_option_marked(self):
        self.three_days()
        html = self.fragment(DAY, run=1).content.decode()
        uid = re.search(r'data-uid="([^"]+)"', html).group(1)
        part = html[html.index(f'data-uid="{uid}"'):]
        part = part[:part.find('class="sl-planner-summary-group sl-group"', 1)]
        rows = re.findall(r'<li class="(sl-choice-option[^"]*)"', part)
        self.assertGreater(len(rows), 1)
        self.assertEqual(rows[0], "sl-choice-option is-chosen is-previewed")
        self.assertTrue(all(r == "sl-choice-option" for r in rows[1:]), rows)
        self.assertEqual(part.count("data-tag-chosen>"), 1)                       # видима лише в першому рядку
        self.assertEqual(part.count("data-tag-chosen hidden"), len(rows) - 1)
        self.assertEqual(part.count("data-tag-viewing>"), 1)
        self.assertEqual(part.count("data-tag-viewing hidden"), len(rows) - 1)
        self.assertEqual(part.count("рекомендує система"), 1)
        self.assertEqual(part.count('aria-pressed="true"'), 1)
        self.assertIn("Показати деталі", part)
        self.assertIn("Деталі варіанта:", part)
        self.assertIn("Показ деталей не змінює вибору", part)

    def test_replace_panel_marks_choice_for_replacement(self):
        groups = self.three_days()
        g = groups[DAY][0]
        self.batch([(g.form_uid, g.result.outfits[0].confirm_token)])
        html = self.fragment(DAY, replace="main").content.decode()
        self.assertIn("вибрано для заміни", html)
        self.assertEqual(html.count("is-chosen is-previewed"), 1)

    def test_styles_light_and_mobile_safe(self):
        css = (ROOT / "static" / "planner" / "planner.css").read_text(encoding="utf-8")
        # CSS-правила станів вибору, починаючи з останнього входження .sl-group-state.is-selected.
        fix = css[css.rindex(".sl-group-state.is-selected"):]

        def rule(selector):                                   # оголошення останнього правила селектора у фрагменті
            found = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", fix)
            self.assertTrue(found, selector)
            return found[-1]
        self.assertRegex(rule(".sl-choice-thumbs li"), r"background:\s*transparent")     # мініатюри не «активні»
        self.assertRegex(rule(".sl-group-state.is-selected"), r"background:\s*var\(--sl-surface\)")
        self.assertRegex(fix, r"\.sl-choice-option\.is-chosen\s*\{")
        self.assertRegex(fix, r"\.sl-choice-option\.is-previewed\s*\{")
        self.assertNotRegex(fix, r"(?<![-\w])width:\s*\d{3,}px")                      # без широких фіксованих ширин
        self.assertRegex(fix, r"@media\s*\(\s*max-width:\s*575\.98px\s*\)\s*\{\s*\.sl-opt-tag\s*\{\s*"
                              r"white-space:\s*normal\s*;?\s*\}")
        js = (ROOT / "static" / "planner" / "planner.js").read_text(encoding="utf-8")
        show = js[js.index("function showDetail"):js.index("function openCancel")]
        self.assertIn('o.classList.toggle("is-previewed", on)', show)               # лише один рядок
        sync = js[js.index("function syncChoice"):js.index("function showDetail")]
        self.assertIn('o.classList.toggle("is-chosen", on)', sync)


@override_settings(GEMINI_API_KEY="test-key-not-real", GENAI_DAILY_LIMIT=5)
class PlanGenaiTests(ui.BatchConfirmTests):
    """ШІ-візуалізація підтвердженого образу: лише вручну, зі збереженням; повторний показ - збережене зображення;
    інший склад - інший ключ і новий запис; доступ лише власниці; без реальних запитів."""
    locals().update(_nulled(ui.BatchConfirmTests))

    def setUp(self):
        super().setUp()
        from outfit_genai import client
        from outfit_genai.tests import FAKE
        p = mock.patch.object(client, "generate", return_value=FAKE)
        self.api = p.start()
        self.addCleanup(p.stop)

    def look(self, plan):
        return self.client.post(reverse("planner:calendar_plan_genai_lookup"), {"token": str(plan.pk)})

    def gen(self, plan, **extra):
        data = {"token": str(plan.pk), "consent": "1"}
        data.update(extra)
        return self.client.post(reverse("planner:calendar_plan_genai_generate"), data)

    def saved(self):
        groups = self.three_days()
        main1 = groups[DAY][0]
        main2 = groups[DAY2][0]
        res = self.batch([(main1.form_uid, main1.result.outfits[0].confirm_token),
                          (main2.form_uid, main2.result.outfits[0].confirm_token)])
        self.assertEqual([r["status"] for r in res["results"]], ["saved", "saved"])
        return groups, PlannedOutfit.objects.get(day=DAY, slot="main"), PlannedOutfit.objects.get(day=DAY2, slot="main")

    def test_button_only_for_confirmed_and_no_request_on_render(self):
        from outfit_genai.models import GeneratedOutfitImage
        groups, p1, _ = self.saved()
        day_html = self.client.get(reverse("planner:calendar_day", args=[DAY.isoformat()])).content.decode()
        self.assertIn(f'data-genai-open data-plan-genai data-token="{p1.pk}"', day_html)
        self.assertIn('data-lookup-url="' + reverse("planner:calendar_plan_genai_lookup") + '"', day_html)
        self.assertIn('data-generate-url="' + reverse("planner:calendar_plan_genai_generate") + '"', day_html)
        frag = self.fragment(DAY).content.decode()                                  # сторінка плану
        self.assertIn(f'data-plan-genai data-token="{p1.pk}"', frag)
        run_html = self.fragment(DAY, run=1).content.decode()                       # непідтверджені варіанти - без неї
        self.assertEqual(run_html.count("data-plan-genai"), 1)                      # лише підтверджений основний
        self.api.assert_not_called()
        self.assertEqual(GeneratedOutfitImage.objects.count(), 0)

    def test_disabled_without_key(self):
        self.saved()
        with override_settings(GEMINI_API_KEY=""):
            html = self.client.get(reverse("planner:calendar_day", args=[DAY.isoformat()])).content.decode()
            self.assertNotIn("data-plan-genai", html)
            self.assertNotIn('id="genai-dialog"', html)
            self.assertEqual(self.look(PlannedOutfit.objects.first()).status_code, 404)

    def test_manual_generation_saved_and_reused(self):
        from outfit_genai.models import STATUS_DONE, GeneratedOutfitImage
        _, p1, p2 = self.saved()
        r = self.look(p1).json()
        self.assertEqual(r["state"], "none")                                        # перевірка без запиту
        self.api.assert_not_called()
        r = self.gen(p1, consent="0")
        self.assertEqual(r.status_code, 400)                                        # без згоди - нічого
        self.api.assert_not_called()
        r = self.gen(p1).json()
        self.assertTrue(r["ok"] and r["created"])
        self.assertEqual(self.api.call_count, 1)
        row = GeneratedOutfitImage.objects.get()
        self.assertEqual(row.status, STATUS_DONE)
        self.assertEqual(sorted((e["pk"], e["role"]) for e in row.items),
                         sorted(p1.lines.values_list("item_id", "role")))          # склад саме цього плану
        again = self.look(p1).json()
        self.assertEqual(again["state"], "done")
        self.assertIn(reverse("outfit_genai:image", args=[row.pk]), again["image_url"])
        r = self.gen(p1).json()
        self.assertFalse(r["created"])                                              # збережене, без нового запиту
        self.assertEqual(self.api.call_count, 1)
        # той самий склад в іншому плані - те саме зображення без запиту
        self.assertEqual(sorted(p1.lines.values_list("item_id", "role")), sorted(p2.lines.values_list("item_id", "role")))
        self.assertEqual(self.look(p2).json()["state"], "done")
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)
        self.assertEqual(self.api.call_count, 1)

    def test_changed_composition_is_new_key(self):
        from outfit_genai import services
        from outfit_genai.models import GeneratedOutfitImage
        groups, p1, _ = self.saved()
        self.gen(p1)
        old_key = GeneratedOutfitImage.objects.get().cache_key
        r = self.fragment(DAY, replace="main")
        g = next(x for x in r.context["plan"].groups if x.slot == "main")
        alt = next(o for o in g.result.outfits if not o.same_as_confirmed)
        r = self.client.post(reverse("planner:calendar_plan_confirm"),
                             {"token": alt.confirm_token, "replace": p1.pk, "replace_ok": "1"}, **FETCH)
        self.assertEqual(r.json()["results"][0]["status"], "replaced")
        new = PlannedOutfit.objects.get(day=DAY, slot="main")
        self.assertEqual(self.look(new).json()["state"], "none")                    # інший склад - зображення немає
        self.gen(new)
        self.assertEqual(self.api.call_count, 2)
        keys = set(GeneratedOutfitImage.objects.values_list("cache_key", flat=True))
        self.assertEqual(len(keys), 2)
        self.assertIn(old_key, keys)
        payload = {"u": self.profile.pk, "items": [[i, r] for i, r in new.lines.values_list("item_id", "role")]}
        self.assertEqual(services.prepare(self.profile, payload).cache_key, (keys - {old_key}).pop())

    def test_owner_only_and_bad_token(self):
        _, p1, _ = self.saved()
        for token in ("abc", "", "999999"):
            r = self.client.post(reverse("planner:calendar_plan_genai_lookup"), {"token": token})
            self.assertEqual(r.status_code, 400)
        self.client.force_login(self.other)
        r = self.gen(p1)
        self.assertEqual(r.status_code, 400)
        self.assertIn("не знайдено", r.json()["message"])
        self.api.assert_not_called()
        # номер плану не приймається адресами «Образів» (там - лише підписаний токен картки)
        self.client.force_login(self.user)
        r = self.client.post(reverse("outfit_genai:lookup"), {"token": str(p1.pk)})
        self.assertEqual(r.status_code, 400)

    def test_deleted_item_blocks_generation(self):
        _, p1, _ = self.saved()
        line = p1.lines.first()
        line.item.delete()
        r = self.gen(p1)
        self.assertEqual(r.status_code, 400)
        self.assertIn("вже немає", r.json()["message"])
        self.api.assert_not_called()


class PreferenceReasonTests(TestCase):
    """Причини невідповідності бажаної речі - з тієї самої серверної перевірки правил (context_rules.role_check):
    конкретна категорія (температура, сезон, правила взуття, формальність, погодні правила) для кожної події."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp_media = tempfile.mkdtemp(prefix="planner-reason-media-")

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(cls.tmp_media, ignore_errors=True)

    def setUp(self):
        from outfits.tests_day_outfits import Base
        self.override = override_settings(MEDIA_ROOT=self.tmp_media)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.b = Base()
        self.b.addCleanup = self.addCleanup
        self.b.init_wardrobe()

    def message(self, code, reqs):
        from outfits.engine import multi_context as mc
        from outfits.services import day_outfits as d
        parts = [self.b.part(r, f"Подія {k + 1}") for k, r in enumerate(reqs)]
        item = next(i for i in self.b.items if i.code == code)
        pk = self.b.w.by_id[item.id].pk
        _, msg, _ = d._preference_variants(d.Preference(item_pk=pk), self.b.w, mc, parts, mc.combine(parts, self.b.cfg),
                                           self.b.cfg)
        return msg

    def test_concrete_reasons(self):
        from outfits.services.recommendation import RecommendationRequest as R
        day = date(2026, 11, 24)
        cold = R("walk", day, -1, 3, venue="outdoor")
        formal = R("work", day, 1, 5, formality=3, venue="indoor_commute")
        msg = self.message("sandals", [cold])
        self.assertTrue(msg.startswith("Річ «Босоніжки» не підходить для «Подія 1»: "), msg)
        self.assertRegex(msg, r"сезон\W+річ позначено для сезонів «весна, літо»")
        self.assertIn("дата припадає на «осінь»", msg)
        self.assertRegex(msg, r"правила взуття\W+відкрите або легке взуття не вдягають у холод")
        self.assertRegex(msg, r"температура\W")
        jeans = self.message("jeans", [formal])
        self.assertRegex(jeans, r"формальність\W+річ підходить до рівня «напівформальний»")
        self.assertIn("потрібен рівень «формальний»", jeans)
        self.assertRegex(self.message("tshirt", [formal]),
                         r"формальність\W+для формальної події потрібен формальний верх")
        summer_hot = R("walk", date(2026, 7, 15), 30, 35, venue="outdoor")
        self.assertRegex(self.message("coat", [summer_hot]),
                         r"погодні правила\W+такий тип верхнього одягу не вдягають у теплу погоду")
        # кілька подій: причини для кожної події, яка річ не приймає
        two = self.message("sneakers", [cold, formal])
        self.assertRegex(two, r"для «Подія 1»:\s*температура\W")
        self.assertRegex(two, r"для «Подія 2»:\s*формальність\W")

    def test_reasons_consistent_with_rules(self):
        """Причина є тоді й лише тоді, коли правило не допускає річ (одна реалізація перевірок)."""
        from outfits.services.recommendation import RecommendationRequest as R
        day = date(2026, 11, 24)
        for req in (R("walk", day, -1, 3, venue="outdoor"), R("work", day, 1, 5, formality=3, venue="indoor"),
                    R("walk", date(2026, 7, 15), 30, 35, venue="outdoor"), R("home", day, 1, 5)):
            c = self.b.part(req).constraints
            if c.role_filter is None:
                continue
            for item in self.b.items:
                for role in ("top", "bottom", "full_body", "shoes", "mid", "outer", "accessory"):
                    reasons = c.role_reasons(item, role)
                    self.assertEqual(bool(reasons), not c.role_filter(item, role), (item.code, role, reasons))
                    self.assertTrue(all(reasons))
