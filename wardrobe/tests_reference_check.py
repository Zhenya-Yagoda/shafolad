"""Тести команди check_reference_data: звірка довідників БД з reference_data/*.csv без змін у БД."""
import io

from django.core.management import CommandError, call_command
from django.test import TestCase

from .models import Category, Color, Subcategory


class CheckReferenceDataTests(TestCase):
    """Звірка після завантаження справжніх довідників з reference_data у тестову БД.

    Розбіжності створюються прямим оновленням записів; перевіряється текст звіту, код завершення (CommandError)
    і те, що команда нічого не виправляє.
    """

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("load_color_lab_reference", stdout=io.StringIO())

    def run_check(self):
        out = io.StringIO()
        call_command("check_reference_data", stdout=out)
        return out.getvalue()

    def test_freshly_loaded_reference_has_no_discrepancies(self):
        text = self.run_check()
        self.assertIn("Розбіжностей немає", text)
        self.assertNotIn("РОЗБІЖНІСТЬ", text)

    def test_discrepancies_are_reported_and_not_fixed(self):
        Category.objects.filter(name="Аксесуари").update(used_in_outfits=False)
        Color.objects.filter(name="Синій").update(lab_l=None, lab_a=None, lab_b=None)
        Subcategory.objects.filter(name="Футболка").update(clip_prompts="")
        out = io.StringIO()
        with self.assertRaises(CommandError):
            call_command("check_reference_data", stdout=out)
        text = out.getvalue()
        self.assertIn("«Аксесуари»: used_in_outfits", text)
        self.assertIn("«Синій»: у базі немає координат CIELAB", text)
        self.assertIn("«Футболка»: clip_prompts відрізняються", text)
        # Команда лише читає: змінені значення лишаються як були.
        self.assertFalse(Category.objects.get(name="Аксесуари").used_in_outfits)
        self.assertIsNone(Color.objects.get(name="Синій").lab_l)
        self.assertEqual(Subcategory.objects.get(name="Футболка").clip_prompts, "")

    def test_empty_def_fields_are_valid_and_db_only_values_are_warnings(self):
        sub = Subcategory.objects.get(name="Футболка")
        self.assertIsNone(sub.def_warmth)                        # порожньо і у файлі, і в базі - не розбіжність
        # Значення в БД за порожніх клітинок у файлі - два попередження (def_warmth і def_summer), не розбіжності.
        Subcategory.objects.filter(pk=sub.pk).update(def_warmth=1, def_summer=True)
        text = self.run_check()
        self.assertIn("Розбіжностей немає (попереджень: 2)", text)
        self.assertIn("«Футболка»: def_warmth у базі 1, у файлі порожньо", text)
        self.assertEqual(Subcategory.objects.get(pk=sub.pk).def_warmth, 1)
