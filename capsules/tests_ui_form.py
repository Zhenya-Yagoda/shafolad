"""Капсули, форма й тексти: приховані варіанти (море / відпочинок, змішана), сезонна капсула без прогнозу,
назви рівнів формальності, «особлива подія», вилучені речі над результатом, підказка про прогноз.

Перевіряється й сумісність: перевірка форми приймає приховані варіанти, тож сценарії експериментів S2, S4, S4L
проходять форму з тими самими ситуаціями, а «Сформувати знову» не змінює збережених параметрів.
"""
import json
import re
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .forms_v3 import (HIDDEN_VARIANTS, SEASONAL_FORECAST_NOTE, UNSUPPORTED_VARIANT_NOTE, CapsuleV3Form,
                       encode_json, occasions_of)
from .models import Capsule
from .tests_v3 import MODEL_READY, TMP_MEDIA_V3, CapsuleV3RealTests, form_data


class HiddenVariantsTests(SimpleTestCase):
    """Приховані варіанти, сезонна капсула без прогнозу, підписи формальності й тексти помилок."""

    def valid(self, **kw):
        form = CapsuleV3Form(form_data(**kw))
        self.assertTrue(form.is_valid(), form.errors)
        return form.cleaned_data

    def test_visible_choices_exclude_hidden_variants(self):
        form = CapsuleV3Form()
        self.assertEqual([r.data["value"] for r in form.travel_radios], ["city", "business"])
        self.assertEqual([r.data["value"] for r in form.character_radios], ["casual", "work"])
        self.assertEqual(set(HIDDEN_VARIANTS), {"sea", "mixed"})

    def test_validation_still_accepts_hidden_variants_with_same_occasions(self):
        self.assertEqual(occasions_of(self.valid(travel_variant="sea", dressy=None)), [("walk", None)])
        seasonal = dict(kind="seasonal", travel_variant=None)
        self.assertEqual(occasions_of(self.valid(**seasonal, character="mixed")), [("walk", None), ("work", None)])
        self.assertEqual(occasions_of(self.valid(**seasonal, character="mixed", work_event="study",
                                                 work_formality="2")), [("walk", None), ("study", 2)])

    def test_experiment_scenarios_pass_the_form(self):
        from .experiments_v3 import scenario_form
        data = json.loads((Path(settings.BASE_DIR) / "capsules/experiments/scenarios_v3.json")
                          .read_text(encoding="utf-8"))
        by_id = {s["id"]: s for s in data["scenarios"]}
        self.assertEqual(by_id["S2"]["form"]["travel_variant"], "sea")
        self.assertEqual(by_id["S4"]["form"]["character"], "mixed")
        for sc in data["scenarios"]:
            cleaned = scenario_form(sc)                   #  ExperimentError, якщо форма не приймає сценарій
            self.assertTrue(occasions_of(cleaned))
        self.assertEqual(occasions_of(scenario_form(by_id["S2"])), [("walk", None)])
        self.assertEqual(occasions_of(scenario_form(by_id["S4"]))[0], ("walk", None))

    def test_formality_labels_keep_numeric_values(self):
        form = CapsuleV3Form()
        self.assertEqual(form.fields["work_formality"].choices,
                         [("", "Типова для ситуації"), ("1", "Повсякденний (casual)"),
                          ("2", "Напівформальний (smart casual)"), ("3", "Формальний (діловий стиль)")])
        self.assertEqual(self.valid(travel_variant="business", work_formality="3")["work_formality"], 3)
        self.assertIsNone(self.valid(travel_variant="business", work_formality="")["work_formality"])

    def test_seasonal_capsule_has_no_forecast(self):
        today = timezone.localdate()
        data = form_data(kind="seasonal", travel_variant=None, character="casual", weather_mode="forecast",
                         city="Черкаси", city_label="Черкаси, Україна", city_lat="49.4", city_lon="32.0",
                         start=today.isoformat(), days="3")
        form = CapsuleV3Form(data)
        self.assertFalse(form.is_valid())
        self.assertIn("Для сезонної капсули прогноз недоступний", " ".join(form.errors["weather_mode"]))
        travel = CapsuleV3Form(form_data(weather_mode="forecast", city="Черкаси", city_label="Черкаси, Україна",
                                         city_lat="49.4", city_lon="32.0", start=today.isoformat(), days="3"))
        self.assertTrue(travel.is_valid(), travel.errors)

    def test_dressy_error_texts(self):
        form = CapsuleV3Form(form_data(outfits="3", dressy_outfits="4"))
        self.assertIn("Образи для особливих подій входять до загальної кількості", form.errors["dressy_outfits"][0])

    def test_limit_note_text(self):
        from .services_v3 import user_notes
        res = SimpleNamespace(stats={}, outfits=[], limit_reached=True, fully_covered=False)
        notes = user_notes(res, {"max_items": 5})
        self.assertTrue(any("Досягнуто обмеження кількості речей" in n for n in notes))
        note = next((n for n in notes if "насамперед враховує погоду" in n), None)
        self.assertIsNotNone(note, notes)
        for fragment in ("заплановані події", "Кількість різних образів залежить"):
            self.assertIn(fragment, note)


class StaticFormTests(SimpleTestCase):
    """Скрипт форми: сезонна капсула перемикається з прогнозу на режим за сезоном."""

    def read(self, rel):
        return (Path(settings.BASE_DIR) / "capsules" / rel).read_text(encoding="utf-8")

    def test_js_switches_seasonal_forecast_to_season(self):
        js = self.read("static/capsules/capsules_v3.js")
        self.assertIn('if (kind === "seasonal" && mode === "forecast")', js)


class BuilderPageTests(TestCase):
    """Сторінка конструктора й «Сформувати знову» для збережених капсул різних видів."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="capsule-form@example.net",
                                                         password="test-password-123")
        self.client.force_login(self.user)
        self.url = reverse("capsules:builder")

    def test_builder_texts_and_layout(self):
        page = self.client.get(self.url)
        html = page.content.decode()
        for text in ("Потрібні образи для особливих подій", "За потреби можна додати особливу подію",
                     "За сезоном (без прогнозу)", "без урахування конкретної температури",
                     "Робота чи навчання?", "Який дрескод для роботи чи навчання?", "Який дрескод для роботи?",
                     "Для прогулянок і щоденних справ", "Для роботи або навчання", "Напівформальний"):
            self.assertIn(text, html, text)
        # типовий дрескод: для ділової поїздки - напівформальний; для роботи чи навчання - залежно від ситуації
        self.assertRegex(html, r'data-dresscode-for="business">За замовчуванням\W+напівформальний')
        self.assertRegex(html, r"для роботи\W+напівформальний стиль, для навчання\W+повсякденний")
        for hidden in ('value="sea"', 'value="mixed"', "Море / відпочинок", "Змішана"):
            self.assertNotIn(hidden, html, hidden)
        forecast = re.search(r'<div class="form-check form-check-inline"([^>]*)><input[^>]*value="forecast"', html)
        self.assertIsNotNone(forecast)
        self.assertIn('data-show-kind="travel"', forecast.group(1))
        self.assertEqual(html.count('class="sl-weather-panel"'), 2)
        self.assertIn('class="sl-acc-grid"', html)

    def capsule(self, **params):
        base = {"version": 3, "kind": "travel", "travel_variant": "city", "outfits": 5, "dressy": False,
                "weather_mode": "season", "season": "autumn", "result": {}}
        base.update(params)
        return Capsule.objects.create(profile=self.user.profile, title="Збережена", scenario="x",
                                      purpose=base["kind"], weather_mode=base["weather_mode"], params=base)

    def test_reform_hidden_variant_shows_note_and_empty_form(self):
        for params in ({"travel_variant": "sea"}, {"kind": "seasonal", "travel_variant": "", "character": "mixed"}):
            cap = self.capsule(**params)
            before = dict(cap.params)
            page = self.client.get(self.url + f"?from={cap.pk}")
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, UNSUPPORTED_VARIANT_NOTE)
            self.assertIsNone(page.context["replace_target"])
            self.assertNotIn("replace_id", page.context["form"].initial)
            cap.refresh_from_db()
            self.assertEqual(cap.params, before)                          # збережені параметри не змінено
            self.assertEqual(self.client.get(cap.get_absolute_url()).status_code, 200)

    def test_reform_seasonal_forecast_switches_to_season_mode(self):
        cap = self.capsule(kind="seasonal", travel_variant="", character="casual", weather_mode="forecast",
                           season="", start="2026-11-18", days=3, city="Черкаси")
        before = dict(cap.params)
        page = self.client.get(self.url + f"?from={cap.pk}")
        self.assertContains(page, SEASONAL_FORECAST_NOTE)
        self.assertEqual(page.context["replace_target"], cap)
        initial = page.context["form"].initial
        self.assertEqual(initial["weather_mode"], "season")
        self.assertEqual(initial["season"], "autumn")
        self.assertEqual(initial["replace_id"], cap.pk)
        cap.refresh_from_db()
        self.assertEqual(cap.params, before)

    def test_reform_regular_capsule_has_no_note(self):
        cap = self.capsule()
        page = self.client.get(self.url + f"?from={cap.pk}")
        self.assertNotContains(page, "data-reform-note")
        self.assertEqual(page.context["replace_target"], cap)

    def test_forecast_note_only_for_forecast_capsules(self):
        season = self.capsule()
        forecast = self.capsule(weather_mode="forecast")
        Capsule.objects.filter(pk=forecast.pk).update(date_from=date(2026, 11, 18), date_to=date(2026, 11, 20))
        self.assertNotContains(self.client.get(season.get_absolute_url()), "data-forecast-note")
        page = self.client.get(forecast.get_absolute_url())
        self.assertContains(page, "data-forecast-note")
        for fragment in ("Погоду взято з прогнозу на момент формування", "свіжий прогноз",
                         "результат може відрізнятися"):
            self.assertContains(page, fragment)


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA_V3, OUTFIT_VISUALIZATION_ENABLED=True)
class ResultWordingTests(TestCase):
    """З моделлю C: назва особливої події в результаті й вилучені речі над результатом."""

    setUp = CapsuleV3RealTests.setUp
    post = CapsuleV3RealTests.post

    def test_dressy_is_called_special_event(self):
        resp = self.post(dressy="on", dressy_event="dining", dressy_outfits="1")
        result = resp.context["result"]
        html = resp.content.decode()
        dressy = [r for r in result.requirements if r.kind == "dressy"]
        self.assertEqual([r.label for r in dressy], ["Особлива подія: Ресторан, театр"])
        self.assertIn("Особливі події", html)
        self.assertNotRegex(html, r"особлив\w* вихо")
        lines = [line["who"] for o in result.outfits for v in o.variants for line in v.lines]
        if any("Ресторан" in w for w in lines):
            self.assertTrue(any("(особлива подія)" in w for w in lines))

    def test_excluded_items_listed_above_result(self):
        first = self.post().context["result"]
        item = first.items[0][0]
        resp = self.post(excluded=str(item.pk))
        html = resp.content.decode()
        block = re.search(r"data-excluded-summary>(.*?)</div>", html, re.S)
        self.assertIsNotNone(block)
        self.assertIn(item.subcategory.name, block.group(1))
        self.assertIn("data-clear-excluded", block.group(1))
        self.assertLess(html.index("data-excluded-summary"), html.index("Що взяти"))
        self.assertNotIn(item.pk, {it.pk for it, _ in resp.context["result"].items})


class DressyEventChoicesTests(SimpleTestCase):
    """«Урочиста подія» прихована у виборі, але приймається перевіркою й показується, якщо вже вибрана."""

    def options(self, form):
        return [code for code, _ in form.fields["dressy_event"].widget.choices]

    def test_visible_events_and_validation(self):
        self.assertEqual(self.options(CapsuleV3Form()), ["dining", "party"])
        form = CapsuleV3Form(form_data(dressy_event="ceremony"))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["dressy_event"], "ceremony")
        self.assertIn("ceremony", self.options(form))                      # уже вибрана - видно у списку
        self.assertIn("ceremony", self.options(CapsuleV3Form(initial={"dressy_event": "ceremony"})))
        self.assertNotIn("ceremony", self.options(CapsuleV3Form(form_data(dressy_event="party"))))

    def test_busy_note_only_for_repeat(self):
        js = (Path(settings.BASE_DIR) / "capsules/static/capsules/capsules_v3.js").read_text(encoding="utf-8")
        self.assertIn("if (note) note.hidden = !(on && repeating);", js)
        rerun = js[js.index("function rerun("):js.index("function renderPending(")]
        self.assertLess(rerun.index("repeating = true;"), rerun.index("form.requestSubmit()"))
