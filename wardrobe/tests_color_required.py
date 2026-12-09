"""Регресійні тести: обов'язковість основного кольору для предметів користувача.

Колір предмета користувача обов'язковий (обмеження БД item_user_attributes_required).
Форма має відхиляти порожній колір як помилку валідації, а не доводити справу до
IntegrityError (сторінка 500). Для імпортованих предметів Polyvore колір може
залишатися непідтвердженим.

Тестовий клієнт Django за замовчуванням повторно піднімає виняток із представлення,
тому IntegrityError у представленні призвів би до помилки тесту, а не до відповіді 500.
Обчислення вектора FashionCLIP після створення предмета підмінено: тести перевіряють
лише форму й представлення.
"""
import io
from pathlib import Path
from unittest import mock

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.urls import reverse

from .forms import ItemCreateForm, ItemEditForm
from .models import ORIGIN_POLYVORE, STATUS_AVAILABLE, Color, Item
from .tests import TMP_MEDIA, WardrobeTestBase, make_image_bytes, upload
from .tests_digitization import fake_cutout


def item_snapshot(item):
    """Збережені в БД характеристики предмета - для перевірки, що невдале редагування нічого не змінило."""
    item.refresh_from_db()
    return (item.subcategory_id, item.color_id, item.color_source, item.season_spring, item.season_summer,
            item.season_autumn, item.season_winter, item.formality_min, item.formality_max, item.warmth,
            item.cost, item.status, item.original_image.name)


class NoEmbeddingMixin:
    """Підміняє обчислення векторного представлення після створення предмета (без моделі FashionCLIP)."""

    def setUp(self):
        super().setUp()
        self.compute = mock.patch("outfits.embeddings.compute_for_item").start()
        self.addCleanup(mock.patch.stopall)


class CreateColorRequiredTests(NoEmbeddingMixin, WardrobeTestBase):
    """Додавання предмета без кольору: помилка форми замість помилки БД."""

    def test_form_without_color_is_invalid(self):
        form = ItemCreateForm(data=self.valid_form_data(color=None), files={"original_image": upload()})
        self.assertTrue(form.fields["color"].required)
        self.assertFalse(form.is_valid())
        self.assertIn("color", form.errors)

    def test_create_view_without_color_returns_form_error_not_500(self):
        self.client.force_login(self.owner)
        data = dict(self.valid_form_data(color=None), original_image=upload())
        response = self.client.post(reverse("wardrobe:item_create"), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("color", response.context["form"].errors)
        self.assertEqual(Item.objects.count(), 0)
        self.compute.assert_not_called()          # предмет не створено - вектор не обчислювався

    def test_create_with_valid_characteristics_still_works(self):
        self.client.force_login(self.owner)
        data = dict(self.valid_form_data(), original_image=upload())
        response = self.client.post(reverse("wardrobe:item_create"), data)
        item = Item.objects.get(profile=self.owner.profile)
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        self.assertEqual(item.color, self.color)
        self.assertFalse(item.is_imported)

    def test_color_select_is_rendered_as_required(self):
        self.client.force_login(self.owner)
        # Атрибут required у тезі <select> кольору: браузер не дасть надіслати форму без кольору.
        html = self.client.get(reverse("wardrobe:item_create")).content.decode()
        start = html.index('name="color"')
        tag = html[html.rindex("<select", 0, start):html.index(">", start)]
        self.assertIn("required", tag)


class EditColorRequiredTests(WardrobeTestBase):
    """Редагування: для предмета користувача колір обов'язковий, для імпортованого - ні."""

    def edit_data(self, **overrides):
        data = {"subcategory": self.subcat.pk, "color": self.color.pk, "season_autumn": "on",
                "formality_min": 1, "formality_max": 1, "warmth": 1, "cost": "", "status": STATUS_AVAILABLE}
        data.update(overrides)
        return data

    def test_edit_user_item_without_color_is_rejected_and_data_kept(self):
        item = self.create_item_for(self.owner)
        before = item_snapshot(item)
        self.client.force_login(self.owner)
        # Разом із очищенням кольору змінено й інші поля: жодна зміна не повинна потрапити в БД.
        response = self.client.post(reverse("wardrobe:item_edit", args=[item.pk]),
                                    self.edit_data(color="", formality_min=2, formality_max=3, cost="10"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("color", response.context["form"].errors)
        self.assertEqual(item_snapshot(item), before)

    def test_edit_form_for_user_item_requires_color(self):
        item = self.create_item_for(self.owner)
        form = ItemEditForm(data=self.edit_data(color=""), instance=item)
        self.assertTrue(form.fields["color"].required)
        self.assertFalse(form.is_valid())
        self.assertIn("color", form.errors)

    def test_imported_item_can_be_edited_without_color(self):
        item = Item(profile=self.owner.profile, subcategory=self.subcat, origin=ORIGIN_POLYVORE)
        item.original_image.save("polyvore.jpg", ContentFile(make_image_bytes()), save=False)
        item.save()
        self.assertIsNone(item.color_id)
        form = ItemEditForm(instance=item)
        self.assertFalse(form.fields["color"].required)
        self.client.force_login(self.owner)
        response = self.client.post(reverse("wardrobe:item_edit", args=[item.pk]), {
            "subcategory": self.subcat.pk, "color": "", "formality_min": "", "formality_max": "",
            "warmth": "", "cost": "120", "status": STATUS_AVAILABLE})
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        item.refresh_from_db()
        self.assertIsNone(item.color_id)
        self.assertEqual(str(item.cost), "120.00")


class CreateAfterDigitizationTests(NoEmbeddingMixin, WardrobeTestBase):
    """Створення предмета за результатами автоматичного аналізу (моделі підмінено)."""

    def setUp(self):
        super().setUp()
        call_command("load_color_lab_reference", stdout=io.StringIO())
        self.subcat.clip_prompts = "a photo of a top"
        self.subcat.save()
        self.blue = Color.objects.get(name="Синій")
        mock.patch("wardrobe.digitization.background.remove_background", side_effect=fake_cutout).start()
        from .digitization import subcategory
        mock.patch("wardrobe.digitization.subcategory.classify",
                   side_effect=lambda image, cands: subcategory.SubcategoryResult(
                       self.subcat.pk, [self.subcat.pk], True, "")).start()
        self.client.force_login(self.owner)
        res = self.client.post(reverse("wardrobe:item_analyze"), {"original_image": upload()}).json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["color"]["suggested_id"], self.blue.pk)
        self.token = res["token"]
        self.folder = Path(TMP_MEDIA) / "analysis" / str(self.owner.pk) / self.token

    def data(self, **overrides):
        data = dict(self.valid_form_data(color=self.blue.pk), analysis_token=self.token, use_processed="on")
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def test_create_after_analysis_with_suggested_color(self):
        response = self.client.post(reverse("wardrobe:item_create"), self.data())
        item = Item.objects.get(profile=self.owner.profile)
        self.assertRedirects(response, reverse("wardrobe:item_detail", args=[item.pk]))
        self.assertEqual(item.color, self.blue)
        self.assertTrue(item.processed_image)
        self.assertFalse(self.folder.exists())  # тимчасові результати аналізу прибрано

    def test_create_after_analysis_without_color_keeps_analysis_results(self):
        response = self.client.post(reverse("wardrobe:item_create"), self.data(color=None))
        self.assertEqual(response.status_code, 200)
        self.assertIn("color", response.context["form"].errors)
        self.assertEqual(Item.objects.count(), 0)
        self.assertTrue((self.folder / "original.jpg").exists())  # можна виправити форму без повторного аналізу
        response = self.client.post(reverse("wardrobe:item_create"), self.data())
        self.assertEqual(Item.objects.get(profile=self.owner.profile).color, self.blue)
