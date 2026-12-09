"""Оцінювання збереженої капсули засобами ШІ. client.evaluate підмінено, запитів до Gemini немає.

Перевіряється: вміст запиту (без назви, міста, дат, оцінки користувача; вимоги з позначками виконання, кількість
образів і комплектів, речі з характеристиками, комплекти з ролями), колаж для понад 9 речей і речі без фото,
порядок «спершу власна оцінка», згода, успішна оцінка з копією балів користувача на момент запиту, повторний показ
без запиту, некоректна відповідь і невідомий результат (капсула й оцінка користувача не змінюються), повтор лише
з підтвердженням, денний ліміт, невизначені бали, новий ключ після зміни складу, доступ лише власника, блок на
сторінці капсули, статистика без змішування оцінок.
"""
import io
import json
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from capsules.models import CapsuleRating
from capsules.ratings import capsule_key

from . import capsule_eval, client
from .models import STATUS_DONE, STATUS_FAILED, STATUS_UNKNOWN, CapsuleAIEvaluation
from .tests_capsule_viz import make_capsule, make_item

TMP_MEDIA_CE = tempfile.mkdtemp(prefix="capeval-test-media-")
User = get_user_model()


def answer(**over):
    data = {n: {"score": 5, "reason": f"Пояснення {n}."} for n in capsule_eval.ORDER}
    data["overall"] = {"score": 4, "reason": "Загалом добре."}
    data["summary"] = "Капсула виконує вимоги й компактна."
    data["remarks"] = ["Джинси (сині) входять в усі комплекти."]
    data.update(over)
    return client.EvalResult(json.dumps(data, ensure_ascii=False), 2100, 400)


@override_settings(MEDIA_ROOT=TMP_MEDIA_CE, GEMINI_API_KEY="test-key-not-real", GENAI_CAPSULE_EVAL_DAILY_LIMIT=3)
class CapsuleEvalTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA_CE, ignore_errors=True)

    def setUp(self):
        from wardrobe.models import Subcategory
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="capeval@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="capeval-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        subs = list(Subcategory.objects.order_by("pk")[:5])
        self.t1, self.t2, self.b1, self.s1, self.o1 = [
            make_item(self.profile, s, (40 * k + 20, 90, 120)) for k, s in enumerate(subs)]
        self.cap = make_capsule(self.profile, [
            [[(self.t1, "top"), (self.b1, "bottom"), (self.s1, "shoes")],
             [(self.t1, "top"), (self.b1, "bottom"), (self.s1, "shoes"), (self.o1, "outer")]],
            [[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]],
        ], title="Секретна поїздка до Львова")
        self.cap.location_name = "Львів"
        params = dict(self.cap.params)
        params["result"] = dict(params["result"], requirements=[
            {"label": "Різних образів", "kind": "total", "required": 2, "achieved": 2},
            {"label": "Прогулянка, справи по місту", "kind": "occasion", "required": 1, "achieved": 1}],
            fully_covered=True, kind_label="Подорож: місто")
        self.cap.params = params
        self.cap.save()
        patcher = mock.patch.object(client, "evaluate", return_value=answer())
        self.api = patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.user)

    def rate(self, overall=3, **scores):
        return CapsuleRating.objects.create(
            profile=self.profile, result_key=capsule_key(self.cap), capsule=self.cap, kind="travel",
            weather_mode="season", outfits_requested=2, items_count=4, accessories_count=0, outfits_count=2,
            kits_count=3, coverage=2, total_needs=2, overall=overall, **scores)

    def post(self, **data):
        return self.client.post(reverse("outfit_genai:capsule_evaluate", args=[self.cap.pk]), data)

    # ---------------------------------------------------------------- вхідні дані
    def test_prompt_contains_task_facts_and_no_personal_data(self):
        self.rate(overall=2)
        prep = capsule_eval.prepare(self.profile, self.cap)
        text = prep.prompt
        self.assertNotIn("Секретна", text)
        self.assertNotIn("Львів", text)
        self.assertIn("Різних образів: потрібно 2, забезпечено 2 - виконано", text)
        self.assertIn("Різних образів (основ): 2; повних комплектів: 3", text)
        self.assertIn("Речей одягу й взуття: 5", text)
        self.assertIn("Комплект 1.2:", text)
        self.assertIn(self.t1.subcategory.category.name, text)
        self.assertNotIn("Загальна оцінка", text)                               # оцінки користувача немає
        self.assertNotIn("2 з 5", text)
        self.assertNotIn("Секретна", capsule_eval.SYSTEM)
        snap = json.dumps(prep.snapshot, ensure_ascii=False)
        self.assertNotIn("Львів", snap)
        self.assertIn("fingerprint", snap)                                       # відбиток колажу, без самих фото
        self.assertEqual(len(prep.snapshot["items"]), 5)

    def test_collage_more_than_nine_items_and_missing_photo(self):
        photos = [Image.new("RGB", (60, 80), (20 * k, 100, 100)) for k in range(11)] + [None]
        sheet = capsule_eval.build_collage(photos)
        self.assertEqual(sheet.size, (4 * capsule_eval.CELL, 3 * capsule_eval.CELL))
        self.assertEqual(capsule_eval.build_collage(photos).tobytes(), sheet.tobytes())     # детермінований

    # ---------------------------------------------------------------- порядок, згода, успіх, кеш
    def test_requires_own_rating_then_consent(self):
        with self.assertRaisesMessage(Exception, "Спершу збережіть власну оцінку"):
            capsule_eval.request(self.profile, self.cap, consent=True)
        self.rate()
        with self.assertRaisesMessage(Exception, "Підтвердьте передачу фото"):
            capsule_eval.request(self.profile, self.cap, consent=False)
        self.api.assert_not_called()
        self.assertFalse(CapsuleAIEvaluation.objects.exists())

    def test_success_snapshot_of_user_scores_and_no_repeat(self):
        rating = self.rate(overall=3, weather_fit=4, compactness=2)
        row, called = capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertTrue(called)
        self.assertEqual(self.api.call_count, 1)
        kwargs = self.api.call_args.kwargs
        self.assertEqual(kwargs["system"], capsule_eval.SYSTEM)
        self.assertNotIn("3 з 5", kwargs["prompt"])
        row.refresh_from_db()
        self.assertEqual((row.status, row.overall, row.weather_fit), (STATUS_DONE, 4, 5))
        self.assertEqual((row.user_overall, row.user_weather_fit, row.user_compactness, row.user_purpose_fit),
                         (3, 4, 2, None))
        self.assertEqual(row.result_key, capsule_key(self.cap))
        self.assertEqual(row.remarks, ["Джинси (сині) входять в усі комплекти."])
        rating.overall = 5                                                       # користувач змінює оцінку пізніше
        rating.save()
        row2, called = capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertFalse(called)
        self.assertEqual(self.api.call_count, 1)                                 # повторний показ - без запиту
        row2.refresh_from_db()
        self.assertEqual(row2.user_overall, 3)                                   # пара не спотворюється
        rating.refresh_from_db()
        self.assertEqual(rating.overall, 5)                                      # оцінку користувача не змінено

    def test_uncertain_scores_allowed(self):
        self.rate()
        self.api.return_value = answer(weather_fit={"score": None, "reason": "Температуру не задано."})
        row, _ = capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertIsNone(row.weather_fit)
        self.assertEqual(row.reasons["weather_fit"], "Температуру не задано.")

    # ---------------------------------------------------------------- помилки
    def test_invalid_answers_fail_without_changes(self):
        rating = self.rate()
        for bad in (answer(overall={"score": 7, "reason": "x"}), answer(remarks=["a", "b", "c", "d"]),
                    answer(summary=""), client.EvalResult("не json")):
            CapsuleAIEvaluation.objects.all().delete()
            self.api.return_value = bad
            with self.assertRaisesMessage(Exception, "Не вдалося отримати оцінку ШІ"):
                capsule_eval.request(self.profile, self.cap, consent=True)
            row = CapsuleAIEvaluation.objects.get()
            self.assertEqual((row.status, row.failures, row.overall), (STATUS_FAILED, 1, None))
        rating.refresh_from_db()
        self.assertEqual(rating.overall, 3)
        self.cap.refresh_from_db()
        self.assertTrue(self.cap.lines.exists())

    def test_unknown_result_retry_needs_confirmation_and_limit(self):
        self.rate()
        self.api.side_effect = client.GenaiUnknown("тайм-аут")
        with self.assertRaisesMessage(Exception, "Сервіс не відповів вчасно"):
            capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertEqual(CapsuleAIEvaluation.objects.get().status, STATUS_UNKNOWN)
        self.api.side_effect = None
        self.api.return_value = answer()
        with self.assertRaisesMessage(Exception, "Підтвердьте повторну спробу"):
            capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertEqual(self.api.call_count, 1)
        row, called = capsule_eval.request(self.profile, self.cap, consent=True, confirm_retry=True)
        self.assertTrue(called)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts, row.failures), (STATUS_DONE, 2, 1))
        # ліміт: 3 спроби на день (дві вже використано)
        self.api.side_effect = client.GenaiFailed("помилка")
        CapsuleAIEvaluation.objects.update(status=STATUS_FAILED)
        with self.assertRaises(Exception):
            capsule_eval.request(self.profile, self.cap, consent=True, confirm_retry=True)
        with self.assertRaisesMessage(Exception, "ліміту"):
            capsule_eval.request(self.profile, self.cap, consent=True, confirm_retry=True)

    def test_key_changes_with_composition_or_version(self):
        self.rate()
        a = capsule_eval.prepare(self.profile, self.cap).key
        self.assertEqual(a, capsule_eval.prepare(self.profile, self.cap).key)
        with mock.patch("outfit_genai.conf.CAPSULE_EVAL_PROMPT_VERSION", "c9"):
            self.assertNotEqual(a, capsule_eval.prepare(self.profile, self.cap).key)
        other = make_capsule(self.profile, [[[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]]])
        self.assertNotEqual(a, capsule_eval.prepare(self.profile, other).key)

    # ---------------------------------------------------------------- сторінка й доступ
    def test_page_block_and_view(self):
        url = reverse("capsules:detail", args=[self.cap.pk])
        page = self.client.get(url)
        self.assertContains(page, "Оцінка ШІ")
        self.assertContains(page, "спершу збережіть власну оцінку")
        self.assertNotContains(page, "Попросити ШІ оцінити капсулу")
        self.rate()
        page = self.client.get(url)
        self.assertContains(page, "Попросити ШІ оцінити капсулу")
        self.api.assert_not_called()                                             # відкриття сторінки - без запиту
        ev_url = reverse("outfit_genai:capsule_evaluate", args=[self.cap.pk])
        self.assertEqual(self.client.get(ev_url).status_code, 405)
        r = self.post()                                                          # без згоди
        self.assertEqual(r.status_code, 302)
        self.api.assert_not_called()
        r = self.client.post(ev_url, {"consent": "1"}, follow=True)
        self.assertContains(r, "Оцінку ШІ отримано")
        self.assertContains(r, "Загальна оцінка: 4 з 5")
        self.assertContains(r, "Капсула виконує вимоги")
        self.assertNotContains(r, "&quot;score&quot;")                          # без JSON
        self.assertEqual(self.api.call_count, 1)
        self.client.get(url)
        self.assertEqual(self.api.call_count, 1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(ev_url, {"consent": "1"}).status_code, 404)
        self.assertEqual(self.api.call_count, 1)

    @override_settings(GEMINI_API_KEY="")
    def test_disabled_without_key(self):
        self.rate()
        page = self.client.get(reverse("capsules:detail", args=[self.cap.pk]))
        self.assertNotContains(page, "Оцінка ШІ")
        self.assertEqual(self.post(consent="1").status_code, 404)
        self.api.assert_not_called()

    # ---------------------------------------------------------------- статистика
    def test_statistics_keep_scores_separate(self):
        self.rate(overall=2)
        capsule_eval.request(self.profile, self.cap, consent=True)
        other_cap = make_capsule(self.profile, [[[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]]])
        CapsuleRating.objects.create(
            profile=self.profile, result_key=capsule_key(other_cap), capsule=other_cap, kind="travel",
            weather_mode="season", outfits_requested=1, items_count=3, accessories_count=0, outfits_count=1,
            kits_count=1, coverage=1, total_needs=1, overall=4)
        self.api.side_effect = client.GenaiFailed("помилка")
        with self.assertRaises(Exception):
            capsule_eval.request(self.profile, other_cap, consent=True)
        s = capsule_eval.statistics(self.profile)
        self.assertEqual((s["ai_overall_mean"], s["ai_count"]), (4, 1))
        self.assertEqual((s["user_overall_mean"], s["user_count"]), (3, 2))     # 2 і 4 - лише оцінки користувача
        self.assertEqual((s["pairs"], s["pairs_ai_mean"], s["pairs_user_mean"]), (1, 4, 2))
        self.assertEqual((s["attempts"], s["failed_attempts"], s["successful"]), (2, 1, 1))


class CapsuleEvalFixesTests(CapsuleEvalTests):
    """Повторне використання лише за актуальним eval_key, відсутність точних дат у запиті, попередження про
    повторну спробу, інструкція c2 і версія інструкції в кеші й статистиці."""
    locals().update({name: None for name in dir(CapsuleEvalTests) if name.startswith("test_")})

    def test_photo_or_characteristic_change_needs_new_key(self):
        from django.core.files.base import ContentFile
        from .tests import png
        self.rate()
        capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertEqual(self.api.call_count, 1)
        capsule_eval.request(self.profile, self.cap, consent=True)                # ті самі дані - без запиту
        self.assertEqual(self.api.call_count, 1)
        self.assertFalse(capsule_eval.state(self.profile, self.cap)["outdated"])
        key_before = capsule_key(self.cap)
        self.t1.original_image.save("new-photo.png", ContentFile(png((250, 10, 10))), save=True)   # інше фото
        self.assertEqual(capsule_key(self.cap), key_before)                     # склад капсули той самий
        st = capsule_eval.state(self.profile, self.cap)
        self.assertTrue(st["outdated"])
        self.assertEqual(self.api.call_count, 1)                                 # стан сторінки - без запиту
        page = self.client.get(reverse("capsules:detail", args=[self.cap.pk]))
        self.assertContains(page, "Це попередня оцінка")
        self.assertContains(page, "Оцінити заново за актуальними даними")
        with self.assertRaisesMessage(Exception, "Підтвердьте передачу фото"):
            capsule_eval.request(self.profile, self.cap, consent=False)        # нові дані - знову згода
        capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertEqual(self.api.call_count, 2)
        self.assertFalse(capsule_eval.state(self.profile, self.cap)["outdated"])
        self.t2.formality_max = 3                                               # інша характеристика
        self.t2.save()
        self.assertTrue(capsule_eval.state(self.profile, self.cap)["outdated"])
        capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertEqual(self.api.call_count, 3)
        self.assertEqual(CapsuleAIEvaluation.objects.filter(status=STATUS_DONE).count(), 3)

    def test_no_exact_dates_in_request(self):
        params = dict(self.cap.params)
        result = dict(params["result"])
        result["requirements"] = [
            {"label": "Прохолодно вранці, тепло вдень: 3…14 °C, осінь (5 дн.: 18.11, 19.11, 20.11, 21.11, 22.11)",
             "kind": "weather", "required": 1, "achieved": 1},
            {"label": "Робота, навчання (18–22.11.2026)", "kind": "occasion", "required": 1, "achieved": 1}]
        result["outfits"] = [dict(o, variant_lines=[
            [{"who": "Робота, навчання; Ресторан, театр (21.11)", "weather": "усі дні (18–22.11) · від 3 до 14 °C"}]
            for _ in o["variant_lines"]]) for o in result["outfits"]]
        params["result"] = result
        self.cap.params = params
        from datetime import date
        self.cap.date_from, self.cap.date_to = date(2026, 11, 18), date(2026, 11, 22)
        self.cap.save()
        self.rate()
        prep = capsule_eval.prepare(self.profile, self.cap)
        self.assertFalse(capsule_eval.has_date(prep.prompt), prep.prompt)
        self.assertFalse(capsule_eval.has_date(json.dumps(prep.snapshot, ensure_ascii=False)))
        self.assertIn("Кількість днів: 5", prep.prompt)
        self.assertIn("3…14 °C, осінь (5 дн.)", prep.prompt)
        self.assertIn("Робота, навчання: потрібно 1", prep.prompt)
        self.assertIn("Для: Робота, навчання; Ресторан, театр · усі дні · від 3 до 14 °C", prep.prompt)
        capsule_eval.request(self.profile, self.cap, consent=True)
        sent = self.api.call_args.kwargs
        self.assertFalse(capsule_eval.has_date(sent["prompt"]))
        self.assertFalse(capsule_eval.has_date(sent["system"]))

    def test_retry_shows_new_paid_request_notice(self):
        self.rate()
        self.api.side_effect = client.GenaiFailed("помилка")
        with self.assertRaises(Exception):
            capsule_eval.request(self.profile, self.cap, consent=True)
        page = self.client.get(reverse("capsules:detail", args=[self.cap.pk]))
        self.assertContains(page, "Повторна спроба - це нове звернення до Google Gemini")
        self.assertContains(page, "використано 1 з 3")
        self.assertContains(page, 'name="retry" value="1"')
        self.assertContains(page, "Спробувати ще раз")
        self.assertEqual(self.api.call_count, 1)

    def test_instruction_c2_and_version_in_cache_and_statistics(self):
        self.assertIn("не вимагай придбання додаткового одягу", capsule_eval.SYSTEM)
        self.assertIn("можеш зазначити це як обмеження", capsule_eval.SYSTEM)
        self.assertIn("не забороняє незалежно оцінювати практичну придатність", capsule_eval.SYSTEM)
        self.assertNotIn("не вимагай речей, яких у ній немає", capsule_eval.SYSTEM)
        self.rate(overall=2)
        row, _ = capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertEqual(row.prompt_version, "c2")
        # стара оцінка c1 того самого результату: не показується як чинна й не входить до статистики
        old = CapsuleAIEvaluation.objects.create(
            profile=self.profile, capsule=self.cap, result_key=row.result_key, eval_key="c1-key", model=row.model,
            prompt_version="c1", status=STATUS_DONE, overall=1, requested_at=row.requested_at, attempts=1)
        CapsuleAIEvaluation.objects.filter(pk=old.pk).update(requested_at=row.requested_at + timedelta(minutes=1))
        self.assertEqual(capsule_eval.state(self.profile, self.cap)["row"].pk, row.pk)
        s = capsule_eval.statistics(self.profile)
        self.assertEqual((s["ai_count"], s["ai_overall_mean"], s["attempts"]), (1, 4, 1))


class CapsuleEvalUITests(CapsuleEvalTests):
    """Тестування інтерфейсу оцінювання капсул засобами ШІ.

        Перевіряються оновлення блоку без перезавантаження сторінки, порівняння зі збереженими
        балами користувача, відповідність оцінок результатам капсул та обмеження доступу.
        Виклики client.evaluate підмінено. Перегляд сторінок не повинен ініціювати оцінювання ШІ.
        """
    locals().update({name: None for name in dir(CapsuleEvalTests) if name.startswith("test_")})

    def block(self):
        return self.client.get(reverse("outfit_genai:capsule_eval_block", args=[self.cap.pk]))

    def save_own(self, **scores):
        data = {"capsule": str(self.cap.pk), **{k: str(v) for k, v in scores.items()}}
        return self.client.post(reverse("capsules:rating_save"), data, HTTP_X_REQUESTED_WITH="fetch")

    @staticmethod
    def table(html):
        import re
        out = {}
        for name, body in re.findall(r'data-cai-row="(\w+)">(.*?)</tr>', html, re.S):
            cells = re.findall(r"<td>(.*?)</td>", body, re.S)
            out[name] = tuple(re.sub(r"<[^>]+>", "", c).strip() for c in cells)
        return out

    def ratings_page(self):
        return self.client.get(reverse("capsules:rating_list")).content.decode()

    # 1, 3: після успішного AJAX-збереження блок оновлюється з сервера; Gemini не викликається
    def test_block_unlocks_after_ajax_save_without_gemini(self):
        detail = self.client.get(reverse("capsules:detail", args=[self.cap.pk]))
        block_url = reverse("outfit_genai:capsule_eval_block", args=[self.cap.pk])
        self.assertContains(detail, f'data-fragment-url="{block_url}"')
        before = self.block()
        self.assertContains(before, "data-cai-need-rating")
        self.assertNotContains(before, 'name="consent"')
        r = self.save_own(overall=4)
        self.assertEqual((r.status_code, r.json()["ok"]), (200, True))
        after = self.block()
        self.assertEqual(after["Cache-Control"], "no-store")
        self.assertNotContains(after, "data-cai-need-rating")
        self.assertContains(after, 'name="consent"')
        self.assertContains(after, "Попросити ШІ оцінити капсулу")
        self.assertContains(after, 'id="capsule-ai-eval"')
        self.assertEqual(self.client.post(block_url).status_code, 405)           # фрагмент - лише читання
        self.api.assert_not_called()
        self.assertFalse(CapsuleAIEvaluation.objects.exists())
        js = (settings_base() / "capsules/static/capsules/capsule_rating.js").read_text(encoding="utf-8")
        ok_check, refresh = js.index("if (!res.ok)"), js.index("return refreshAiBlock()")
        self.assertLess(ok_check, refresh)                                       # оновлення - лише після успіху
        self.assertNotIn("capsule/", js)                                         # адресу дає сервер; запиту ШІ немає
        self.assertNotIn("consent", js)

    # 2: невдале збереження не розблоковує блок
    def test_failed_save_keeps_block_locked(self):
        r = self.save_own(overall=7)
        self.assertEqual((r.status_code, r.json()["ok"]), (400, False))
        self.assertFalse(CapsuleRating.objects.exists())
        page = self.block()
        self.assertContains(page, "data-cai-need-rating")
        self.assertNotContains(page, 'name="consent"')
        self.client.force_login(self.other)                                      # чужа капсула - без фрагмента
        self.assertEqual(self.block().status_code, 404)
        self.api.assert_not_called()

    # 4, 5: таблиця показує бали на момент запиту; редагування оцінки не змінює порівняння й не запускає ШІ
    def test_table_uses_snapshot_and_edit_keeps_comparison(self):
        self.assertEqual(self.save_own(overall=3, weather_fit=4, compactness=2).status_code, 200)
        self.client.post(reverse("outfit_genai:capsule_evaluate", args=[self.cap.pk]), {"consent": "1"})
        self.assertEqual(self.api.call_count, 1)
        html = self.block().content.decode()
        rows = self.table(html)
        self.assertEqual(list(rows), ["overall", "weather_fit", "purpose_fit", "combinability", "compactness",
                                      "sufficiency"])
        self.assertEqual(rows["overall"], ("3 з 5", "4 з 5"))
        self.assertEqual(rows["weather_fit"], ("4 з 5", "5 з 5"))
        self.assertEqual(rows["purpose_fit"], ("не оцінено", "5 з 5"))         # порожнє - не 0
        self.assertEqual(rows["compactness"], ("2 з 5", "5 з 5"))
        for text in ("Оцінка ШІ (Google Gemini)", "Ваша оцінка на момент запиту", "Оцінки за критеріями",
                     "Детальні пояснення та зауваження", "Капсула виконує вимоги", "Пояснення compactness.",
                     "Джинси (сині) входять в усі комплекти.", "Загальна оцінка: 4 з 5"):
            self.assertIn(text, html)
        self.assertNotIn("0 з 5", html)
        self.assertNotIn("Пояснення compactness. 5", html)
        self.assertNotIn("Компактність:</strong> 5 з 5", html)                  # бали не повторюються в поясненнях
        self.assertNotIn('name="consent"', html)                                 # чинна оцінка - без повторного запиту
        # редагування на сторінці капсули (AJAX) і в «Оцінених капсулах»
        self.assertEqual(self.save_own(overall=5, weather_fit=1).status_code, 200)
        rating = CapsuleRating.objects.get()
        self.client.post(reverse("capsules:rating_edit", args=[rating.pk]), {"overall": "1", "compactness": "5"})
        html = self.block().content.decode()
        self.assertEqual(self.table(html)["overall"], ("3 з 5", "4 з 5"))
        self.assertEqual(self.table(html)["compactness"], ("2 з 5", "5 з 5"))
        self.assertIn("Після запиту ви змінили свою оцінку", html)
        self.assertEqual(self.table(self.ratings_page())["overall"], ("3 з 5", "4 з 5"))
        self.assertEqual(self.api.call_count, 1)
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual((row.user_overall, row.user_weather_fit, row.overall), (3, 4, 4))

    # 6, 8: «Оцінені капсули» - лише відповідні результати й власник; без запитів і без підготовки колажу
    def test_ratings_page_shows_only_matching_ai_evaluations(self):
        own = self.rate(overall=2)
        capsule_eval.request(self.profile, self.cap, consent=True)
        other_cap = make_capsule(self.profile, [[[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]]])
        CapsuleRating.objects.create(
            profile=self.profile, result_key=capsule_key(other_cap), capsule=other_cap, kind="travel",
            weather_mode="season", outfits_requested=1, items_count=3, accessories_count=0, outfits_count=1,
            kits_count=1, coverage=1, total_needs=1, overall=5)
        # чужий запис із тим самим ключем результату й запис для неоціненого результату - не показуються
        CapsuleAIEvaluation.objects.create(
            profile=self.other.profile, result_key=capsule_key(other_cap), eval_key="foreign", model=conf_model(), prompt_version="c2", status=STATUS_DONE, overall=1,
            summary="Чужа оцінка.", requested_at=CapsuleAIEvaluation.objects.get().requested_at, attempts=1)
        CapsuleAIEvaluation.objects.create(
            profile=self.profile, result_key="no-such-result", eval_key="orphan", model=conf_model(),
            prompt_version="c2", status=STATUS_DONE, overall=2, summary="Сторонній результат.",
            requested_at=CapsuleAIEvaluation.objects.first().requested_at, attempts=1)
        calls = self.api.call_count
        with mock.patch.object(capsule_eval, "prepare", side_effect=AssertionError("prepare")) as prep:
            html = self.ratings_page()
        prep.assert_not_called()
        self.assertEqual(self.api.call_count, calls)
        self.assertEqual(html.count("data-crate-ai>"), 1)
        self.assertEqual(html.count("data-crate-ai-overall"), 1)
        self.assertNotIn("Чужа оцінка.", html)
        self.assertNotIn("Сторонній результат.", html)
        article = html[html.index(f'id="crate-{own.pk}"'):]
        article = article[:article.index("</article>")]
        self.assertIn("data-crate-ai>", article)
        self.assertIn("загальна оцінка – 4 з 5", article)
        self.assertIn("Ваша оцінка:", article)
        self.assertIn("на момент запиту", article)
        self.assertEqual(self.table(article)["overall"], ("2 з 5", "4 з 5"))
        self.client.force_login(self.other)
        self.assertNotIn("data-crate-ai", self.ratings_page())                  # інший користувач - без оцінок ШІ

    # 7: невизначена, відсутня, невдала, попередня й несумісна оцінки не видаються за актуальну
    def test_missing_uncertain_failed_or_previous_not_shown_as_current(self):
        self.rate(overall=3)
        self.assertNotIn("data-crate-ai", self.ratings_page())                  # ШІ-оцінки ще немає
        self.assertNotIn("data-cai-table", self.block().content.decode())
        self.api.return_value = answer(overall={"score": None, "reason": "Бракує даних про погоду."})
        capsule_eval.request(self.profile, self.cap, consent=True)
        html = self.block().content.decode()
        self.assertIn("Загальна оцінка: не визначено", html)
        self.assertIn("даних недостатньо для загальної оцінки: Бракує даних про погоду.", html)
        self.assertEqual(self.table(html)["overall"], ("3 з 5", "не визначено"))
        self.assertNotIn("None", html)
        listing = self.ratings_page()
        self.assertIn("загальна оцінка – не визначено", listing)
        self.assertNotIn("None з 5", listing)
        # попередня: змінилося фото - на сторінці капсули позначка й кнопка, у списку - «на момент запиту» з посиланням
        from django.core.files.base import ContentFile
        from .tests import png
        self.t1.original_image.save("changed.png", ContentFile(png((10, 200, 10))), save=True)
        html = self.block().content.decode()
        self.assertIn("Це попередня оцінка", html)
        self.assertIn("Оцінити заново за актуальними даними", html)
        listing = self.ratings_page()
        self.assertIn("Оцінка стосується даних капсули на момент запиту", listing)
        self.assertIn(reverse("capsules:detail", args=[self.cap.pk]) + "#capsule-ai-eval", listing)
        # остання спроба для нових даних невдала: старий результат не показується як чинний ніде
        self.api.side_effect = client.GenaiFailed("помилка")
        with self.assertRaises(Exception):
            capsule_eval.request(self.profile, self.cap, consent=True)
        self.assertNotIn("data-crate-ai", self.ratings_page())
        html = self.block().content.decode()
        self.assertNotIn("data-cai-table", html)
        self.assertIn("Спробувати ще раз", html)
        # оцінка за несумісною версією інструкції не показується
        CapsuleAIEvaluation.objects.all().delete()
        CapsuleAIEvaluation.objects.create(
            profile=self.profile, capsule=self.cap, result_key=capsule_key(self.cap), eval_key="c1", model=conf_model(),
            prompt_version="c1", status=STATUS_DONE, overall=5, summary="Стара інструкція.",
            requested_at=timezone_now(), attempts=1)
        self.assertNotIn("Стара інструкція.", self.ratings_page())
        self.assertNotIn("Стара інструкція.", self.block().content.decode())

    # 8, 9: перегляд без запитів; редагування й видалення оцінок у списку працюють і не чіпають оцінку ШІ
    def test_list_edit_and_delete_still_work(self):
        self.rate(overall=3)
        capsule_eval.request(self.profile, self.cap, consent=True)
        calls = self.api.call_count
        for url in (reverse("capsules:detail", args=[self.cap.pk]), reverse("capsules:rating_list"),
                    reverse("outfit_genai:capsule_eval_block", args=[self.cap.pk])):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.api.call_count, calls)
        rating = CapsuleRating.objects.get()
        html = self.ratings_page()
        self.assertIn(reverse("capsules:rating_edit", args=[rating.pk]), html)
        self.assertIn(reverse("capsules:rating_delete", args=[rating.pk]), html)
        r = self.client.post(reverse("capsules:rating_edit", args=[rating.pk]), {"overall": "5"})
        self.assertRedirects(r, reverse("capsules:rating_list"))
        rating.refresh_from_db()
        self.assertEqual(rating.overall, 5)
        r = self.client.post(reverse("capsules:rating_delete", args=[rating.pk]))
        self.assertRedirects(r, reverse("capsules:rating_list"))
        self.assertFalse(CapsuleRating.objects.exists())
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual((row.status, row.overall, row.user_overall), (STATUS_DONE, 4, 3))
        self.assertTrue(self.cap.__class__.objects.filter(pk=self.cap.pk).exists())
        html = self.block().content.decode()
        self.assertIn("data-cai-need-rating", html)                              # без власної оцінки - не запит
        self.assertIn("data-cai-table", html)                                    # збережена оцінка ШІ не зникла
        self.assertEqual(self.api.call_count, calls)

    def test_disclaimer_preserves_capsule_and_user_rating(self):
        self.assertIn("не змінює ні капсулу, ні вашу оцінку", capsule_eval.DISCLAIMER)


def settings_base():
    from pathlib import Path
    from django.conf import settings
    return Path(settings.BASE_DIR)


def conf_model():
    from . import conf
    return conf.eval_model()


def timezone_now():
    from django.utils import timezone
    return timezone.now()
