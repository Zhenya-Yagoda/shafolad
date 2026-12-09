"""Тести автоматизованого оцифрування.

- Обчислення кольору (CIELAB, k-середніх, зіставлення з палітрою) і оцінки підкатегорій (усереднення описів,
  softmax, порогове правило) перевіряються на справжніх обчисленнях з відомими вхідними даними.
- У тестах повного шляху аналізу моделі U²-Net і FashionCLIP ПІДМІНЕНО: ці тести перевіряють тимчасові файли,
  збереження предмета, приватність і обробку помилок, а не якість моделей.
- RealU2NetTests і RealFashionClipTests запускають справжні моделі лише за змінної середовища RUN_MODEL_TESTS=1
  (потрібні встановлені бібліотеки й завантажені ваги).
"""
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageDraw

from .digitization import color, service, subcategory
from .digitization.errors import DigitizationUnavailable
from .models import Category, Color, Item, Subcategory

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="wardrobe-digit-media-")


def jpeg_upload(size=(300, 400), rgb=(30, 70, 160)):
    """Однотонне JPEG-фото як завантажений файл форми."""
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, "JPEG")
    return SimpleUploadedFile("photo.jpg", buf.getvalue(), content_type="image/jpeg")


def get_closed(client, url):
    """Потокову відповідь (FileResponse) потрібно прочитати до кінця: так тестовий
    клієнт Django закриває файл, не закриваючи з'єднання з тестовою БД."""
    response = client.get(url)
    if response.streaming:
        b"".join(response.streaming_content)
    return response.status_code, response.get("Content-Type")


def fake_cutout(image):
    """Підміна U²-Net: синій прямокутник на прозорому фоні."""
    out = Image.new("RGBA", image.size, (255, 0, 0, 0))
    d = ImageDraw.Draw(out)
    w, h = image.size
    d.rectangle([w * 0.25, h * 0.2, w * 0.75, h * 0.8], fill=(3, 67, 223, 255))  # еталон «Синій»
    return out


class ColorMathTests(unittest.TestCase):
    """Перетворення sRGB -> CIELAB і визначення основного кольору за маскою на синтетичних зображеннях."""

    def test_srgb_to_lab_matches_reference_values(self):
        # Довідкові координати CIELAB (D65) для чистого червоного й білого кольорів.
        L, a, b = color.srgb_to_lab(np.array([255, 0, 0]))
        self.assertAlmostEqual(L, 53.24, places=1)
        self.assertAlmostEqual(a, 80.09, places=1)
        self.assertAlmostEqual(b, 67.20, places=1)
        L, a, b = color.srgb_to_lab(np.array([255, 255, 255]))
        self.assertAlmostEqual(L, 100.0, places=2)
        self.assertAlmostEqual(a, 0.0, places=2)

    def test_dominant_color_ignores_transparent_background(self):
        img = Image.new("RGBA", (200, 200), (230, 0, 0, 0))   # прозорий червоний фон
        d = ImageDraw.Draw(img)
        d.rectangle([40, 40, 160, 160], fill=(20, 60, 200, 255))  # синій предмет
        d.rectangle([40, 40, 60, 60], fill=(255, 255, 255, 255))  # невелика біла деталь
        # Червоний фон прозорий і не повинен вплинути на результат; біла деталь потрапляє в менший кластер.
        palette = [(1, color.hex_to_lab("#e50000")), (2, color.hex_to_lab("#0343df")),
                   (3, color.hex_to_lab("#ffffff"))]
        result = color.dominant_color(img, palette, clusters=3)
        self.assertTrue(result.reliable)
        self.assertEqual(result.ranked_color_ids[0], 2)

    def test_too_small_mask_is_not_reliable(self):
        img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        ImageDraw.Draw(img).rectangle([0, 0, 5, 5], fill=(20, 60, 200, 255))     # 36 пікселів - менше за 400
        result = color.dominant_color(img, [(1, (50.0, 0.0, 0.0))])
        self.assertFalse(result.reliable)

    def test_semi_transparent_pixels_are_ignored(self):
        img = Image.new("RGBA", (100, 100), (255, 255, 255, 120))  # напівпрозорий білий: 120 < порога 200
        ImageDraw.Draw(img).rectangle([20, 20, 80, 80], fill=(10, 10, 10, 255))
        palette = [(1, color.hex_to_lab("#000000")), (2, color.hex_to_lab("#ffffff"))]
        self.assertEqual(color.dominant_color(img, palette).ranked_color_ids[0], 1)


class SubcategoryScoringTests(unittest.TestCase):
    """Обчислення оцінок підкатегорій на відомих векторах, без моделі FashionCLIP."""

    def test_prompts_split_and_empty_ignored(self):
        self.assertEqual(subcategory.split_prompts(" a photo of a shirt | | a shirt "),
                         ["a photo of a shirt", "a shirt"])
        self.assertEqual(subcategory.split_prompts(""), [])

    def test_multiple_prompts_are_averaged_and_normalized(self):
        # Описи (1, 0) і (0, 1) усереднюються в (0,5; 0,5) і нормуються до (√0,5; √0,5);
        # єдиний опис (2, 0) нормується до (1, 0).
        m = subcategory.subcategory_matrix([np.array([[1.0, 0.0], [0.0, 1.0]]), np.array([[2.0, 0.0]])])
        np.testing.assert_allclose(np.linalg.norm(m, axis=1), [1.0, 1.0])
        np.testing.assert_allclose(m[0], [np.sqrt(0.5), np.sqrt(0.5)])

    def test_scores_are_softmax_of_scaled_cosine(self):
        m = subcategory.subcategory_matrix([np.array([[1.0, 0.0]]), np.array([[0.0, 1.0]])])
        # Вектор фото збігається за напрямком з першою підкатегорією; з κ = 100 її оцінка майже 1.
        p = subcategory.scores(np.array([3.0, 0.0]), m, logit_scale=100.0)
        self.assertAlmostEqual(float(p.sum()), 1.0)
        self.assertGreater(p[0], 0.99)

    def test_threshold_rule(self):
        # 0,7 ≥ 0,6 - підкатегорія пропонується; 0,4 < 0,6 - не пропонується. Три варіанти показуються в обох випадках.
        sure = subcategory.decide([10, 20, 30, 40], np.array([0.7, 0.2, 0.05, 0.05]), 0.6)
        self.assertEqual((sure.suggested_id, sure.ranked_ids), (10, [10, 20, 30]))
        unsure = subcategory.decide([10, 20, 30, 40], np.array([0.4, 0.3, 0.2, 0.1]), 0.6)
        self.assertIsNone(unsure.suggested_id)
        self.assertEqual(unsure.ranked_ids, [10, 20, 30])


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class AnalysisFlowTests(TestCase):
    """Повний шлях аналізу через HTTP з підміненими моделями.

    Перевіряються тимчасові файли аналізу, збереження предмета з фото без фону або з початковим фото, доступ лише
    власника до файлів і обробка недоступних моделей та неочікуваних помилок. Підміна U²-Net повертає синій
    прямокутник на прозорому фоні, тому очікуваний колір - «Синій».
    """

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("load_color_lab_reference", stdout=io.StringIO())
        top = Category.objects.get(name="Верх")
        self.shirt = Subcategory.objects.create(name="Тест-сорочка", category=top, clip_prompts="a photo of a shirt")
        self.tee = Subcategory.objects.create(name="Тест-футболка", category=top,
                                              clip_prompts="a photo of a t-shirt|a tee")
        self.owner = User.objects.create_user(email="o@example.com", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="x@example.com", password="S3cure-pass-123")
        self.blue = Color.objects.get(name="Синій")
        patcher_bg = mock.patch("wardrobe.digitization.background.remove_background", side_effect=fake_cutout)
        # Підміна FashionCLIP явно пропонує тестову футболку (у довіднику можуть бути й справжні підкатегорії).
        patcher_clip = mock.patch(
            "wardrobe.digitization.subcategory.classify",
            side_effect=lambda image, cands: subcategory.SubcategoryResult(
                self.tee.pk, [self.tee.pk, self.shirt.pk], True, ""))
        self.mock_bg = patcher_bg.start()
        self.mock_clip = patcher_clip.start()
        self.addCleanup(mock.patch.stopall)

    def analyze(self, user=None):
        self.client.force_login(user or self.owner)
        return self.client.post(reverse("wardrobe:item_analyze"), {"original_image": jpeg_upload()})

    def form_data(self, token, **extra):
        data = {"analysis_token": token, "subcategory": self.tee.pk, "color": self.blue.pk,
                "season_summer": "on", "formality_min": 1, "formality_max": 1, "warmth": 1, "cost": ""}
        data.update(extra)
        return data

    def test_analysis_returns_suggestions_without_creating_item(self):
        res = self.analyze().json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["background"]["status"], "ok")
        self.assertEqual(res["subcategory"]["suggested_id"], self.tee.pk)
        self.assertEqual(res["color"]["suggested_id"], self.blue.pk)
        self.assertEqual(Item.objects.count(), 0)
        folder = Path(TMP_MEDIA) / "analysis" / str(self.owner.pk) / res["token"]
        self.assertTrue((folder / "original.jpg").exists())
        self.assertTrue((folder / "processed.png").exists())
        # FashionCLIP отримує лише підкатегорії з описами
        cands = self.mock_clip.call_args[0][1]
        cand_ids = [c[0] for c in cands]
        self.assertIn(self.shirt.pk, cand_ids)
        self.assertIn(self.tee.pk, cand_ids)
        self.assertTrue(all(prompts for _, prompts in cands))

    def test_temporary_images_are_private(self):
        # Власник отримує файл (200), інший користувач - 404 (існування файлу не розкривається),
        # гість - переадресацію на сторінку входу (302).
        token = self.analyze().json()["token"]
        url = reverse("wardrobe:analysis_image", args=[token, "processed"])
        self.assertEqual(get_closed(self.client, url)[0], 200)
        self.client.force_login(self.other)
        self.assertEqual(get_closed(self.client, url)[0], 404)
        self.client.logout()
        self.assertEqual(get_closed(self.client, url)[0], 302)

    def test_save_with_processed_image_and_privacy(self):
        token = self.analyze().json()["token"]
        response = self.client.post(reverse("wardrobe:item_create"), self.form_data(token, use_processed="on"))
        item = Item.objects.get()
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        self.assertTrue(item.original_image.name.startswith(f"items/{self.owner.pk}/"))
        self.assertTrue(item.processed_image.name.startswith(f"items/{self.owner.pk}/nobg/"))
        self.assertFalse((Path(TMP_MEDIA) / "analysis" / str(self.owner.pk) / token).exists())
        photo = reverse("wardrobe:item_photo", args=[item.pk])
        self.assertEqual(get_closed(self.client, photo), (200, "image/png"))
        self.assertEqual(get_closed(self.client, photo + "?v=original"), (200, "image/jpeg"))
        self.client.force_login(self.other)
        self.assertEqual(get_closed(self.client, photo + "?v=processed")[0], 404)

    def test_user_can_keep_original_and_change_suggestions(self):
        token = self.analyze().json()["token"]
        self.client.post(reverse("wardrobe:item_create"), self.form_data(token, subcategory=self.shirt.pk))
        item = Item.objects.get()
        self.assertFalse(item.processed_image)
        self.assertEqual(item.subcategory, self.shirt)  # користувач змінив пропозицію моделі

    def test_token_of_another_profile_is_rejected(self):
        # Токен аналізу іншого користувача: форма повертається з помилкою, предмет не створюється.
        token = self.analyze(self.other).json()["token"]
        self.client.force_login(self.owner)
        response = self.client.post(reverse("wardrobe:item_create"), self.form_data(token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Item.objects.count(), 0)

    def test_models_unavailable_still_allows_manual_entry(self):
        # Обидві моделі недоступні: аналіз повідомляє про це, а предмет зберігається з початковим фото,
        # навіть якщо форма просить використати фото без фону.
        self.mock_bg.side_effect = DigitizationUnavailable("Модель видалення фону ще не завантажена.")
        self.mock_clip.side_effect = DigitizationUnavailable("FashionCLIP недоступна.")
        res = self.analyze().json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["background"]["status"], "unavailable")
        self.assertEqual(res["subcategory"]["status"], "unavailable")
        self.assertEqual(res["color"]["status"], "unavailable")
        self.assertNotIn("processed_url", res)
        response = self.client.post(reverse("wardrobe:item_create"), self.form_data(res["token"], use_processed="on"))
        item = Item.objects.get()
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        self.assertFalse(item.processed_image)

    def test_unexpected_error_returns_message(self):
        # Неочікувана помилка аналізу: відповідь 500 з порадою заповнити характеристики вручну.
        with mock.patch("wardrobe.digitization.service.analyze", side_effect=RuntimeError("boom")):
            response = self.analyze()
        self.assertEqual(response.status_code, 500)
        self.assertIn("вручну", response.json()["message"])

    def test_invalid_file_is_rejected_by_analysis(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("wardrobe:item_analyze"), {
            "original_image": SimpleUploadedFile("x.jpg", b"not an image", content_type="image/jpeg")})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_delete_removes_both_images(self):
        token = self.analyze().json()["token"]
        self.client.post(reverse("wardrobe:item_create"), self.form_data(token, use_processed="on"))
        item = Item.objects.get()
        paths = [Path(item.original_image.path), Path(item.processed_image.path)]
        # Файли видаляються після підтвердження транзакції, тому відкладені дії виконуються явно.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("wardrobe:item_delete", args=[item.pk]))
        self.assertFalse(any(p.exists() for p in paths))

    def test_cleanup_removes_old_analysis(self):
        token = self.analyze().json()["token"]
        # max_age=-1: усі папки аналізу вважаються застарілими.
        self.assertGreaterEqual(service.cleanup_expired(max_age=-1), 1)
        self.assertIsNone(service.find_file(self.owner.pk, token, "original"))


class ColorMetricTests(unittest.TestCase):
    """Порівняння метрик cie76 і ciede2000 на кольорі, де вони дають різний результат."""

    def test_metrics_differ_on_desaturated_blue(self):
        """Фіксує відомий ефект: cie76 з насиченими еталонами відносить приглушений синій не до синього."""
        palette = [(1, color.hex_to_lab("#0343df")), (2, color.hex_to_lab("#7e1e9c")),
                   (3, color.hex_to_lab("#929591"))]
        img = Image.new("RGBA", (100, 100), (30, 70, 160, 255))
        self.assertNotEqual(color.dominant_color(img, palette, metric="cie76").ranked_color_ids[0], 1)
        self.assertEqual(color.dominant_color(img, palette, metric="ciede2000").ranked_color_ids[0], 1)


class ColorReferenceLoadingTests(TestCase):
    """Завантаження еталонних координат CIELAB і їх збереження після повторного завантаження довідників."""

    def test_lab_reference_is_loaded_and_not_erased_by_empty_csv(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("load_color_lab_reference", stdout=io.StringIO())
        self.assertEqual(Color.objects.filter(lab_l=None).count(), 0)
        call_command("load_reference_data", stdout=io.StringIO())  # colors.csv без координат
        self.assertAlmostEqual(Color.objects.get(name="Синій").lab_b, -82.46, places=2)


@unittest.skipUnless(os.environ.get("RUN_MODEL_TESTS") == "1", "Справжні моделі: RUN_MODEL_TESTS=1")
class RealU2NetTests(unittest.TestCase):
    """Запуск справжньої моделі U²-Net (без підміни)."""

    def test_real_background_removal_and_color(self):
        from .digitization import background
        img = Image.new("RGB", (600, 750), (214, 205, 190))
        ImageDraw.Draw(img).polygon([(150, 170), (250, 130), (350, 130), (450, 170), (530, 270), (460, 320),
                                     (430, 290), (430, 650), (170, 650), (170, 290), (140, 320), (70, 270)],
                                    fill=(30, 70, 160))
        out = background.remove_background(img)
        alpha = np.asarray(out)[..., 3]
        share = float((alpha >= color.ALPHA_MIN).mean())
        self.assertTrue(0.15 < share < 0.7, share)
        palette = [(i, color.hex_to_lab(h)) for i, h in [(1, "#0343df"), (2, "#e6daa6"), (3, "#929591")]]
        self.assertEqual(color.dominant_color(out, palette).ranked_color_ids[0], 1)  # синій


@unittest.skipUnless(os.environ.get("RUN_MODEL_TESTS") == "1", "Справжні моделі: RUN_MODEL_TESTS=1")
class RealFashionClipTests(unittest.TestCase):
    """Справжня класифікація підкатегорії моделлю FashionCLIP лише з локального кешу (без завантаження й підміни).

    Кандидати - усі підкатегорії reference_data/subcategories.csv з їхніми описами; зображення синтетичне. Вимог до
    точності розпізнавання одного зображення немає: перевіряється, що справжня модель працює і що результат
    classify узгоджений з компонентами конвеєра на справжніх векторах тієї самої моделі. classify сам викликає
    scores і decide, тож це перевірка узгодженості конвеєра, а не незалежна перевірка формул (формули перевіряє
    SubcategoryScoringTests на відомих векторах)."""

    TOL = 1e-5      # допуск для float32: сума ймовірностей і норми векторів

    def test_real_classification_pipeline(self):
        import csv

        import torch
        from django.conf import settings

        from .digitization import config
        with open(Path(settings.BASE_DIR) / "reference_data" / "subcategories.csv", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f, delimiter=";"))
        cands = [(n, subcategory.split_prompts(row["clip_prompts"])) for n, row in enumerate(rows, start=1)]
        cands = [(cid, prompts) for cid, prompts in cands if prompts]
        img = Image.new("RGB", (600, 750), (214, 205, 190))
        ImageDraw.Draw(img).polygon([(150, 170), (250, 130), (350, 130), (450, 170), (530, 270), (460, 320),
                                     (430, 290), (430, 650), (170, 650), (170, 290), (140, 320), (70, 270)],
                                    fill=(30, 70, 160))

        result = subcategory.classify(img, cands)
        ids = {cid for cid, _ in cands}
        self.assertEqual(len(result.ranked_ids), 3)
        self.assertEqual(len(set(result.ranked_ids)), 3)
        self.assertTrue(set(result.ranked_ids) <= ids)

        model, processor = subcategory.load_model()                  # той самий екземпляр з локального кешу
        with torch.inference_mode():
            text_ids, matrix = subcategory._text_matrix(model, processor, cands)
            inputs = processor(images=img, return_tensors="pt")
            image_emb = subcategory._as_array(model.get_image_features(**inputs), "image")[0]
            kappa = float(model.logit_scale.exp().item())
        self.assertEqual(matrix.shape[0], len(cands))
        np.testing.assert_allclose(np.linalg.norm(matrix, axis=1), 1.0, atol=self.TOL)   # ē_s нормовані
        p = subcategory.scores(image_emb, matrix, kappa)
        self.assertTrue(np.all(np.isfinite(p)) and np.all(p >= 0))
        self.assertAlmostEqual(float(p.sum()), 1.0, delta=self.TOL)

        expected = subcategory.decide(text_ids, p, config.fashionclip_threshold())
        top = np.sort(p)[::-1][:4]
        if np.all(np.diff(top) < -self.TOL):                         # порядок однозначний у межах похибки
            self.assertEqual(result.ranked_ids, expected.ranked_ids)
        else:
            self.assertEqual(set(result.ranked_ids), set(expected.ranked_ids))
        if abs(float(p.max()) - config.fashionclip_threshold()) > self.TOL:   # порогове правило η
            self.assertEqual(result.reliable, float(p.max()) >= config.fashionclip_threshold())
            self.assertEqual(result.suggested_id, result.ranked_ids[0] if result.reliable else None)

        again = subcategory.classify(img, cands)                     # повторний запуск дає той самий результат
        self.assertEqual((again.suggested_id, again.ranked_ids), (result.suggested_id, result.ranked_ids))
