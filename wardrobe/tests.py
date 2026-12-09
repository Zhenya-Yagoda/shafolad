"""Тести керування цифровим гардеробом: додавання, перегляд, фільтрація, редагування, зміна статусу й видалення
предметів, доступ лише власника, обмеження БД і персональні параметри профілю.

Категорії й кольори завантажуються зі справжніх довідників, а підкатегорії «Тест-...» створюються в тестах:
так типові значення def_* відомі заздалегідь (у reference_data/subcategories.csv вони порожні). Базовий клас
WardrobeTestBase використовують і інші файли тестів.
"""
import io
import shutil
import tempfile
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import (
    ORIGIN_POLYVORE,
    STATUS_AVAILABLE,
    STATUS_RETIRED,
    STATUS_TEMPORARILY_UNAVAILABLE,
    Category,
    Color,
    Item,
    ProfileColor,
    ProfileSubcategory,
    Subcategory,
)

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="wardrobe-test-media-")


def make_image_bytes(fmt="JPEG", size=(120, 160), exif=None):
    """Однотонне зображення у вказаному форматі (за потреби з EXIF) як байти."""
    buf = io.BytesIO()
    kwargs = {"exif": exif} if exif is not None else {}
    Image.new("RGB", size, color=(200, 30, 40)).save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def upload(name="shirt.jpg", data=None, content_type="image/jpeg"):
    """Завантажений файл для форми; без data - однотонне JPEG."""
    return SimpleUploadedFile(name, data if data is not None else make_image_bytes(), content_type=content_type)


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class WardrobeTestBase(TestCase):
    """Спільна підготовка: довідники, дві тестові підкатегорії, власник і інший користувач.

    Фото пишуться в тимчасову папку MEDIA_ROOT, яка видаляється після тестів класу.
    """

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())  # категорії та кольори з CSV
        self.top = Category.objects.get(name="Верх")
        self.bottom = Category.objects.get(name="Низ")
        self.subcat = Subcategory.objects.create(
            name="Тест-верх", category=self.top, def_spring=True, def_summer=True,
            def_formality_min=1, def_formality_max=2, def_warmth=1,
        )
        self.subcat_bottom = Subcategory.objects.create(name="Тест-низ", category=self.bottom)
        self.color = Color.objects.get(name="Білий")
        self.owner = User.objects.create_user(email="owner@example.com", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="other@example.com", password="S3cure-pass-123")

    def valid_form_data(self, **overrides):
        """Коректні дані форми предмета; значення None у overrides прибирає поле з даних."""
        data = {
            "subcategory": self.subcat.pk,
            "color": self.color.pk,
            "season_spring": "on",
            "season_summer": "on",
            "formality_min": 1,
            "formality_max": 2,
            "warmth": 1,
            "cost": "350.00",
        }
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def create_item_for(self, user, **overrides):
        """Створює предмет через форму (без HTTP-запиту) у профілі вказаного користувача."""
        from .forms import ItemCreateForm
        form = ItemCreateForm(data=self.valid_form_data(**overrides), files={"original_image": upload()})
        self.assertTrue(form.is_valid(), form.errors)
        return form.save(profile=user.profile)


class ItemCreateTests(WardrobeTestBase):
    """Додавання предмета: збереження характеристик і фото, перевірки форми, очищення метаданих фото."""

    def test_create_item_via_view_saves_owner_characteristics_and_photo(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("wardrobe:item_create"),
                                    {**self.valid_form_data(), "original_image": upload()})
        item = Item.objects.get()
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        self.assertEqual(item.profile, self.owner.profile)
        self.assertEqual(item.status, STATUS_AVAILABLE)
        self.assertEqual(item.subcategory, self.subcat)
        self.assertEqual(item.category, self.top)
        self.assertEqual(item.season_names, ["весна", "літо"])
        self.assertEqual((item.formality_min, item.formality_max, item.warmth), (1, 2, 1))
        self.assertEqual(item.cost, Decimal("350.00"))
        self.assertTrue(item.original_image.name.startswith(f"items/{self.owner.pk}/"))

    def test_cost_is_optional(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_create"), {**self.valid_form_data(cost=""), "original_image": upload()})
        self.assertIsNone(Item.objects.get().cost)

    def test_non_image_file_is_rejected_without_creating_item(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_create"), {
            **self.valid_form_data(),
            # Текст замість зображення з розширенням .jpg: формат визначається за вмістом, тож файл відхиляється.
            "original_image": SimpleUploadedFile("evil.jpg", b"<?php echo 1; ?>", content_type="image/jpeg"),
        })
        self.assertEqual(Item.objects.count(), 0)

    def test_unsupported_format_is_rejected(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_create"), {
            **self.valid_form_data(),
            "original_image": SimpleUploadedFile("shirt.gif", make_image_bytes(fmt="GIF"), content_type="image/gif"),
        })
        self.assertEqual(Item.objects.count(), 0)

    def test_formality_min_greater_than_max_is_rejected(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_create"),
                         {**self.valid_form_data(formality_min=3, formality_max=1), "original_image": upload()})
        self.assertEqual(Item.objects.count(), 0)

    def test_negative_cost_is_rejected(self):
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_create"), {**self.valid_form_data(cost="-5"), "original_image": upload()})
        self.assertEqual(Item.objects.count(), 0)

    def test_at_least_one_season_is_required(self):
        self.client.force_login(self.owner)
        data = self.valid_form_data()
        data.pop("season_spring")
        data.pop("season_summer")
        response = self.client.post(reverse("wardrobe:item_create"), {**data, "original_image": upload()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Item.objects.count(), 0)

    def test_exif_metadata_is_removed_from_stored_photo(self):
        exif = Image.Exif()
        exif[271] = "TestCameraMake"            # Додаємо відомості про виробника камери для перевірки видалення метаданих.
        data = make_image_bytes(exif=exif.tobytes())
        self.assertIn(b"TestCameraMake", data)
        from .forms import ItemCreateForm
        form = ItemCreateForm(data=self.valid_form_data(), files={"original_image": upload(data=data)})
        self.assertTrue(form.is_valid(), form.errors)
        item = form.save(profile=self.owner.profile)
        with item.original_image.open("rb") as fh:
            self.assertNotIn(b"TestCameraMake", fh.read())

    def test_create_page_contains_phi_a_defaults(self):
        # Сторінка передає формі категорію й типові значення тестової підкатегорії з її полів def_*.
        self.client.force_login(self.owner)
        response = self.client.get(reverse("wardrobe:item_create"))
        phi_a = response.context["phi_a"][str(self.subcat.pk)]
        self.assertEqual(phi_a["category"], "Верх")
        self.assertEqual(phi_a["seasons"], ["season_spring", "season_summer"])
        self.assertEqual((phi_a["formality_min"], phi_a["formality_max"], phi_a["warmth"]), (1, 2, 1))


class DatabaseConstraintTests(WardrobeTestBase):
    """Обмеження CHECK діють у PostgreSQL навіть в обхід форм: некоректний запис не створюється."""

    def assert_rejected(self, **overrides):
        """Створення предмета з указаними змінами коректних значень має завершитися IntegrityError."""
        values = dict(profile=self.owner.profile, subcategory=self.subcat, color=self.color,
                      original_image="items/x.jpg", season_spring=True,
                      formality_min=1, formality_max=2, warmth=1)
        values.update(overrides)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Item.objects.create(**values)

    def test_db_rejects_invalid_values(self):
        self.assert_rejected(season_spring=False)              # предмет користувача без жодного сезону
        self.assert_rejected(formality_min=3, formality_max=2)
        self.assert_rejected(warmth=4)
        self.assert_rejected(cost=Decimal("-1"))
        self.assert_rejected(status="deleted")


class ItemListAndAccessTests(WardrobeTestBase):
    """Перелік і доступ: лише власні предмети, 404 для чужих, фото лише власнику, фільтри."""

    def test_list_shows_only_own_items(self):
        mine = self.create_item_for(self.owner)
        theirs = self.create_item_for(self.other)
        self.client.force_login(self.owner)
        items = list(self.client.get(reverse("wardrobe:item_list")).context["items"])
        self.assertIn(mine, items)
        self.assertNotIn(theirs, items)

    def test_other_user_cannot_open_edit_change_delete_or_view_photo(self):
        theirs = self.create_item_for(self.other)
        self.client.force_login(self.owner)
        # Чужий предмет «не існує» для користувача: 404 для перегляду, редагування, фото, видалення й зміни статусу.
        for name in ("item_detail", "item_edit", "item_photo", "item_delete"):
            self.assertEqual(self.client.get(reverse(f"wardrobe:{name}", args=[theirs.pk])).status_code, 404, name)
        self.assertEqual(self.client.post(reverse("wardrobe:item_change_status", args=[theirs.pk]),
                                          {"status": STATUS_RETIRED}).status_code, 404)
        self.assertEqual(self.client.post(reverse("wardrobe:item_delete", args=[theirs.pk])).status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, STATUS_AVAILABLE)

    def test_photo_is_served_to_owner(self):
        mine = self.create_item_for(self.owner)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("wardrobe:item_photo", args=[mine.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        response.close()

    def test_anonymous_user_is_redirected_from_photo(self):
        mine = self.create_item_for(self.owner)
        self.assertEqual(self.client.get(reverse("wardrobe:item_photo", args=[mine.pk])).status_code, 302)

    def test_filtering_by_category_formality_and_status(self):
        top = self.create_item_for(self.owner)  # формальність 1-2
        bottom = self.create_item_for(self.owner, subcategory=self.subcat_bottom.pk, formality_min=3, formality_max=3)
        bottom.status = STATUS_RETIRED
        bottom.save()
        self.client.force_login(self.owner)
        url = reverse("wardrobe:item_list")
        self.assertEqual(list(self.client.get(url, {"category": self.top.pk}).context["items"]), [top])
        self.assertEqual(list(self.client.get(url, {"formality": 2}).context["items"]), [top])
        self.assertEqual(list(self.client.get(url, {"formality": 3}).context["items"]), [bottom])
        self.assertEqual(list(self.client.get(url, {"status": STATUS_RETIRED}).context["items"]), [bottom])
        # Обидва предмети мають підтверджені сезони весна й літо, тому за зимою нічого не знайдено.
        self.assertEqual(list(self.client.get(url, {"season": "season_winter"}).context["items"]), [])


class ItemEditStatusDeleteTests(WardrobeTestBase):
    """Редагування, зміна статусу (лише POST) і видалення предмета разом із файлом фото."""

    def edit_data(self, **overrides):
        data = {"subcategory": self.subcat.pk, "color": self.color.pk, "season_autumn": "on",
                "formality_min": 1, "formality_max": 1, "warmth": 1, "cost": "", "status": STATUS_AVAILABLE}
        data.update(overrides)
        return data

    def test_edit_updates_characteristics_and_cost(self):
        item = self.create_item_for(self.owner)
        self.client.force_login(self.owner)
        new_color = Color.objects.get(name="Синій")
        response = self.client.post(reverse("wardrobe:item_edit", args=[item.pk]), self.edit_data(
            color=new_color.pk, formality_min=2, formality_max=3, warmth=2, cost="199.90"))
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        item.refresh_from_db()
        self.assertEqual(item.color, new_color)
        self.assertEqual(item.season_names, ["осінь"])
        self.assertEqual((item.formality_min, item.formality_max, item.warmth), (2, 3, 2))
        self.assertEqual(item.cost, Decimal("199.90"))

    def test_edit_does_not_change_photo(self):
        item = self.create_item_for(self.owner)
        original_name = item.original_image.name
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_edit", args=[item.pk]), self.edit_data())
        item.refresh_from_db()
        self.assertEqual(item.original_image.name, original_name)

    def test_status_change_via_post(self):
        item = self.create_item_for(self.owner)
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_change_status", args=[item.pk]),
                         {"status": STATUS_TEMPORARILY_UNAVAILABLE})
        item.refresh_from_db()
        self.assertEqual(item.status, STATUS_TEMPORARILY_UNAVAILABLE)

    def test_invalid_status_is_rejected(self):
        item = self.create_item_for(self.owner)
        self.client.force_login(self.owner)
        self.client.post(reverse("wardrobe:item_change_status", args=[item.pk]), {"status": "deleted"})
        item.refresh_from_db()
        self.assertEqual(item.status, STATUS_AVAILABLE)

    def test_status_change_requires_post(self):
        item = self.create_item_for(self.owner)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("wardrobe:item_change_status", args=[item.pk])).status_code, 405)

    def test_anonymous_user_cannot_create_items(self):
        response = self.client.post(reverse("wardrobe:item_create"), {**self.valid_form_data(), "original_image": upload()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Item.objects.count(), 0)

    def test_delete_removes_record_and_file(self):
        item = self.create_item_for(self.owner)
        path = Path(item.original_image.path)
        self.assertTrue(path.exists())
        self.client.force_login(self.owner)
        # Файл видаляється після підтвердження транзакції, тому відкладені дії виконуються явно.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("wardrobe:item_delete", args=[item.pk]))
        self.assertRedirects(response, reverse("wardrobe:item_list"))
        self.assertFalse(Item.objects.filter(pk=item.pk).exists())
        self.assertFalse(path.exists())

    def test_delete_get_only_asks_for_confirmation(self):
        item = self.create_item_for(self.owner)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("wardrobe:item_delete", args=[item.pk])).status_code, 200)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())


class ProfileParametersTests(WardrobeTestBase):
    """Персональні параметри: збереження уподобань лише у власному профілі та їх взаємне виключення."""

    def test_parameters_are_saved(self):
        red, black = Color.objects.get(name="Червоний"), Color.objects.get(name="Чорний")
        self.client.force_login(self.owner)
        response = self.client.post(reverse("wardrobe:profile_parameters"), {
            "base_location_name": "Київ",
            "preferred_colors": [red.pk], "unpreferred_colors": [black.pk],
            "excluded_subcategories": [self.subcat_bottom.pk],
        })
        self.assertRedirects(response, reverse("wardrobe:profile_parameters"))
        profile = self.owner.profile
        profile.refresh_from_db()
        self.assertEqual(profile.base_location_name, "Київ")
        self.assertEqual(set(ProfileColor.objects.filter(profile=profile).values_list("color__name", "preference")),
                         {("Червоний", "preferred"), ("Чорний", "unpreferred")})
        self.assertEqual(list(ProfileSubcategory.objects.filter(profile=profile).values_list("preference", flat=True)),
                         ["excluded"])
        self.assertFalse(ProfileColor.objects.filter(profile=self.other.profile).exists())

    def test_same_color_cannot_be_preferred_and_unpreferred(self):
        red = Color.objects.get(name="Червоний")
        self.client.force_login(self.owner)
        response = self.client.post(reverse("wardrobe:profile_parameters"), {
            "preferred_colors": [red.pk], "unpreferred_colors": [red.pk]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ProfileColor.objects.exists())

    def test_composite_key_prevents_duplicate_preference(self):
        # Складений первинний ключ (профіль, колір) не допускає другого уподобання для того самого кольору.
        red = Color.objects.get(name="Червоний")
        ProfileColor.objects.create(profile=self.owner.profile, color=red, preference="preferred")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProfileColor.objects.create(profile=self.owner.profile, color=red, preference="unpreferred")


class ReferenceDataTests(TestCase):
    """Команда load_reference_data на тимчасових CSV: повторний запуск без дублікатів, відмова за помилки у файлі."""

    def write(self, folder, name, text):
        (folder / name).write_text(text, encoding="utf-8")

    def test_loads_subcategories_from_csv_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write(folder, "categories.csv", "name;used_in_outfits\nВерх;1\nАксесуари;0\n")
            self.write(folder, "colors.csv", "name;lab_l;lab_a;lab_b\nБілий;100;0;0\n")
            self.write(folder, "subcategories.csv",
                       "name;category;def_spring;def_summer;def_autumn;def_winter;def_formality_min;"
                       "def_formality_max;def_warmth;clip_prompts\nТест;Верх;1;0;1;0;1;2;2;a photo of a test\n")
            for _ in range(2):
                call_command("load_reference_data", dir=tmp, stdout=io.StringIO())
            sub = Subcategory.objects.get(name="Тест")
            self.assertEqual(Subcategory.objects.count(), 1)
            self.assertEqual((sub.def_spring, sub.def_autumn, sub.def_formality_max, sub.def_warmth), (True, True, 2, 2))
            self.assertFalse(Category.objects.get(name="Аксесуари").used_in_outfits)
            self.assertEqual(Color.objects.get(name="Білий").lab_l, 100.0)

    def test_invalid_level_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write(folder, "categories.csv", "name;used_in_outfits\nВерх;1\n")
            self.write(folder, "colors.csv", "name;lab_l;lab_a;lab_b\n")
            self.write(folder, "subcategories.csv",
                       "name;category;def_spring;def_summer;def_autumn;def_winter;def_formality_min;"
                       "def_formality_max;def_warmth;clip_prompts\nТест;Верх;1;0;0;0;5;;;\n")
            # Рівень формальності 5 поза шкалою 1-3: команда зупиняється, і транзакція відкочується.
            with self.assertRaises(CommandError):
                call_command("load_reference_data", dir=tmp, stdout=io.StringIO())
            self.assertFalse(Subcategory.objects.exists())


class ItemStrTests(WardrobeTestBase):
    """Підпис предмета у списках вибору (зокрема у формі носіння): підкатегорія й колір; без кольору - без «(None)»."""

    def test_item_with_color(self):
        item = self.create_item_for(self.owner)
        self.assertEqual(str(item), "Тест-верх (Білий)")

    def test_item_without_color(self):
        item = Item(profile=self.owner.profile, subcategory=self.subcat, color=None, origin=ORIGIN_POLYVORE)
        self.assertEqual(str(item), "Тест-верх")
        self.assertNotIn("None", str(item))
