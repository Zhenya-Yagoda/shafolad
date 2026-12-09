"""Допоміжна оцінка образу Gemini: усі тести без мережі й без витрат – звернення до API (client.evaluate) підмінено.

Перевіряються: незалежність запиту (без оцінки користувача, бала моделі C, добірки, позиції й дати), повна шкала,
знімні шари й умови, порядок «спершу власна оцінка», згода, ключ кешування за фактичними вхідними даними,
повтор лише з підтвердженням, окремий денний ліміт, порожній бал за браку даних, знімок оцінки користувача,
незмінність оцінки користувача, сторінка «Оцінки образів», статистика й CSV-експорт, вимкнення без ключа.
"""
import csv
import io
import json
import shutil
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from outfits.models import OutfitRating
from outfits.ratings import save_from_card, sign

from . import client, evaluation
from .models import (STATUS_DONE, STATUS_FAILED, STATUS_PENDING, STATUS_UNKNOWN, GeneratedOutfitEvaluation,
                     OutfitEvaluationComparison)
from .tests import Base, png

TMP_MEDIA = tempfile.mkdtemp(prefix="genai-eval-test-media-")


def answer(**override):
    data = {"look": {"score": 4, "reason": "Кольори 1 і 3 узгоджені."},
            "occasion_fit": {"score": 5, "reason": "Повсякденні речі для прогулянки."},
            "weather_fit": {"score": 3, "reason": "Пальто 4 доречне, але черевики менш придатні для дощу."},
            "overall": {"score": 4, "reason": "Можна вдягти, варто змінити взуття."}}
    data.update(override)
    return client.EvalResult(json.dumps(data, ensure_ascii=False), 2900, 450)


@override_settings(MEDIA_ROOT=TMP_MEDIA, GEMINI_API_KEY="test-key-not-real", GENAI_EVAL_DAILY_LIMIT=3)
class EvaluationTests(Base, TestCase):
    """Шкала й запит, порядок і згода, кешування, збої й ліміт, знімки балів, версії, сторінка й експорт."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.init()
        patcher = mock.patch.object(client, "evaluate", return_value=answer())
        self.api = patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.user)
        self.card = self.card_payload()

    def card_payload(self, **override):
        data = {"u": self.profile.pk, "day": "2026-11-20", "event": "walk", "venue_key": "indoor_commute",
                "formality": 1, "t_min": 2.0, "t_max": 8.0, "rain": True, "snow": False, "strategy": "C",
                "position": 1, "rank": 1, "logit": 1.234567,
                "items": [[i.pk, r] for i, r in zip(self.items, self.roles)], "removable": [self.items[3].pk]}
        data.update(override)
        return data

    def rate(self, payload=None, **scores):
        scores = scores or {"overall": "3", "weather_fit": "2", "occasion_fit": "4", "look": "5"}
        if payload is not None and payload.get("t_min") is None:
            scores.pop("weather_fit", None)
        rating, _ = save_from_card(self.profile, payload or self.card, scores)
        return rating

    def ask(self, payload=None, **extra):
        data = {"token": sign(payload or self.card), "consent": "1"}
        data.update(extra)
        return self.client.post(reverse("outfit_genai:eval_request"), data)

    def look_up(self, payload=None):
        return self.client.post(reverse("outfit_genai:eval_lookup"), {"token": sign(payload or self.card)}).json()

    # ---------------------------------------------------------------- шкала й запит
    def test_rubric_defines_all_five_levels_for_every_criterion(self):
        for name in evaluation.ORDER:
            self.assertEqual(sorted(evaluation.RUBRIC[name][1]), [1, 2, 3, 4, 5])
            for level in range(1, 6):
                self.assertIn(f"  {level} – {evaluation.RUBRIC[name][1][level]}", evaluation.SYSTEM)
        for phrase in ("score = null", "Недостатньо даних:", "тепловий комфорт", "знімний шар для дороги надворі",
                       "не еталон", "Не вважай жоден вид одягу чи взуття недоречним завжди",
                       "персональні позначки, а не загальні правила", "прямо назви це в поясненні",
                       "а не найсуворішому з місць"):
            self.assertIn(phrase, evaluation.SYSTEM)

    def test_prompt_is_independent_and_carries_items_layers_and_context(self):
        prep = evaluation.prepare(self.profile, self.card)
        text = prep.prompt
        self.assertIn("Подія: Прогулянка, справи по місту", text)
        self.assertIn("Місце: у приміщенні, з дорогою надворі", text)
        self.assertIn("Температура протягом дня: від 2 до 8 °C", text)
        self.assertIn("Опади: очікується дощ", text)
        self.assertIn("знімний шар для дороги надворі", text)
        self.assertIn("формальність: повсякденний - напівформальний (позначка користувача)", text)
        self.assertEqual(text.count("знімний шар для дороги надворі"), 1)
        self.assertEqual(len([l for l in text.splitlines() if l[:2] in ("1.", "2.", "3.", "4.")]), 4)
        for leaked in ("1.234567", "2026-11-20", "20.11.2026", "стратег", "добірк", "позиці", "оцінка користувача"):
            self.assertNotIn(leaked, text.lower())
        self.assertIn("weather_fit", prep.schema["required"])
        self.assertTrue(prep.collage_png.startswith(b"\x89PNG"))

    def test_without_temperature_no_weather_criterion_and_season_is_given(self):
        payload = self.card_payload(t_min=None, t_max=None, rain=None, snow=None)
        prep = evaluation.prepare(self.profile, payload)
        self.assertIn("Температура: не задано; сезон: осінь", prep.prompt)
        self.assertNotIn("відповідність погоді", prep.prompt)
        self.assertNotIn("weather_fit", prep.schema["properties"])
        self.rate(payload)
        self.assertTrue(self.ask(payload).json()["ok"])
        row = GeneratedOutfitEvaluation.objects.get()
        self.assertIsNone(row.weather_fit)                                     # навіть якщо модель її повернула
        self.assertNotIn("weather_fit", row.reasons)
        self.assertNotIn("weather_fit", [r["name"] for r in self.look_up(payload)["rows"]])

    # ---------------------------------------------------------------- порядок, згода, збереження
    def test_own_rating_first_and_consent_before_any_api_call(self):
        r = self.ask()
        self.assertEqual(r.status_code, 400)
        self.assertIn("власну оцінку", r.json()["message"])
        self.assertFalse(self.look_up()["rated"])
        self.rate()
        r = self.ask(consent="")
        self.assertEqual(r.status_code, 400)
        self.api.assert_not_called()
        self.assertFalse(GeneratedOutfitEvaluation.objects.exists())

    def test_result_saved_with_user_snapshot_and_user_rating_unchanged(self):
        rating = self.rate()
        before = {n: getattr(rating, n) for n in evaluation.EVAL_CRITERIA}
        res = self.ask().json()
        self.assertTrue(res["ok"] and res["called"])
        kwargs = self.api.call_args.kwargs
        self.assertEqual((kwargs["model"], kwargs["thinking_level"], kwargs["media_resolution"]),
                         ("gemini-3.1-flash-lite", "low", "high"))
        self.assertEqual(kwargs["system"], evaluation.SYSTEM)
        row = GeneratedOutfitEvaluation.objects.get()
        self.assertEqual((row.status, row.overall, row.weather_fit, row.occasion_fit, row.look),
                         (STATUS_DONE, 4, 3, 5, 4))
        self.assertEqual((row.input_tokens, row.output_tokens, row.attempts, row.prompt_version), (2900, 450, 1, "e3"))
        self.assertTrue(any(i["removable"] for i in row.items))
        self.assertEqual(row.context["venue"], "у приміщенні, з дорогою надворі")
        cmp = OutfitEvaluationComparison.objects.get()
        self.assertEqual((cmp.user_overall, cmp.user_weather_fit, cmp.user_occasion_fit, cmp.user_look), (3, 2, 4, 5))
        rating.refresh_from_db()
        self.assertEqual({n: getattr(rating, n) for n in evaluation.EVAL_CRITERIA}, before)
        rows = {r["name"]: r for r in res["rows"]}
        self.assertEqual((rows["overall"]["user"], rows["overall"]["ai"]), (3, 4))
        self.assertIn("взуття", rows["overall"]["reason"])
        # подальше редагування власної оцінки не змінює пару
        save_from_card(self.profile, self.card, {"overall": "5"})
        cmp.refresh_from_db()
        self.assertEqual(cmp.user_overall, 3)
        again = self.ask().json()                                              # пара вже є - без нового запиту
        self.assertFalse(again["called"])
        self.assertEqual(self.api.call_count, 1)
        page = self.client.get(reverse("outfits:rating_list"))
        self.assertContains(page, "Порівняння з оцінками ШІ")
        self.assertContains(page, "Оцінка ШІ (Google Gemini)")
        for gone in ("Середня різниця", "Різниця до 1", ">Збіг<"):         # лише для адміністративної аналітики
            self.assertNotContains(page, gone)
        self.assertContains(page, "для порівняння використано оцінку на момент запиту")
        stats = page.context["ai_stats"]
        overall = next(c for c in stats["criteria"] if c["name"] == "overall")
        self.assertEqual((overall["n"], overall["user_avg"], overall["ai_avg"], overall["mae"], overall["exact"],
                          overall["within1"]), (1, 3, 4, 1, 0, 1))

    # ---------------------------------------------------------------- кешування
    def test_same_inputs_reuse_answer_other_conditions_make_new_request(self):
        self.rate()
        self.ask()
        other_block = self.card_payload(strategy="P", position=3, rank=4, logit=-0.5, day="2026-11-21")
        self.rate(other_block)                                                 # інша добірка, позиція, дата
        res = self.ask(other_block, consent="").json()                         # нічого не передається - згода не потрібна
        self.assertTrue(res["ok"])
        self.assertFalse(res["called"])
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(OutfitEvaluationComparison.objects.count(), 2)
        self.assertEqual(GeneratedOutfitEvaluation.objects.count(), 1)
        warmer = self.card_payload(t_min=12.0, t_max=18.0)
        self.rate(warmer)
        self.assertEqual(self.look_up(warmer)["state"], "none")
        self.assertTrue(self.ask(warmer).json()["called"])
        self.assertEqual(self.api.call_count, 2)

    def test_key_follows_photo_and_characteristics(self):
        key = evaluation.prepare(self.profile, self.card).key
        self.assertEqual(evaluation.prepare(self.profile, dict(self.card, items=list(reversed(self.card["items"]))))
                         .key, key)                                            # порядок у картці не важливий
        item = self.items[0]
        item.warmth = 3
        item.save()
        k2 = evaluation.prepare(self.profile, self.card).key
        self.assertNotEqual(k2, key)
        item.original_image.save("new.png", ContentFile(png((10, 200, 10))), save=True)
        self.assertNotEqual(evaluation.prepare(self.profile, self.card).key, k2)
        self.assertNotEqual(evaluation.prepare(self.profile, self.card_payload(removable=[])).key, key)

    # ---------------------------------------------------------------- збої, повтор, ліміт
    def test_failure_unknown_and_invalid_answer_need_confirmed_retry(self):
        self.rate()
        cases = ((client.GenaiFailed("HTTP 403 PERMISSION_DENIED"), STATUS_FAILED, "403"),
                 (client.GenaiUnknown("ReadTimeout"), STATUS_UNKNOWN, "ReadTimeout"),
                 (client.EvalResult("не json", 100, 5), STATUS_FAILED, "JSON"),
                 (answer(overall={"score": 6, "reason": "x"}), STATUS_FAILED, "Некоректний бал"))
        for outcome, state, technical in cases:
            GeneratedOutfitEvaluation.objects.all().delete()
            self.api.reset_mock()
            if isinstance(outcome, Exception):
                self.api.side_effect, self.api.return_value = outcome, None
            else:
                self.api.side_effect, self.api.return_value = None, outcome
            r = self.ask()
            self.assertEqual((r.status_code, r.json()["state"]), (409, state))
            self.assertNotIn(technical, r.json()["message"])
            row = GeneratedOutfitEvaluation.objects.get()
            self.assertIn(technical, row.error)
            self.assertFalse(OutfitEvaluationComparison.objects.exists())
            self.api.side_effect, self.api.return_value = None, answer()
            again = self.ask()                                                 # без підтвердження - не надсилаємо
            self.assertEqual(again.status_code, 409)
            self.assertEqual(self.api.call_count, 1)
            ok = self.ask(confirm_retry="1").json()
            self.assertTrue(ok["ok"] and ok["called"])
            self.assertEqual(GeneratedOutfitEvaluation.objects.get().attempts, 2)
            OutfitEvaluationComparison.objects.all().delete()

    def test_pair_from_previous_rules_is_hidden_until_replaced_by_new_request(self):
        rating = self.rate()
        self.ask()
        old = OutfitEvaluationComparison.objects.get()
        GeneratedOutfitEvaluation.objects.update(prompt_version="e1", eval_key="0" * 64)   # запис непорівнянної версії
        self.assertEqual(self.look_up()["state"], "none")                     # стару пару не показуємо
        page = self.client.get(reverse("outfits:rating_list"))
        self.assertIsNone(page.context["ai_stats"])
        self.assertNotContains(page, "Оцінка ШІ (Google Gemini)")
        save_from_card(self.profile, self.card, {"overall": "5"})
        self.assertEqual(self.ask(consent="").status_code, 400)                # новий запит - лише зі згодою
        res = self.ask().json()
        self.assertTrue(res["ok"] and res["called"])
        cmp = OutfitEvaluationComparison.objects.get()
        self.assertEqual(cmp.pk, old.pk)                                       # та сама пара, нова оцінка ШІ
        self.assertEqual(cmp.evaluation.prompt_version, "e3")
        self.assertEqual(cmp.user_overall, 5)                                  # знімок на момент нового запиту
        self.assertEqual(GeneratedOutfitEvaluation.objects.count(), 2)        # стара відповідь лишається в базі
        rating.refresh_from_db()
        self.assertEqual(rating.overall, 5)
        self.assertEqual(self.api.call_count, 2)

    def test_explanations_without_collage_numbers_and_compatible_pairs_kept(self):
        self.assertIn("за назвою з переліку", evaluation.SYSTEM)
        self.assertNotIn("за номером або назвою", evaluation.SYSTEM)
        cases = {"Блуза (1), джинсів (2) та аксесуарів (3, 4) гармонійні.": "Блуза, джинсів та аксесуарів гармонійні.",
                 "Кросівки (4) повсякденні.": "Кросівки повсякденні.",
                 "Температура 18–25 °C (у приміщенні).": "Температура 18–25 °C (у приміщенні).",
                 "Без номерів.": "Без номерів."}
        for raw, shown in cases.items():
            self.assertEqual(evaluation.strip_numbers(raw), shown)
        self.api.return_value = answer(look={"score": 4, "reason": "Піджак (2) і джинси (3) поєднуються."})
        self.rate()
        self.ask()
        GeneratedOutfitEvaluation.objects.update(prompt_version="e2", eval_key="1" * 64)   # пара порівнянної версії e2
        info = self.look_up()
        self.assertEqual(info["state"], "done")                               # порівнянна версія - лишається
        look = next(r for r in info["rows"] if r["name"] == "look")
        self.assertEqual(look["reason"], "Піджак і джинси поєднуються.")
        self.assertIn("(2)", GeneratedOutfitEvaluation.objects.get().reasons["look"])      # у базі - без змін
        self.assertEqual(evaluation.statistics(self.profile)["total"], 1)
        self.assertFalse(self.ask().json()["called"])                          # нового платного запиту немає
        self.api.assert_called_once()

    def test_stale_pending_becomes_unknown(self):
        self.rate()
        key = evaluation.prepare(self.profile, self.card).key
        GeneratedOutfitEvaluation.objects.create(profile=self.profile, eval_key=key, model="m", prompt_version="e1",
                                                 status=STATUS_PENDING, requested_at=timezone.now())
        self.assertEqual(self.ask().json()["state"], STATUS_PENDING)
        GeneratedOutfitEvaluation.objects.update(requested_at=timezone.now() - timedelta(minutes=10))
        self.assertEqual(self.look_up()["state"], STATUS_UNKNOWN)
        self.api.assert_not_called()

    def test_separate_daily_limit_counts_real_attempts(self):
        from .models import GeneratedOutfitImage
        GeneratedOutfitImage.objects.create(profile=self.profile, cache_key="x", model="m", prompt_version="v2",
                                            status=STATUS_DONE, requested_at=timezone.now(),
                                            last_attempt_on=timezone.localdate(), attempts_on_day=9)
        self.api.side_effect = client.GenaiFailed("помилка")
        self.rate()
        self.ask()                                                             # спроба 1
        self.ask(confirm_retry="1")                                            # спроба 2
        self.api.side_effect = None
        p2 = self.card_payload(t_min=10.0, t_max=15.0)
        self.rate(p2)
        self.assertTrue(self.ask(p2).json()["ok"])                             # спроба 3 (зображення не враховано)
        p3 = self.card_payload(t_min=20.0, t_max=25.0)
        self.rate(p3)
        r = self.ask(p3)
        self.assertEqual(r.status_code, 400)
        self.assertIn("ліміту", r.json()["message"])
        self.assertEqual(self.api.call_count, 3)
        self.assertEqual(evaluation.used_today(self.profile), 3)

    def test_insufficient_data_gives_empty_scores_not_invented_ones(self):
        self.api.return_value = answer(
            overall={"score": None, "reason": "Недостатньо даних: фото речей 2 і 3 нечіткі."},
            look={"score": None, "reason": "Недостатньо даних: не видно кольорів."})
        self.rate()
        res = self.ask().json()
        self.assertFalse(res["assessable"])
        row = GeneratedOutfitEvaluation.objects.get()
        self.assertIsNone(row.overall)
        self.assertEqual(row.occasion_fit, 5)
        stats = evaluation.statistics(self.profile)
        self.assertEqual(stats["not_assessable"], 1)
        self.assertEqual(next(c for c in stats["criteria"] if c["name"] == "overall")["n"], 0)

    # ---------------------------------------------------------------- інтерфейс і експорт
    def test_dialog_section_and_lookup_states(self):
        from django.template.loader import render_to_string
        html = render_to_string("outfits/_rating_dialog.html", {"genai_enabled": True})
        self.assertIn("data-ai-eval", html)
        self.assertIn("Google Gemini", html)
        self.assertIn("не еталонна", html)
        self.assertIn("evaluation.js", html)
        self.assertNotIn("data-ai-eval", render_to_string("outfits/_rating_dialog.html", {"genai_enabled": False}))
        self.assertFalse(self.look_up()["rated"])
        self.rate()
        self.assertEqual(self.look_up()["state"], "none")
        self.ask()
        info = self.look_up()
        self.assertEqual(info["state"], "done")
        self.assertEqual([r["name"] for r in info["rows"]], ["overall", "weather_fit", "occasion_fit", "look"])
        self.api.assert_called_once()

    def test_rating_deletion_removes_pair_but_keeps_cached_answer(self):
        rating = self.rate()
        self.ask()
        rating.delete()
        self.assertFalse(OutfitEvaluationComparison.objects.exists())
        self.assertEqual(GeneratedOutfitEvaluation.objects.count(), 1)
        self.rate()
        self.assertEqual(self.look_up()["state"], "cached")
        self.assertFalse(self.ask(consent="").json()["called"])
        self.api.assert_called_once()

    def test_export_csv(self):
        self.rate()
        self.ask()
        out = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
        out.close()
        self.addCleanup(lambda: __import__("os").remove(out.name))
        call_command("export_ai_evaluations", email=self.user.email, output=out.name, stdout=io.StringIO())
        with open(out.name, encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh, delimiter=";"))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["user_overall"], row["ai_overall"], row["model_c_logit"], row["strategy"]),
                         ("3", "4", "1.234567", "C"))
        self.assertIn("знімний", row["items"])


@override_settings(MEDIA_ROOT=TMP_MEDIA, GEMINI_API_KEY="")
class EvaluationDisabledTests(Base, TestCase):
    """Без GEMINI_API_KEY оцінювання вимкнене й до API не звертається."""

    def setUp(self):
        self.init()
        self.client.force_login(self.user)

    def test_without_key_no_section_and_no_requests(self):
        with mock.patch.object(client, "evaluate") as api:
            r = self.client.post(reverse("outfit_genai:eval_request"), {"token": self.token, "consent": "1"})
            self.assertEqual(r.status_code, 404)
            self.assertEqual(self.client.post(reverse("outfit_genai:eval_lookup"), {"token": self.token}).status_code, 404)
            page = self.client.get(reverse("outfits:rating_list"))
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "Порівняння з оцінками ШІ")
            api.assert_not_called()


try:
    from google.genai import errors as genai_errors
except ImportError:
    genai_errors = None


@unittest.skipUnless(genai_errors, "google-genai не встановлено (pip install -r requirements-genai.txt)")
class EvalClientTests(TestCase):
    """client.evaluate з підміненим google.genai.Client: JSON-схема, параметри, токени роздумів, помилки."""

    def call(self, behaviour):
        fake = mock.MagicMock()
        fake.return_value.models.generate_content.side_effect = behaviour
        with mock.patch("google.genai.Client", fake):
            result = client.evaluate(api_key="k", model="gemini-3.1-flash-lite", collage_png=b"png", system="s",
                                     prompt="p", schema=evaluation.schema(True), thinking_level="low",
                                     media_resolution="high", timeout_s=60)
        self.assertEqual(fake.call_args.kwargs["http_options"].retry_options.attempts, 1)
        return result, fake.return_value.models.generate_content.call_args

    def test_json_answer_with_thinking_tokens(self):
        response = mock.MagicMock(text='{"overall": {"score": 4, "reason": "ok"}}')
        response.usage_metadata.prompt_token_count = 3000
        response.usage_metadata.candidates_token_count = 200
        response.usage_metadata.thoughts_token_count = 300
        result, call = self.call(lambda **kw: response)
        self.assertEqual((result.input_tokens, result.output_tokens), (3000, 500))
        config = call.kwargs["config"]
        self.assertEqual(config.response_mime_type, "application/json")
        self.assertEqual(config.response_json_schema, evaluation.schema(True))
        self.assertEqual(config.system_instruction, "s")
        self.assertEqual(str(config.thinking_config.thinking_level).lower().split(".")[-1], "low")
        self.assertIn("HIGH", str(config.media_resolution))
        self.assertIsNone(getattr(config, "response_modalities", None))

    def test_errors(self):
        with self.assertRaises(client.GenaiFailed):
            self.call(lambda **kw: mock.MagicMock(text=""))
        with self.assertRaises(client.GenaiFailed):
            self.call(genai_errors.ClientError(429, {"error": {"message": "quota"}}))
        with self.assertRaises(client.GenaiUnknown):
            self.call(TimeoutError("timeout"))
