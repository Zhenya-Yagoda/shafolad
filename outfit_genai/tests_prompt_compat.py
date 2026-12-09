"""Тестування сумісності версій текстових запитів v2 та v3.

Перевіряються незмінність тексту v2 та його SHA-256, відтворення ключів кешування,
повторне використання зображень v2 у візуалізації образів і капсул, оброблення незавершених
та невдалих запитів v3, коректність шаблону v3 та команди genai_prompt_compat.

Звернення до Gemini (client.generate) підмінено.
"""
import hashlib
import io
import shutil
import tempfile
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest import mock

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import client, conf, prompt, prompt_v2, services
from .models import STATUS_DONE, STATUS_FAILED, STATUS_PENDING, GeneratedOutfitImage
from .tests import FAKE, Base, png

TMP_MEDIA_PC = tempfile.mkdtemp(prefix="genai-compat-media-")

# Повний текст запиту v2, prompt.build до переходу на v3: незалежна фіксація.
V2_PLAIN = "Create one photorealistic full-length photo of an outfit on one full-body adult display mannequin with natural human proportions, made of smooth seamless matte plastic in a light warm tone; the head is smooth with no seams, hair, eyes, nose or mouth, and has clearly shaped ears; front view; it stands upright on its own feet directly on the floor, with no stand, base or support pole; both arms hang naturally along the sides of the body, hands and fingers visible, not in pockets. The whole mannequin from head to feet is visible, centered. Background: a plain warm-white wall, a light wooden floor with a white baseboard, soft even daylight; no other objects or people.\nThe reference image is a collage of the outfit items, each marked with a number. Dress the mannequin in exactly these items:\n1. \"Сорочка\" (білий) - top, the innermost upper layer.\n2. \"Кардиган\" (бежевий) - middle layer, worn over the top.\n3. \"Куртка\" (коричневий) - outer layer, worn open so the inner layers stay visible.\n4. \"Джинси\" (чорний) - bottom garment.\n5. \"Черевики\" (чорний) - shoes, on both feet.\nUpper-body layers from the inside out: 1 -> 2 -> 3.\nKeep each item's original colour, pattern, texture, shape and proportions. Do not add, remove or replace items, and put nothing on the face except glasses. The collage numbers are labels only: no numbers, text, logos or watermarks in the photo."
V2_PLAIN_SHA = "995c09a5fd118cd3bbc9d53f3fee73446d31940848d1d97d99ba62a93b67cc2b"
V2_ACC = "Create one photorealistic full-length photo of an outfit on one full-body adult display mannequin with natural human proportions, made of smooth seamless matte plastic in a light warm tone; the head is smooth with no seams, hair, eyes, nose or mouth, and has clearly shaped ears; front view; it stands upright on its own feet directly on the floor, with no stand, base or support pole; both arms hang naturally along the sides of the body, hands and fingers visible, not in pockets. The whole mannequin from head to feet is visible, centered. Background: a plain warm-white wall, a light wooden floor with a white baseboard, soft even daylight; no other objects or people.\nThe reference image is a collage of the outfit items, each marked with a number. Dress the mannequin in exactly these items:\n1. \"Сукня\" (colour as in the photo) - one-piece garment (dress or jumpsuit), the base layer.\n2. \"Туфлі\" (червоний) - shoes, on both feet.\n3. \"Окуляри\" (чорний) - glasses, worn on the face at eye level (the only item allowed on the face).\n4. \"Сережки\" (золотий) - earrings, one on each earlobe at the sides of the head, never on the face.\n5. \"Сумка\" (чорний) - bag, worn on the shoulder or across the body by its strap.\nIf a very small jewellery item cannot be shown naturally in its correct place, leave it out instead of placing it elsewhere.\nKeep each item's original colour, pattern, texture, shape and proportions. Do not add, remove or replace items, and put nothing on the face except glasses. The collage numbers are labels only: no numbers, text, logos or watermarks in the photo."
V2_ACC_SHA = "8e42341a9f9c5b721a0a3868dd7b84c028e0850736b32315249f04b96f7c3a4f"
GROUPS = {23: "eyewear", 24: "earrings", 25: "bag"}


def fake(pk, sub, color):
    return NS(pk=pk, subcategory=NS(name=sub), color=(NS(name=color) if color else None))


PLAIN = [(fake(11, "Сорочка", "Білий"), "top"), (fake(12, "Кардиган", "Бежевий"), "mid"),
         (fake(13, "Куртка", "Коричневий"), "outer"), (fake(14, "Джинси", "Чорний"), "bottom"),
         (fake(15, "Черевики", "Чорний"), "shoes")]
ACC = [(fake(21, "Сукня", None), "full_body"), (fake(22, "Туфлі", "Червоний"), "shoes"),
       (fake(23, "Окуляри", "Чорний"), "accessory"), (fake(24, "Сережки", "Золотий"), "accessory"),
       (fake(25, "Сумка", "Чорний"), "accessory")]


def group(item):
    return GROUPS.get(item.pk, "")


class PromptTextTests(SimpleTestCase):
    """Заморожений текст v2 (рядок і SHA-256) і текст v3 з реченням про обличчя."""

    def test_v2_frozen_text_exact(self):
        with mock.patch.object(prompt_v2, "accessory_group", group):
            for items, text, sha in ((PLAIN, V2_PLAIN, V2_PLAIN_SHA), (ACC, V2_ACC, V2_ACC_SHA)):
                built = prompt_v2.build(prompt_v2.order_items(items))
                self.assertEqual(built, text)
                self.assertEqual(hashlib.sha256(built.encode("utf-8")).hexdigest(), sha)
        self.assertEqual(prompt_v2.MANNEQUIN_TYPE, "neutral-plastic-v1")
        self.assertEqual((services.V2_COLLAGE_VERSION, services.V2_ASPECT_RATIO), ("grid-v1", "3:4"))

    def test_v3_mentions_glasses_only_with_eyewear(self):
        with mock.patch.object(prompt, "accessory_group", group):
            plain = prompt.build(prompt.order_items(PLAIN))
            acc = prompt.build(prompt.order_items(ACC))
        self.assertNotIn("glass", plain.lower())
        self.assertNotIn("eyewear", plain.lower())
        self.assertIn(prompt.FACE_BARE, plain)
        self.assertIn("glasses, worn on the face at eye level", acc)
        self.assertIn(prompt.FACE_WITH_EYEWEAR, acc)
        self.assertNotIn(prompt.FACE_BARE, acc)
        # решта тексту - як у v2: змінено лише фразу про обличчя
        self.assertEqual(plain, V2_PLAIN.replace("Do not add, remove or replace items, and put nothing on the face "
                                                 "except glasses.", "Do not add, remove or replace items. "
                                                 + prompt.FACE_BARE))
        self.assertEqual(acc, V2_ACC.replace("Do not add, remove or replace items, and put nothing on the face "
                                             "except glasses.", "Do not add, remove or replace items. "
                                             + prompt.FACE_WITH_EYEWEAR))
        self.assertEqual(conf.PROMPT_VERSION, "v3")
        self.assertEqual(conf.COMPATIBLE_PROMPT_VERSIONS, ("v2",))


@override_settings(MEDIA_ROOT=TMP_MEDIA_PC, GEMINI_API_KEY="test-key-not-real", GENAI_DAILY_LIMIT=3)
class CompatTests(Base, TestCase):
    """Перевірка відтворення ключів v2, повторного використання зображень, сумісності із записами v3,
        візуалізації капсул та команди genai_prompt_compat."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA_PC, ignore_errors=True)

    def setUp(self):
        self.init()
        patcher = mock.patch.object(client, "generate", return_value=FAKE)
        self.api = patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.user)

    def make_v2(self, prep=None):
        """Готовий запис v2, як його створив код до переходу: ключ v2 з тих самих речей і фото."""
        prep = prep or services.prepare(self.profile, self.payload)
        self.assertEqual(len(prep.legacy_keys), 1)
        row = GeneratedOutfitImage(profile=self.profile, cache_key=prep.legacy_keys[0], model=conf.model(),
                                   prompt_version="v2", status=STATUS_DONE, requested_at=timezone.now(),
                                   finished_at=timezone.now(), attempts=1, last_attempt_on=timezone.localdate()
                                   - timedelta(days=1), attempts_on_day=1,
                                   items=services.snapshot(prep.items))
        row.image.save(f"{row.cache_key}.png", ContentFile(png((1, 2, 3))), save=False)
        row.save()
        return row

    def frozen(self, row):
        row.refresh_from_db()
        return (row.cache_key, row.status, row.prompt_version, row.attempts, row.attempts_on_day, row.image.name,
                row.finished_at, row.items)

    def look(self):
        return self.client.post(reverse("outfit_genai:lookup"), {"token": self.token}).json()

    def gen(self, **extra):
        return self.client.post(reverse("outfit_genai:generate"), {"token": self.token, "consent": "1", **extra})

    def test_v2_key_reproduced_and_differs_from_v3(self):
        prep = services.prepare(self.profile, self.payload)
        self.assertNotEqual(prep.cache_key, prep.legacy_keys[0])
        with mock.patch.object(conf, "PROMPT_VERSION", "v2"), \
                mock.patch.object(prompt, "build", prompt_v2.build):          # як рахував код v2
            old = services.prepare(self.profile, self.payload).cache_key
        self.assertEqual(old, prep.legacy_keys[0])

    def test_daily_outfits_show_v2_without_request_limit_or_new_row(self):
        row = self.make_v2()
        before = self.frozen(row)
        used = services.used_today(self.profile)
        info = self.look()
        self.assertEqual(info["state"], STATUS_DONE)
        self.assertEqual(info["image_url"], reverse("outfit_genai:image", args=[row.pk]))
        r = self.gen().json()
        self.assertTrue(r["ok"])
        self.assertFalse(r["created"])
        self.assertEqual(r["image_url"], info["image_url"])
        self.api.assert_not_called()
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)
        self.assertEqual(services.used_today(self.profile), used)
        self.assertEqual(self.frozen(row), before)
        image = self.client.get(info["image_url"])
        self.assertEqual(image.status_code, 200)
        with mock.patch("django.http.response.signals.request_finished.send"):
            image.close()                                     

    def test_pending_or_failed_v3_with_ready_v2(self):
        prep = services.prepare(self.profile, self.payload)
        v2 = self.make_v2(prep)
        before = self.frozen(v2)
        for status in (STATUS_PENDING, STATUS_FAILED):
            GeneratedOutfitImage.objects.filter(cache_key=prep.cache_key).delete()
            v3 = GeneratedOutfitImage.objects.create(profile=self.profile, cache_key=prep.cache_key, model=conf.model(),
                                                     prompt_version="v3", status=status, requested_at=timezone.now(),
                                                     attempts=1, last_attempt_on=timezone.localdate(),
                                                     attempts_on_day=1)
            v3_before = self.frozen(v3)
            self.assertEqual(services.lookup(self.profile, prep), v2)           # готове v2 має перевагу
            self.assertEqual(self.look()["state"], STATUS_DONE)
            r = self.gen().json()                                                # без confirm_retry
            self.assertTrue(r["ok"])
            self.assertFalse(r["created"])
            row, reserved = services.reserve(self.profile, prep.cache_key, confirm_retry=False,
                                             legacy_keys=prep.legacy_keys)
            self.assertEqual((row, reserved), (v2, False))
            self.api.assert_not_called()
            self.assertEqual(self.frozen(v3), v3_before)                        # незавершений запис не чіпається
            self.assertEqual(self.frozen(v2), before)
        self.assertEqual(GeneratedOutfitImage.objects.count(), 2)

    def test_ready_v3_preferred_over_v2(self):
        self.make_v2()
        GeneratedOutfitImage.objects.all().update(prompt_version="v2")
        with mock.patch.object(services, "_legacy_done", return_value=None):
            self.assertTrue(self.gen().json()["created"])                        # примусово створено v3
        prep = services.prepare(self.profile, self.payload)
        self.assertEqual(services.lookup(self.profile, prep).prompt_version, "v3")

    def test_changed_photo_or_model_not_matched(self):
        self.make_v2()
        with override_settings(GENAI_MODEL="gemini-other-image"):
            self.assertEqual(self.look()["state"], "none")
        item = self.items[0]
        with item.original_image.storage.open(item.original_image.name, "wb") as fh:
            fh.write(png((10, 200, 10)))
        self.assertEqual(self.look()["state"], "none")
        r = self.gen().json()
        self.assertTrue(r["created"])                                            # новий вміст - новий запит v3
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(sorted(GeneratedOutfitImage.objects.values_list("prompt_version", flat=True)), ["v2", "v3"])

    def test_unknown_previous_version_not_used(self):
        row = self.make_v2()
        GeneratedOutfitImage.objects.filter(pk=row.pk).update(prompt_version="v1")
        self.assertEqual(self.look()["state"], "none")

    def test_capsule_visualization_uses_v2_and_builds_collage(self):
        from outfit_genai import capsule_viz
        from outfit_genai.tests_capsule_viz import make_capsule
        row = self.make_v2()
        before = self.frozen(row)
        cap = make_capsule(self.profile, [[list(zip(self.items, self.roles))]])
        st = self.client.get(reverse("outfit_genai:capsule_state", args=[cap.pk])).json()
        self.assertEqual(st["kits"][0]["status"], STATUS_DONE)
        self.assertEqual(st["kits"][0]["image_url"], reverse("outfit_genai:image", args=[row.pk]))
        r = self.client.post(reverse("outfit_genai:capsule_generate", args=[cap.pk]), {"kit": "1", "consent": "1"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["created"])
        self.api.assert_not_called()
        viz = capsule_viz.build_collage(self.profile, cap, [1])
        self.assertEqual(viz.panels[0]["image_id"], row.pk)
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)
        self.assertEqual(self.frozen(row), before)

    def test_compat_command_read_only(self):
        row = self.make_v2()
        before = self.frozen(row)
        out = io.StringIO()
        call_command("genai_prompt_compat", stdout=out)
        text = out.getvalue()
        self.assertIn("Зображень сумісних версій: 1; знаходяться за відтвореним ключем: 1; не знаходяться: 0", text)
        item = self.items[1]
        with item.original_image.storage.open(item.original_image.name, "wb") as fh:
            fh.write(png((5, 5, 250)))
        out = io.StringIO()
        call_command("genai_prompt_compat", "--details", "--email", self.user.email, stdout=out)
        self.assertIn("знаходяться за відтвореним ключем: 0; не знаходяться: 1", out.getvalue())
        self.assertIn("ключ не збігся", out.getvalue())
        self.api.assert_not_called()
        self.assertEqual(self.frozen(row), before)
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)
