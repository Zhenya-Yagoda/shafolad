"""Тести довідника підкатегорій і команд його точкового оновлення.

Перевіряються повнота й унікальність описів FashionCLIP у reference_data/subcategories.csv, та команди
update_clip_prompts і update_category_flags на тимчасових CSV-файлах.
"""
import io
import shutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from wardrobe.digitization.subcategory import split_prompts
from wardrobe.management.commands.load_reference_data import read_rows
from wardrobe.management.commands.update_clip_prompts import normalized
from wardrobe.models import Category, Subcategory

REFERENCE = Path(settings.BASE_DIR) / "reference_data"


class ReferenceCsvTests(SimpleTestCase):
    """Перевірки самого файлу subcategories.csv без звернення до БД.

    Визначення підкатегорії за фото обирає лише серед підкатегорій з описами, тому описи потрібні кожній
    підкатегорії, а один опис не повинен належати двом підкатегоріям.
    """

    def test_every_subcategory_has_prompts(self):
        rows = read_rows(REFERENCE / "subcategories.csv")
        self.assertTrue(rows)
        empty = [r["name"] for r in rows if not split_prompts(r.get("clip_prompts", ""))]
        self.assertEqual(empty, [])

    def test_no_prompt_in_two_subcategories(self):
        owner = {}
        for r in read_rows(REFERENCE / "subcategories.csv"):
            for prompt in split_prompts(r["clip_prompts"]):
                key = normalized(prompt)            # порівняння без урахування регістру й зайвих пробілів
                self.assertNotIn(key, owner, f"«{prompt}»: {owner.get(key)} і {r['name']}")
                owner[key] = r["name"]


class UpdateCommandsTests(TestCase):
    """Команди update_clip_prompts і update_category_flags: змінюють лише своє поле й нічого не записують частково.

    Тестова БД містить дві категорії та дві підкатегорії; CSV-файли створюються в тимчасовій папці, яка
    видаляється після тесту.
    """

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.top = Category.objects.create(name="Верх", used_in_outfits=True)
        self.acc = Category.objects.create(name="Аксесуари", used_in_outfits=False)
        self.shirt = Subcategory.objects.create(name="Сорочка", category=self.top, clip_prompts="shirt",
                                                def_spring=True, def_formality_min=1, def_formality_max=2,
                                                def_warmth=1)
        self.bag = Subcategory.objects.create(name="Сумка", category=self.acc, clip_prompts="")

    def csv(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_cmd(self, *args, **kw):
        out = io.StringIO()
        call_command(*args, stdout=out, **kw)
        return out.getvalue()

    def snapshot(self):
        """Усі поля всіх підкатегорій - для порівняння стану БД до й після команди."""
        return list(Subcategory.objects.order_by("pk").values())

    def test_dry_run_writes_nothing(self):
        path = self.csv("s.csv", "name;category;clip_prompts\nСорочка;Верх;button-up shirt\nСумка;Аксесуари;handbag\n")
        before = self.snapshot()
        out = self.run_cmd("update_clip_prompts", file=path, dry_run=True)
        self.assertIn("Нічого не записано", out)
        self.assertEqual(self.snapshot(), before)

    def test_updates_only_prompts(self):
        # Файл містить і інші стовпці з іншими значеннями (категорія, def_spring, def_warmth): команда має їх
        # ігнорувати й записати лише clip_prompts, прибравши пробіли навколо описів.
        path = self.csv("s.csv", "name;category;def_spring;def_warmth;clip_prompts\n"
                                 "Сорочка;Аксесуари;0;3; button-up shirt | dress shirt \nСумка;Аксесуари;0;;handbag\n")
        before = {r["id"]: r for r in self.snapshot()}
        self.run_cmd("update_clip_prompts", file=path)
        after = {r["id"]: r for r in self.snapshot()}
        self.assertEqual(after[self.shirt.pk]["clip_prompts"], "button-up shirt|dress shirt")
        self.assertEqual(after[self.bag.pk]["clip_prompts"], "handbag")
        for pk in before:
            changed = {k for k in before[pk] if before[pk][k] != after[pk][k]}
            self.assertLessEqual(changed, {"clip_prompts"})
        self.assertEqual(Subcategory.objects.count(), 2)

    def test_mismatch_or_duplicates_abort_without_partial_write(self):
        before = self.snapshot()
        # Кожен файл має вади: бракує підкатегорії, зайва підкатегорія, той самий опис (з іншим регістром і
        # пробілами) у двох підкатегоріях, порожні описи. Команда має відмовити, не змінивши жодного запису.
        cases = {
            "missing.csv": "name;clip_prompts\nСорочка;button-up shirt\n",
            "extra.csv": "name;clip_prompts\nСорочка;button-up shirt\nСумка;handbag\nШапка;beanie\n",
            "dup.csv": "name;clip_prompts\nСорочка;Button-Up  Shirt\nСумка;button-up shirt\n",
            "empty.csv": "name;clip_prompts\nСорочка;button-up shirt\nСумка;\n",
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(CommandError):
                self.run_cmd("update_clip_prompts", file=self.csv(name, text))
        self.assertEqual(self.snapshot(), before)

    def test_category_flags(self):
        path = self.csv("c.csv", "name;used_in_outfits\nВерх;1\nАксесуари;1\n")
        self.run_cmd("update_category_flags", file=path, dry_run=True)
        self.assertFalse(Category.objects.get(pk=self.acc.pk).used_in_outfits)      # --dry-run нічого не записує
        self.run_cmd("update_category_flags", file=path)
        self.assertTrue(Category.objects.get(pk=self.acc.pk).used_in_outfits)
        self.assertEqual(Category.objects.get(pk=self.acc.pk).name, "Аксесуари")
        # У файлі бракує категорії «Аксесуари»: команда відмовляє й не змінює навіть «Верх».
        with self.assertRaises(CommandError):
            self.run_cmd("update_category_flags", file=self.csv("m.csv", "name;used_in_outfits\nВерх;0\n"))
        self.assertTrue(Category.objects.get(pk=self.top.pk).used_in_outfits)
