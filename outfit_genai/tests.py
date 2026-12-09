"""Тестування генеративної візуалізації. Звернення до Gemini (client.generate) підмінено.

Перевіряються формування колажу й текстового запиту, ключ кешування, повторне використання
зображень, підтвердження генерації, блокування одночасних запитів, денний ліміт спроб,
оброблення помилок і невідомих результатів, обмеження доступу та недоступність генерації без ключа.
"""
import io
import shutil
import tempfile
import threading
import unittest
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from outfits.ratings import sign

from . import client, collage, prompt, services
from .models import STATUS_DONE, STATUS_FAILED, STATUS_PENDING, STATUS_UNKNOWN, GeneratedOutfitImage

TMP_MEDIA = tempfile.mkdtemp(prefix="genai-test-media-")


def png(color, size=(120, 160)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


FAKE = client.GenResult(png((200, 190, 180), (96, 128)), "image/png", 1300, 1290)


def make_items(profile, colors):
    from wardrobe.models import Color, Item, Subcategory
    subs = list(Subcategory.objects.order_by("pk")[:len(colors)])
    color = Color.objects.order_by("pk").first()
    items = []
    for k, rgb in enumerate(colors):
        item = Item(profile=profile, subcategory=subs[k], season_autumn=True, color=color,
                    formality_min=1, formality_max=2)
        item.original_image.save(f"g{k}.png", ContentFile(png(rgb)), save=False)
        item.save()
        items.append(item)
    return items


class Base:
    """Спільні речі з фото й підписані дані картки (використовуються й іншими тестовими модулями)."""

    roles = ["top", "bottom", "shoes", "outer"]

    def init(self):
        call_command("load_reference_data", stdout=io.StringIO())
        User = get_user_model()
        self.user = User.objects.create_user(email="genai@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="genai-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        self.items = make_items(self.profile, [(120, 60, 40), (90, 100, 120), (230, 220, 200), (70, 50, 50)])
        self.payload = {"u": self.profile.pk, "items": [[i.pk, r] for i, r in zip(self.items, self.roles)]}
        self.token = sign(self.payload)

    def token_for(self, items):
        return sign({"u": self.profile.pk, "items": items})


@override_settings(MEDIA_ROOT=TMP_MEDIA, GEMINI_API_KEY="test-key-not-real", GENAI_DAILY_LIMIT=3)
class GenaiTests(Base, TestCase):
    """Колаж, запит, ключ, кеш, згода, ліміт, помилки, галерея й доступ (client.generate підмінено)."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.init()
        patcher = mock.patch.object(client, "generate", return_value=FAKE)   # жодних реальних запитів
        self.api = patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.user)

    def gen(self, token=None, **extra):
        data = {"token": token or self.token, "consent": "1"}
        data.update(extra)
        return self.client.post(reverse("outfit_genai:generate"), data)

    def look(self, token=None):
        return self.client.post(reverse("outfit_genai:lookup"), {"token": token or self.token}).json()

    # ---------------------------------------------------------------- колаж і запит
    def test_prompt_orders_layers_inside_out_and_lists_all_items(self):
        ordered = prompt.order_items(list(zip(self.items, ["outer", "bottom", "accessory", "top"])))
        self.assertEqual([r for _, r in ordered], ["top", "outer", "bottom", "accessory"])
        text = prompt.build(ordered)
        for n, (item, _) in enumerate(ordered, 1):
            self.assertIn(f'{n}. "{item.subcategory.name}"', text)
        self.assertIn("from the inside out: 1 -> 2", text)
        self.assertIn("Do not add, remove or replace items", text)
        self.assertIn("mannequin", text)

    def test_prompt_v2_mannequin_and_accessory_placement(self):
        from wardrobe.models import Subcategory
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        extra = []
        for name in ("Сережки", "Сумка"):
            item = make_items(self.profile, [(150, 150, 150)])[0]
            item.subcategory = Subcategory.objects.get(name=name)
            item.save()
            extra.append((item, "accessory"))
        ordered = prompt.order_items(list(zip(self.items, self.roles)) + extra)
        text = prompt.build(ordered)
        self.assertIn("earrings, one on each earlobe at the sides of the head, never on the face", text)
        self.assertIn("bag, worn on the shoulder or across the body", text)
        self.assertIn("clearly shaped ears", text)
        self.assertIn("no stand, base or support pole", text)
        self.assertIn("arms hang naturally along the sides of the body", text)
        self.assertIn("seamless matte plastic", text)
        self.assertIn("leave it out instead of placing it elsewhere", text)        # є дрібна прикраса
        self.assertNotIn("dress-form", text)
        self.assertNotIn("female", text)
        self.assertNotIn("leave it out", prompt.build(prompt.order_items(list(zip(self.items, self.roles)))))
        self.assertEqual([i.subcategory.name for i in prompt.small_jewellery(ordered)], ["Сережки"])

    def test_collage_grid_and_content_hash(self):
        photos = [Image.new("RGB", (50, 80), c) for c in ("red", "green", "blue")]
        self.assertEqual(collage.build(photos).size, (2 * collage.CELL, 2 * collage.CELL))
        self.assertEqual(collage.build(photos * 2).size, (3 * collage.CELL, 2 * collage.CELL))
        self.assertEqual(collage.fingerprint(collage.build(photos)), collage.fingerprint(collage.build(photos)))
        with self.assertRaises(ValueError):
            collage.build(photos * 4)

    def test_cache_key_follows_photo_content_not_file_name(self):
        key = services.prepare(self.profile, self.payload).cache_key
        self.assertEqual(services.prepare(self.profile, self.payload).cache_key, key)
        item = self.items[0]
        name = item.original_image.name
        with item.original_image.storage.open(name, "wb") as fh:                 # те саме ім'я й розмір кадру
            fh.write(png((10, 200, 10)))
        self.assertNotEqual(services.prepare(self.profile, self.payload).cache_key, key)
        with override_settings(GENAI_MODEL="gemini-3.1-flash-image"):
            self.assertNotEqual(services.prepare(self.profile, self.payload).cache_key, key)
        current = services.prepare(self.profile, self.payload).cache_key
        with mock.patch.object(prompt, "MANNEQUIN_TYPE", "other-mannequin"):
            self.assertNotEqual(services.prepare(self.profile, self.payload).cache_key, current)

    def test_new_prompt_version_allows_new_generation_and_keeps_old_image(self):
        from . import conf
        with mock.patch.object(conf, "PROMPT_VERSION", "v1"):
            first = self.gen().json()
        self.assertTrue(first["created"])
        self.assertEqual(self.look()["state"], "none")                            # поточна версія - новий ключ
        second = self.gen().json()
        self.assertTrue(second["created"])
        self.assertEqual(self.api.call_count, 2)
        rows = GeneratedOutfitImage.objects.order_by("pk")
        self.assertEqual([r.prompt_version for r in rows], ["v1", conf.PROMPT_VERSION])
        self.assertEqual(self.client.get(first["image_url"]).status_code, 200)   # зображення v1 лишилося
        self.assertFalse(self.gen().json()["created"])                            # повторно - з кешу

    # ---------------------------------------------------------------- генерація й кеш
    def test_consent_required_before_any_api_call(self):
        r = self.client.post(reverse("outfit_genai:generate"), {"token": self.token})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.look()["state"], "none")
        self.api.assert_not_called()
        self.assertEqual(GeneratedOutfitImage.objects.count(), 0)

    def test_generate_store_and_serve_only_to_owner(self):
        r = self.gen().json()
        self.assertTrue(r["ok"] and r["created"])
        self.assertEqual(self.api.call_count, 1)
        kwargs = self.api.call_args.kwargs
        self.assertEqual(kwargs["model"], "gemini-3.1-flash-lite-image")
        self.assertEqual(kwargs["api_key"], "test-key-not-real")
        self.assertTrue(kwargs["collage_png"].startswith(b"\x89PNG"))
        row = GeneratedOutfitImage.objects.get()
        self.assertEqual((row.status, row.prompt_version, row.attempts, row.input_tokens, row.output_tokens),
                         (STATUS_DONE, "v3", 1, 1300, 1290))
        self.assertTrue(row.image.name.startswith(f"genai/{self.profile.pk}/"))
        img = self.client.get(r["image_url"])
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img["Content-Type"], "image/png")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(r["image_url"]).status_code, 404)

    def test_repeat_view_uses_cache_without_new_paid_call(self):
        self.gen()
        r = self.gen().json()
        self.assertTrue(r["ok"])
        self.assertFalse(r["created"])
        self.assertEqual(self.look()["state"], "done")
        reordered = self.token_for(list(reversed(self.payload["items"])))     # той самий образ - той самий ключ
        self.assertFalse(self.gen(reordered).json()["created"])
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)

    def test_pending_blocks_duplicate_request(self):
        key = services.prepare(self.profile, self.payload).cache_key
        GeneratedOutfitImage.objects.create(profile=self.profile, cache_key=key, model="m", prompt_version="v1",
                                            status=STATUS_PENDING, requested_at=timezone.now())
        r = self.gen()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["state"], STATUS_PENDING)
        self.api.assert_not_called()

    def test_failed_and_unknown_need_explicit_retry_confirmation(self):
        for exc, state in ((client.GenaiFailed("Немає доступу"), STATUS_FAILED),
                           (client.GenaiUnknown("тайм-аут"), STATUS_UNKNOWN),
                           (RuntimeError("обрив"), STATUS_UNKNOWN)):
            GeneratedOutfitImage.objects.all().delete()
            self.api.reset_mock()
            self.api.side_effect = exc
            r = self.gen()
            self.assertEqual((r.status_code, r.json()["state"]), (409, state))
            self.api.side_effect = None
            again = self.gen()                                                  # без підтвердження - не надсилаємо
            self.assertEqual((again.status_code, again.json()["state"]), (409, state))
            self.assertEqual(self.api.call_count, 1)
            ok = self.gen(confirm_retry="1").json()
            self.assertTrue(ok["ok"] and ok["created"])
            self.assertEqual(self.api.call_count, 2)
            self.assertEqual(GeneratedOutfitImage.objects.get().attempts, 2)

    def test_user_sees_friendly_error_and_technical_one_is_kept(self):
        self.api.side_effect = client.GenaiFailed("HTTP 403 PERMISSION_DENIED billing")
        r = self.gen().json()
        self.assertEqual(r["message"], services.USER_FAILED)
        self.assertNotIn("403", r["message"])
        self.assertIn("403", GeneratedOutfitImage.objects.get().error)
        self.assertNotIn("403", self.look().get("message", ""))
        GeneratedOutfitImage.objects.all().delete()
        self.api.side_effect = client.GenaiUnknown("ReadTimeout httpx")
        r = self.gen().json()
        self.assertEqual(r["message"], services.USER_UNKNOWN)
        self.assertIn("ReadTimeout", GeneratedOutfitImage.objects.get().error)

    def test_stale_pending_becomes_unknown(self):
        key = services.prepare(self.profile, self.payload).cache_key
        GeneratedOutfitImage.objects.create(profile=self.profile, cache_key=key, model="m", prompt_version="v1",
                                            status=STATUS_PENDING,
                                            requested_at=timezone.now() - timedelta(minutes=10))
        self.assertEqual(self.look()["state"], STATUS_UNKNOWN)
        self.assertEqual(self.gen().status_code, 409)
        self.api.assert_not_called()
        self.assertTrue(self.gen(confirm_retry="1").json()["ok"])

    def test_daily_limit_counts_real_attempts_including_retries(self):
        self.api.side_effect = client.GenaiFailed("помилка")
        self.gen()                                                              # спроба 1
        self.gen(confirm_retry="1")                                             # спроба 2 
        self.api.side_effect = None
        other = self.token_for(self.payload["items"][:3])
        self.assertTrue(self.gen(other).json()["ok"])                           # спроба 3
        third = self.token_for(self.payload["items"][:2])
        r = self.gen(third)
        self.assertEqual(r.status_code, 400)
        self.assertIn("ліміт", r.json()["message"])
        self.assertEqual(self.api.call_count, 3)
        self.assertFalse(self.gen(other).json()["created"])                     # кеш доступний і після ліміту
        self.assertEqual(services.used_today(self.profile), 3)
        GeneratedOutfitImage.objects.update(last_attempt_on=timezone.localdate() - timedelta(days=1))
        self.assertEqual(services.used_today(self.profile), 0)                  # нова доба
        self.assertTrue(self.gen(third).json()["ok"])

    # ---------------------------------------------------------------- «Мої ШІ-зображення»
    def test_composition_snapshot_saved_with_image(self):
        self.gen()
        row = GeneratedOutfitImage.objects.get()
        self.assertEqual(sorted(e["pk"] for e in row.items), sorted(i.pk for i in self.items))
        first = next(e for e in row.items if e["pk"] == self.items[0].pk)
        self.assertEqual(first["role"], "top")
        self.assertEqual(first["subcategory"], self.items[0].subcategory.name)

    def test_gallery_shows_only_own_done_images_and_marks_deleted_items(self):
        page = self.client.get(reverse("outfit_genai:gallery"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Мої ШІ-зображення")
        self.assertContains(page, "Gemini")
        self.gen()
        self.api.side_effect = client.GenaiFailed("помилка")
        self.gen(self.token_for(self.payload["items"][:2]))                    # невдала - у галерею не потрапляє
        self.api.side_effect = None
        gone = self.items[1].pk
        self.items[1].delete()
        page = self.client.get(reverse("outfit_genai:gallery"))
        self.assertEqual(len(page.context["rows"]), 1)
        self.assertContains(page, "річ видалено з гардероба", count=1)
        self.assertContains(page, reverse("wardrobe:item_detail", args=[self.items[0].pk]))
        self.assertNotContains(page, reverse("wardrobe:item_detail", args=[gone]))
        GeneratedOutfitImage.objects.update(items=[])                         # склад не записано
        self.assertContains(self.client.get(reverse("outfit_genai:gallery")), "Склад образу не збережено")
        self.client.force_login(self.other)
        self.assertEqual(len(self.client.get(reverse("outfit_genai:gallery")).context["rows"]), 0)

    def test_delete_only_by_post_and_owner_and_removes_file(self):
        import os
        self.gen()
        row = GeneratedOutfitImage.objects.get()
        path = row.image.path
        url = reverse("outfit_genai:delete", args=[row.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.user)
        r = self.client.post(url)
        self.assertRedirects(r, reverse("outfit_genai:gallery"))
        self.assertFalse(GeneratedOutfitImage.objects.exists())
        self.assertFalse(os.path.exists(path))
        self.api.assert_called_once()                                          # видалення не надсилає запитів

    def test_tokens_and_ownership(self):
        r = self.gen(self.token[:-3] + "abc")
        self.assertEqual(r.status_code, 400)
        foreign = sign({"u": self.other.profile.pk, "items": self.payload["items"]})
        self.assertEqual(self.gen(foreign).status_code, 400)
        self.client.force_login(self.other)
        self.assertEqual(self.gen().status_code, 400)
        self.api.assert_not_called()

    def test_deleted_item_and_row_cleanup(self):
        r = self.gen().json()
        row = GeneratedOutfitImage.objects.get()
        path = row.image.path
        self.items[1].delete()
        image = self.client.get(r["image_url"])
        self.assertEqual(image.status_code, 200)                               # готове зображення лишається
        with mock.patch("django.http.response.signals.request_finished.send"):
            image.close()
        self.assertEqual(self.gen().status_code, 400)                          # новий запит - ні
        self.user.delete()
        self.assertEqual(GeneratedOutfitImage.objects.count(), 0)
        import os
        self.assertFalse(os.path.exists(path))


@override_settings(MEDIA_ROOT=TMP_MEDIA, GEMINI_API_KEY="")
class DisabledTests(Base, TestCase):
    """Без GEMINI_API_KEY модуль вимкнений і до API не звертається."""

    def setUp(self):
        self.init()
        self.client.force_login(self.user)

    def test_without_key_module_is_off_and_never_calls_api(self):
        from . import conf
        self.assertFalse(conf.enabled())
        with mock.patch.object(client, "generate") as api:
            r = self.client.post(reverse("outfit_genai:generate"), {"token": self.token, "consent": "1"})
            self.assertEqual(r.status_code, 404)
            self.assertEqual(self.client.post(reverse("outfit_genai:lookup"), {"token": self.token}).status_code, 404)
            with self.assertRaises(services.GenaiError):
                services.generate(self.profile, self.payload, consent=True)
            api.assert_not_called()
        html = self.client.get(reverse("outfits:recommendations")).content.decode()
        self.assertNotIn("data-genai-open", html)
        self.assertNotIn("genai-dialog", html)


@override_settings(MEDIA_ROOT=TMP_MEDIA, GEMINI_API_KEY="test-key-not-real", GENAI_DAILY_LIMIT=10)
class ConcurrentGenerateTests(Base, TransactionTestCase):
    """Два справжні одночасні запити на той самий образ: лише один доходить до API, другий бачить «генерується»."""
    serialized_rollback = True

    def setUp(self):
        self.init()

    def test_double_click_sends_one_paid_request(self):
        from django.db import connection
        started, release = threading.Event(), threading.Event()
        calls = []

        def slow_api(**kwargs):
            calls.append(1)
            started.set()
            release.wait(10)
            return FAKE
        results, errors = [], []

        def worker():
            try:
                results.append(services.generate(self.profile, self.payload, consent=True))
            except services.GenaiError as exc:
                errors.append(exc)
            finally:
                connection.close()
        with mock.patch.object(client, "generate", side_effect=slow_api):
            first = threading.Thread(target=worker)
            first.start()
            self.assertTrue(started.wait(10))                                   # перший уже в API
            second = threading.Thread(target=worker)
            second.start()
            second.join(10)
            release.set()
            first.join(10)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 1)
        self.assertEqual([e.state for e in errors], [STATUS_PENDING])
        self.assertEqual(GeneratedOutfitImage.objects.get().status, STATUS_DONE)


try:
    from google.genai import errors as genai_errors
except ImportError:                                                             # бібліотеку ще не встановлено
    genai_errors = None


@unittest.skipUnless(genai_errors, "google-genai не встановлено (pip install -r requirements-genai.txt)")
class ClientClassificationTests(TestCase):
    """client.generate з підміненим google.genai.Client: розбір відповіді, класифікація помилок, без повторів."""

    def call(self, behaviour):
        fake = mock.MagicMock()
        fake.return_value.models.generate_content.side_effect = behaviour
        with mock.patch("google.genai.Client", fake):
            result = client.generate(api_key="k", model="m", collage_png=b"png", prompt="p", aspect_ratio="3:4",
                                     timeout_s=60)
        options = fake.call_args.kwargs["http_options"]
        self.assertEqual(options.retry_options.attempts, 1)                     # SDK сам не повторює
        self.assertEqual(options.timeout, 60000)
        return result

    def test_image_part_is_returned_with_usage(self):
        part = mock.MagicMock()
        part.inline_data.data, part.inline_data.mime_type = b"img", "image/png"
        response = mock.MagicMock()
        response.candidates = [mock.MagicMock(content=mock.MagicMock(parts=[part]))]
        response.usage_metadata.prompt_token_count, response.usage_metadata.candidates_token_count = 10, 20
        r = self.call(lambda **kw: response)
        self.assertEqual((r.image, r.input_tokens, r.output_tokens), (b"img", 10, 20))

    def test_errors_are_classified(self):
        empty = mock.MagicMock(candidates=[])
        with self.assertRaises(client.GenaiFailed):
            self.call(lambda **kw: empty)
        with self.assertRaises(client.GenaiFailed):
            self.call(genai_errors.ClientError(403, {"error": {"message": "billing"}}))
        with self.assertRaises(client.GenaiUnknown):
            self.call(TimeoutError("timeout"))
