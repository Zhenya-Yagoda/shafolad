"""Тести попередньої обробки фото: формат HEIC з iPhone, поворот за EXIF і зменшення великих фото."""
import io
import shutil
import tempfile
import unittest

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .forms import HEIF_SUPPORTED, sanitize_image
from .models import Color, Item, Subcategory

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="heic-test-media-")


def heic_bytes(size=(320, 240)):
    """Однотонне фото у форматі HEIC (потрібна бібліотека pillow-heif)."""
    buf = io.BytesIO()
    Image.new("RGB", size, (30, 70, 160)).save(buf, format="HEIF", quality=80)
    return buf.getvalue()


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class PhonePhotoTests(TestCase):
    """Фото з телефона: перетворення HEIC на JPEG, урахування орієнтації EXIF, зменшення без відмови."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    @unittest.skipUnless(HEIF_SUPPORTED, "pillow-heif не встановлено")
    def test_heic_is_converted_to_jpeg_and_item_saved(self):
        call_command("load_reference_data", stdout=io.StringIO())
        user = User.objects.create_user(email="i@example.com", password="S3cure-pass-123")
        self.client.force_login(user)
        response = self.client.post(reverse("wardrobe:item_create"), {
            "original_image": SimpleUploadedFile("IMG_0001.HEIC", heic_bytes(), content_type="image/heic"),
            "subcategory": Subcategory.objects.get(name="Футболка").pk, "color": Color.objects.get(name="Синій").pk,
            "season_summer": "on", "formality_min": 1, "formality_max": 1, "cost": ""})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.get(profile=user.profile)
        self.assertTrue(item.original_image.name.endswith(".jpg"))
        with item.original_image.open("rb") as f:
            self.assertEqual(Image.open(f).format, "JPEG")

    def test_exif_orientation_is_applied(self):
        exif = Image.Exif()
        exif[0x0112] = 6                       # тег Orientation = 6: повернути на 90° за годинниковою стрілкою
        buf = io.BytesIO()
        Image.new("RGB", (200, 100), (200, 30, 40)).save(buf, "JPEG", exif=exif.tobytes())
        result = sanitize_image(SimpleUploadedFile("p.jpg", buf.getvalue(), content_type="image/jpeg"))
        self.assertEqual(Image.open(io.BytesIO(result.read())).size, (100, 200))

    # Межу зменшено до 500 пікселів, щоб перевірити зменшення на невеликому тестовому фото.
    @override_settings(WARDROBE_MAX_IMAGE_SIDE=500)
    def test_large_photo_is_downscaled_not_rejected(self):
        buf = io.BytesIO()
        Image.new("RGB", (1200, 800), (9, 9, 9)).save(buf, "JPEG")
        result = sanitize_image(SimpleUploadedFile("big.jpg", buf.getvalue(), content_type="image/jpeg"))
        self.assertEqual(max(Image.open(io.BytesIO(result.read())).size), 500)
