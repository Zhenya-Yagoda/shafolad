"""Ділова поїздка - лише робочі образи: ситуації задачі, ігнорування особливих подій, пояснення при повторному
формуванні старої капсули, збереження старих капсул і оцінок, сценарії експериментів S3 (постановка «робота +
прогулянка» через extra_occasions лише в коді експериментів) і S3W, інтерфейс форми.
"""
import io
import json
import unittest
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from . import ratings
from .experiments_v3 import ExperimentError, scenario_form
from .forms_v3 import (BUSINESS_REFORM_NOTE, BUSINESS_SCOPE, CapsuleV3Form, VARIANT_DEFAULTS, form_params,
                       occasions_of, reform_initial)
from .models import Capsule
from .services_v3 import spec_from_form
from .storage import put_draft
from .tests_ratings import make_draft, make_items
from .tests_v3 import form_data

try:
    from outfits.tests import MODEL_READY
except Exception:  # pragma: no cover
    MODEL_READY = False

User = get_user_model()
SCENARIOS = Path(settings.BASE_DIR) / "capsules" / "experiments" / "scenarios_v3.json"


def business(**kw):
    return form_data(travel_variant="business", **kw)


class BusinessFormTests(SimpleTestCase):
    """Форма ділової поїздки: лише робота, без особливих подій, позначка постановки й пояснення під час повтору."""

    def valid(self, **kw):
        form = CapsuleV3Form(business(**kw))
        self.assertTrue(form.is_valid(), form.errors)
        return form.cleaned_data

    def test_only_work_occasion(self):
        self.assertEqual(occasions_of(self.valid(work_formality="2")), [("work", 2)])
        self.assertEqual(occasions_of(self.valid()), [("work", None)])

    def test_dressy_values_never_reach_business_capsule(self):
        # прихований після перемикання варіантів блок особливих подій: увімкнений, навіть з некоректними значеннями
        for extra in ({"dressy": "on", "dressy_event": "party", "dressy_outfits": "2"},
                      {"dressy": "on", "dressy_event": "", "dressy_outfits": "99"},
                      {"dressy": "on", "dressy_event": "ceremony", "dressy_outfits": ""}):
            data = self.valid(**extra)
            self.assertEqual((data["dressy"], data["dressy_event"], data["dressy_outfits"]), (False, "", 0), extra)
            from .engine.requirements import Condition
            spec = spec_from_form(data, (Condition("manual", 10, 18, "autumn", label="10…18 °C"),))
            self.assertIsNone(spec.dressy)
            self.assertEqual(spec.dressy_outfits, 0)
            self.assertEqual([o.event for o in spec.occasions], ["work"])
            self.assertFalse(form_params(data)["dressy"])
        # для «Міста» особливі події працюють
        city = CapsuleV3Form(form_data(dressy="on", dressy_event="party", dressy_outfits="2"))
        self.assertTrue(city.is_valid(), city.errors)
        self.assertEqual(city.cleaned_data["dressy_outfits"], 2)

    def test_no_automatic_dressy_for_any_variant(self):
        self.assertFalse(any(d["dressy"] for d in VARIANT_DEFAULTS.values()))
        self.assertFalse(CapsuleV3Form().fields["dressy"].initial)

    def test_business_scope_marker_and_reform_note(self):
        data = self.valid()
        params = form_params(data)
        self.assertEqual(params["business_scope"], BUSINESS_SCOPE)
        self.assertEqual(reform_initial(params)[1], None)                     # нова ділова капсула - без примітки
        city = CapsuleV3Form(form_data())
        self.assertTrue(city.is_valid(), city.errors)
        self.assertNotIn("business_scope", form_params(city.cleaned_data))
        old = {k: v for k, v in params.items() if k != "business_scope"}
        old.update({"dressy": True, "dressy_event": "dining", "dressy_outfits": 1})
        initial, note = reform_initial(old)                                    # стара ділова (робота + прогулянка)
        self.assertEqual(note, BUSINESS_REFORM_NOTE)
        self.assertFalse(initial["dressy"])
        self.assertEqual(reform_initial({**old, "travel_variant": "city"})[1], None)

    def test_dresscode_labels(self):
        form = CapsuleV3Form()
        labels = dict(form.fields["work_formality"].choices)
        self.assertEqual(labels["2"], "Напівформальний (smart casual)")
        self.assertEqual(self.valid(work_formality="3")["work_formality"], 3)   # значення ті самі (1, 2, 3)


class BusinessScenarioTests(SimpleTestCase):
    """Сценарії S3 і S3W: додаткові ситуації задаються лише в сценаріях експериментів, не у формі."""

    def scenarios(self):
        return {s["id"]: s for s in json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]}

    def spec(self, sc):
        from dataclasses import replace
        from .engine.requirements import Condition
        from .engine.universal import Occasion
        data = scenario_form(sc)
        spec = spec_from_form(data, (Condition("manual", 10, 18, "autumn", label="10…18 °C"),))
        extra = tuple(Occasion(e) for e in data["extra_occasions"])
        return replace(spec, occasions=spec.occasions + extra) if extra else spec

    def test_s3_keeps_previous_formulation_in_experiment_code_only(self):
        by = self.scenarios()
        self.assertEqual(by["S3"]["extra_occasions"], ["walk"])
        self.assertNotIn("extra_occasions", by["S3"]["form"])
        self.assertEqual(by["S3W"]["form"], by["S3"]["form"])
        self.assertNotIn("extra_occasions", by["S3W"])
        # S3: ситуації [робота, прогулянка] у тому самому порядку, без формальності
        self.assertEqual([(o.event, o.venue, o.formality) for o in self.spec(by["S3"]).occasions],
                         [("work", None, None), ("walk", None, None)])
        self.assertEqual([o.event for o in self.spec(by["S3W"]).occasions], ["work"])
        # інші сценарії додаткових ситуацій не мають
        self.assertEqual([k for k, s in by.items() if s.get("extra_occasions")], ["S3"])
        self.assertEqual(list(by)[:5], ["S1", "S1L", "S2", "S3", "S3W"])

    def test_extra_occasions_validated(self):
        sc = dict(self.scenarios()["S3"], extra_occasions="walk")
        with self.assertRaises(ExperimentError):
            scenario_form(sc)

    def test_form_has_no_hidden_business_mode(self):
        form = CapsuleV3Form()
        self.assertNotIn("business_walk", form.fields)
        self.assertNotIn("extra_occasions", form.fields)
        src = (Path(settings.BASE_DIR) / "capsules" / "forms_v3.py").read_text(encoding="utf-8")
        self.assertNotIn("extra_occasions", src)
        self.assertNotIn("business_walk", src)


class BusinessPageTests(TestCase):
    """Сторінка конструктора й збережена ділова капсула старої постановки."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="biz@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        self.client.force_login(self.user)

    def test_builder_texts(self):
        html = self.client.get(reverse("capsules:builder")).content.decode()
        for text in ("Лише робочі образи",
                     'data-dresscode-for="business">Який дрескод для роботи?',
                     'data-dresscode-for="study">Який дрескод для роботи чи навчання?',
                     'data-dresscode-for="business">За замовчуванням – напівформальний.',
                     "<div data-hide-business>",
                     "Особливі події тут не додаються",
                     "Формальний (діловий стиль)"):
            self.assertIn(text, html, text)
        self.assertNotIn('name="dressy" checked', html)                    # «Місто» - без автоматичних подій

    def test_old_business_capsule_unchanged_and_reform_explained(self):
        items = make_items(self.profile)
        draft = make_draft(items)
        draft["params"].update({"travel_variant": "business", "dressy": True, "dressy_event": "dining",
                                "dressy_outfits": 1, "work_event": "work", "work_formality": None})
        draft["params"]["result_key"] = ratings.draft_key(draft)
        session = self.client.session
        token = put_draft(session, draft)
        session.save()
        self.client.post(reverse("capsules:rating_save"), {"token": token, "overall": "4"},
                         HTTP_X_REQUESTED_WITH="fetch")
        self.client.post(reverse("capsules:save"), {"token": token, "title": "Стара ділова", "mode": "new"})
        cap = Capsule.objects.get(profile=self.profile)
        params_before = json.dumps(cap.params, sort_keys=True)
        page = self.client.get(cap.get_absolute_url())                      # показ зі знімка: без змін
        self.assertContains(page, "Прогулянка")
        self.assertContains(page, 'id="crate-overall-4" value="4" checked')  # оцінка лишилася з капсулою
        reform = self.client.get(reverse("capsules:builder") + f"?from={cap.pk}")
        self.assertContains(reform, BUSINESS_REFORM_NOTE)
        self.assertFalse(reform.context["form"].initial["dressy"])
        cap.refresh_from_db()
        self.assertEqual(json.dumps(cap.params, sort_keys=True), params_before)


class BusinessScriptTests(SimpleTestCase):
    """Скрипт форми приховує особливі події й перемикає тексти дрескоду для ділової поїздки."""

    def test_sync_hides_dressy_and_switches_dresscode_texts(self):
        js = (Path(settings.BASE_DIR) / "capsules/static/capsules/capsules_v3.js").read_text(encoding="utf-8")
        sync = js[js.index("function sync()"):js.index("function applyDefaults()")]
        self.assertIn('var business = kind === "travel" && v === "business";', sync)
        self.assertIn('all("[data-hide-business]").forEach(function (el) { el.hidden = business; });', sync)
        self.assertIn('(el.dataset.dresscodeFor === "business") !== business', sync)
        self.assertNotIn("dressy.checked = false", js)            # вибір користувача для інших варіантів зберігається


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
class BusinessProblemTests(TestCase):
    """На справжній задачі: у ділової поїздки всі пари умов - робота, тож кожна вибрана основа придатна для роботи
    (у т. ч. за кількох погодних умов), і для кожної умови є робочий комплект."""

    def setUp(self):
        from outfits.tests import make_export  # noqa: F401 - наявність тестових даних як у tests_v3
        call_command("load_reference_data", stdout=io.StringIO())

    def test_all_contexts_are_work(self):
        from .engine.requirements import Condition
        from .engine.universal import UniversalProblem
        user = User.objects.create_user(email="biz-real@example.net", password="S3cure-pass-123")
        form = CapsuleV3Form(business(weather_mode="manual", manual_conditions=json.dumps(
            [{"t_min": 0, "t_max": 6}, {"t_min": 16, "t_max": 22}])))
        self.assertTrue(form.is_valid(), form.errors)
        conds = (Condition("manual", 0, 6, "autumn", label="0…6 °C"),
                 Condition("manual", 16, 22, "autumn", label="16…22 °C"))
        problem = UniversalProblem(user.profile, spec_from_form(form.cleaned_data, conds))
        self.assertEqual({n.event for n in problem.needs}, {"work"})
        self.assertEqual([g.kind for g in problem.groups], ["weather", "weather"])
