"""Регресійні тести оновлення демонстраційного гардероба (фото без фону, колір, сезони, утеплення, ціни).

U²-Net тут підмінено (синій прямокутник на прозорому тлі): тести перевіряють збереження, захист ручних значень
та ізоляцію профілів, а не якість сегментації.
"""
import io
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageDraw

from outfits.tests import make_export
from outfits.models import ItemEmbedding
from wardrobe.models import Color, Item, Subcategory

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="demo-test-media-")


def fake_cutout(image):
    out = Image.new("RGBA", image.size, (255, 0, 0, 0))
    w, h = image.size
    ImageDraw.Draw(out).rectangle([w * 0.25, h * 0.2, w * 0.75, h * 0.8], fill=(3, 67, 223, 255))
    return out


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class DemoWardrobeBase(TestCase):
    """Спільна підготовка: довідники, синтетичний експорт Polyvore, демонстраційний і власний профілі.
    Тестових методів не містить, тож дочірні класи не повторюють чужих тестів."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("load_color_lab_reference", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.demo = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        self.me = User.objects.create_user(email="me@example.com", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        buf = io.BytesIO()
        Image.new("RGB", (60, 60), (9, 9, 9)).save(buf, "JPEG")
        self.mine = Item(profile=self.me.profile, subcategory=Subcategory.objects.get(name="Футболка"),
                         color=Color.objects.get(name="Білий"), season_summer=True, formality_min=1,
                         formality_max=1, warmth=1, cost=None)
        self.mine.original_image.save("m.jpg", ContentFile(buf.getvalue()), save=False)
        self.mine.save()
        patcher = mock.patch("wardrobe.digitization.background.remove_background", side_effect=fake_cutout)
        patcher.start()
        self.addCleanup(patcher.stop)

    def demo_items(self):
        return Item.objects.filter(profile=self.demo.profile)

    def price_table(self):
        """Тестова таблиця діапазонів цін, незалежна від основного довідника."""
        path = Path(tempfile.mkdtemp()) / "ranges.csv"
        self.addCleanup(shutil.rmtree, path.parent, True)
        path.write_text("subcategory;min_uah;max_uah;approved;note\n"
                        "Футболка;250;800;1;тест\n"
                        "Сукня;800;3500;0;тест: не погоджено\n", encoding="utf-8")
        return str(path)


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class DemoWardrobeTests(DemoWardrobeBase):
    """Пакетні команди демонстраційного профілю: фото без фону, кольори, ціни; типові сезони й утеплення."""

    def test_batch_commands_require_explicit_existing_profile(self):
        for name in ("process_demo_images", "detect_demo_colors", "fill_demo_prices"):
            with self.assertRaises(CommandError):
                call_command(name, email="nobody@example.com", stdout=io.StringIO())

    def test_processed_images_keep_original_and_vectors_and_other_profile(self):
        vectors_before = {e.pk: bytes(e.vector) for e in ItemEmbedding.objects.all()}
        originals_before = dict(self.demo_items().values_list("pk", "original_image"))
        call_command("process_demo_images", email=self.demo.email, limit=3, stdout=io.StringIO())
        self.assertEqual(self.demo_items().exclude(processed_image="").exclude(processed_image=None).count(), 3)
        self.assertEqual(dict(self.demo_items().values_list("pk", "original_image")), originals_before)
        self.assertEqual({e.pk: bytes(e.vector) for e in ItemEmbedding.objects.all()}, vectors_before)
        call_command("process_demo_images", email=self.demo.email, limit=3, stdout=io.StringIO())
        self.assertEqual(self.demo_items().exclude(processed_image="").exclude(processed_image=None).count(), 6)
        self.mine.refresh_from_db()
        self.assertFalse(self.mine.processed_image)

    def test_colors_are_auto_and_user_values_are_protected(self):
        first = self.demo_items().order_by("pk").first()
        first.color = Color.objects.get(name="Червоний")
        first.color_source = "user"
        first.save()
        call_command("detect_demo_colors", email=self.demo.email, limit=5, stdout=io.StringIO())
        first.refresh_from_db()
        self.assertEqual((first.color.name, first.color_source), ("Червоний", "user"))
        auto = self.demo_items().filter(color_source="auto")
        self.assertTrue(auto.exists())
        self.assertTrue(all(i.color.name == "Синій" for i in auto))
        call_command("detect_demo_colors", email=self.me.email, stdout=io.StringIO())
        self.mine.refresh_from_db()
        self.assertEqual((self.mine.color.name, self.mine.color_source), ("Білий", "user"))

    def test_editing_color_marks_it_as_user_confirmed(self):
        call_command("detect_demo_colors", email=self.demo.email, limit=1, stdout=io.StringIO())
        item = self.demo_items().get(color_source="auto")
        self.client.force_login(self.demo)
        data = {"subcategory": item.subcategory_id, "color": Color.objects.get(name="Чорний").pk, "status": "available"}
        self.client.post(reverse("wardrobe:item_edit", args=[item.pk]), data)
        item.refresh_from_db()
        self.assertEqual((item.color.name, item.color_source), ("Чорний", "user"))

    def test_prices_reproducible_only_empty_only_demo_and_approved(self):
        table = self.price_table()
        call_command("fill_demo_prices", email=self.demo.email, table=table, stdout=io.StringIO())
        first = dict(self.demo_items().values_list("pk", "cost"))
        self.demo_items().update(cost=None)
        call_command("fill_demo_prices", email=self.demo.email, table=table, stdout=io.StringIO())
        self.assertEqual(dict(self.demo_items().values_list("pk", "cost")), first)
        manual = self.demo_items().exclude(cost=None).first()
        manual.cost = 999
        manual.save()
        call_command("fill_demo_prices", email=self.demo.email, table=table, stdout=io.StringIO())
        manual.refresh_from_db()
        self.assertEqual(manual.cost, 999)
        tshirt = self.demo_items().filter(subcategory__name="Футболка").exclude(pk=manual.pk).first()
        self.assertTrue(250 <= tshirt.cost <= 800)
        self.assertIsNone(self.demo_items().filter(subcategory__name="Сукня").first().cost)  # діапазон не погоджено
        call_command("fill_demo_prices", email=self.me.email, table=table, stdout=io.StringIO())
        self.mine.refresh_from_db()
        self.assertIsNone(self.mine.cost)

    def test_typical_seasons_are_shown_but_not_confirmed_until_changed(self):
        coat = self.demo_items().get(subcategory__name="Пальто")
        self.client.force_login(self.demo)
        form = self.client.get(reverse("wardrobe:item_edit", args=[coat.pk])).context["form"]
        typical = {f for f in ("season_spring", "season_summer", "season_autumn", "season_winter") if form.initial.get(f)}
        self.assertTrue(typical)
        base = {"subcategory": coat.subcategory_id, "status": "available"}
        self.client.post(reverse("wardrobe:item_edit", args=[coat.pk]), {**base, **{f: "on" for f in typical}})
        coat.refresh_from_db()
        self.assertFalse(any([coat.season_spring, coat.season_summer, coat.season_autumn, coat.season_winter]))
        self.client.post(reverse("wardrobe:item_edit", args=[coat.pk]), {**base, "season_winter": "on"})
        coat.refresh_from_db()
        self.assertEqual(coat.season_names, ["зима"])

    def test_season_filter_uses_typical_when_not_confirmed(self):
        self.client.force_login(self.demo)
        winter = list(self.client.get(reverse("wardrobe:item_list"), {"season": "season_winter"}).context["items"])
        self.assertIn("Пальто", [i.subcategory.name for i in winter])
        self.assertNotIn("Сандалі", [i.subcategory.name for i in winter])

    def test_user_item_without_warmth_is_allowed(self):
        self.client.force_login(self.me)
        buf = io.BytesIO()
        Image.new("RGB", (60, 60), (9, 9, 9)).save(buf, "JPEG")
        response = self.client.post(reverse("wardrobe:item_create"), {
            "original_image": SimpleUploadedFile("x.jpg", buf.getvalue(), content_type="image/jpeg"),
            "subcategory": Subcategory.objects.get(name="Светр").pk, "color": Color.objects.get(name="Сірий").pk,
            "season_winter": "on", "formality_min": 1, "formality_max": 2, "warmth": "", "cost": ""})
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(Item.objects.filter(profile=self.me.profile).latest("pk").warmth)


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class BackgroundConfirmTests(DemoWardrobeBase):
    """Видалення фону окремої речі лише з підтвердженням; повернення початкового фото."""

    def test_preview_does_not_change_item_until_apply_and_reset_restores_original(self):
        item = self.demo_items().order_by("pk").first()
        original = item.original_image.name
        vector = bytes(item.embedding.vector)
        self.client.force_login(self.demo)
        response = self.client.post(reverse("wardrobe:item_background_preview", args=[item.pk]), follow=True)
        self.assertEqual(response.status_code, 200)
        review_url = response.redirect_chain[-1][0]                    # звичайна GET-сторінка перегляду
        item.refresh_from_db()
        self.assertFalse(item.processed_image)                         # лише попередній перегляд
        token = response.context["token"]
        self.client.post(reverse("wardrobe:item_background_apply", args=[item.pk]), {"token": token})
        # «Назад» у браузері після підтвердження: сторінка перегляду не застосовує нічого вдруге
        back = self.client.get(review_url)
        self.assertEqual(back.status_code, 302)
        self.assertTrue(back["Location"].endswith(f"#item-{item.pk}"))      # до гардероба, на місце речі
        item.refresh_from_db()
        self.assertTrue(item.processed_image)
        self.assertEqual(item.original_image.name, original)
        self.assertEqual(bytes(item.embedding.vector), vector)          # вектор Polyvore не змінено
        self.client.post(reverse("wardrobe:item_background_reset", args=[item.pk]))
        item.refresh_from_db()
        self.assertFalse(item.processed_image)
        self.assertEqual(item.original_image.name, original)

    def test_other_user_cannot_touch_background(self):
        item = self.demo_items().first()
        self.client.force_login(self.me)
        for name in ("item_background_preview", "item_background_apply", "item_background_reset"):
            self.assertEqual(self.client.post(reverse(f"wardrobe:{name}", args=[item.pk])).status_code, 404)

    def test_reset_command_only_demo_profile(self):
        call_command("process_demo_images", email=self.demo.email, limit=3, stdout=io.StringIO())
        call_command("reset_demo_images", email=self.demo.email, stdout=io.StringIO())
        self.assertFalse(self.demo_items().exclude(processed_image=None).exclude(processed_image="").exists())


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class ListNavigationTests(DemoWardrobeBase):
    """Сортування гардероба за вартістю й повернення до того самого місця списку."""

    def test_sorting_by_cost_and_return_to_same_place(self):
        call_command("fill_demo_prices", email=self.demo.email, table=self.price_table(), stdout=io.StringIO())
        self.client.force_login(self.demo)
        url = reverse("wardrobe:item_list")
        costs = [i.cost for i in self.client.get(url, {"sort": "cost_asc"}).context["items"]]
        priced = [c for c in costs if c is not None]
        self.assertEqual(priced, sorted(priced))
        self.assertTrue(all(c is None for c in costs[len(priced):]))   # без ціни - наприкінці
        desc = [i.cost for i in self.client.get(url, {"sort": "cost_desc"}).context["items"] if i.cost is not None]
        self.assertEqual(desc, sorted(desc, reverse=True))
        response = self.client.get(url, {"sort": "cost_desc"})
        self.assertFalse(response.context["filter_form"].is_active)    # сортування не є фільтром
        item = self.demo_items().first()
        detail = self.client.get(reverse("wardrobe:item_detail", args=[item.pk]))
        self.assertEqual(detail.context["back_url"], f"{url}?sort=cost_desc#item-{item.pk}")


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class MultiFilterTests(DemoWardrobeBase):
    """Фільтр гардероба за кількома підкатегоріями й кольорами одночасно."""

    def test_several_subcategories_and_colors_at_once(self):
        self.client.force_login(self.demo)
        coat, jeans = Subcategory.objects.get(name="Пальто"), Subcategory.objects.get(name="Джинси")
        items = list(self.client.get(reverse("wardrobe:item_list"),
                                     {"subcategory": [coat.pk, jeans.pk]}).context["items"])
        self.assertTrue(items)
        self.assertEqual({i.subcategory.name for i in items}, {"Пальто", "Джинси"})
        call_command("detect_demo_colors", email=self.demo.email, limit=3, stdout=io.StringIO())
        blue = Color.objects.get(name="Синій")
        items = list(self.client.get(reverse("wardrobe:item_list"), {"color": [blue.pk]}).context["items"])
        self.assertTrue(items and all(i.color_id == blue.pk for i in items))
