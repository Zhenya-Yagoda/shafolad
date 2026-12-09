"""Завантаження довідників категорій, кольорів і підкатегорій з CSV-файлів папки reference_data.

Команда змінює БД: в одній транзакції створює відсутні записи й оновлює наявні (пошук за назвою), тому
повторний запуск не створює дублікатів. Для наявних записів значення з файлу замінюють збережені: ознака
used_in_outfits категорії та категорія, поля def_* і clip_prompts підкатегорії (порожня клітинка def_*
очищає значення). Порожні координати CIELAB у colors.csv збережених координат не стирають. За помилки у файлі
транзакція відкочується повністю.

Записи, яких немає у файлах, не видаляються. Параметр --prune видаляє підкатегорії, відсутні у файлі, лише якщо
на них не посилаються предмети чи уподобання.

Застосовується під час початкового наповнення БД; також її викликають тести для заповнення тестової БД.

    python manage.py load_reference_data
    python manage.py load_reference_data --prune
"""
import csv
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import ProtectedError

from wardrobe.models import Category, Color, Subcategory

DEFAULT_DIR = Path(settings.BASE_DIR) / "reference_data"


def read_rows(path):
    """Читає CSV-файл довідника як список словників; використовують також інші команди звірки й оновлення довідників.

    Кодування визначається автоматично (UTF-8 з BOM або без нього, інакше cp1251 - типове збереження з Excel),
    роздільник - «;» або «,» за першим рядком. Пробіли на краях назв стовпців і значень відкидаються, порожні
    рядки пропускаються.
    """
    if not path.exists():
        raise CommandError(f"Файл не знайдено: {path}")
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise CommandError(f"Не вдалося визначити кодування файлу {path.name}. Збережіть його як CSV UTF-8.")
    lines = text.splitlines()
    if not lines:
        return []
    delimiter = ";" if lines[0].count(";") >= lines[0].count(",") else ","
    reader = csv.DictReader(lines, delimiter=delimiter)
    return [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in reader if any(row.values())]


def to_bool(value, where):
    """Перетворює значення клітинки на bool; порожня клітинка - False.

    where - файл і номер рядка для повідомлення про помилку.
    """
    if value in ("1", "true", "True", "так", "+"):
        return True
    if value in ("0", "false", "False", "ні", "-", ""):
        return False
    raise CommandError(f"{where}: очікується 1 або 0, отримано «{value}».")


def to_level(value, where):
    """Перетворює значення клітинки на рівень шкали 1-3; порожня клітинка - None."""
    if value == "":
        return None
    if value not in ("1", "2", "3"):
        raise CommandError(f"{where}: очікується 1, 2 або 3, отримано «{value}».")
    return int(value)


def to_float(value, where):
    """Перетворює значення клітинки на число (допускається десяткова кома); порожня клітинка - None."""
    if value == "":
        return None
    try:
        return float(value.replace(",", "."))
    except ValueError:
        raise CommandError(f"{where}: очікується число, отримано «{value}».")


class Command(BaseCommand):
    help = "Завантажує довідники категорій, кольорів і підкатегорій з reference_data/*.csv."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=str(DEFAULT_DIR), help="Папка з CSV-файлами.")
        parser.add_argument("--prune", action="store_true",
                            help="Видалити підкатегорії, яких немає у файлі і які ніде не використовуються.")

    @transaction.atomic
    def handle(self, *args, **options):
        folder = Path(options["dir"])
        stats = {"categories": 0, "colors": 0, "subcategories": 0}

        # Нумерація з 2: перший рядок файлу - заголовок; номер рядка потрібен для повідомлень про помилки.
        for n, row in enumerate(read_rows(folder / "categories.csv"), start=2):
            where = f"categories.csv, рядок {n}"
            if not row.get("name"):
                raise CommandError(f"{where}: порожня назва.")
            Category.objects.update_or_create(
                name=row["name"], defaults={"used_in_outfits": to_bool(row.get("used_in_outfits", "1"), where)}
            )
            stats["categories"] += 1

        for n, row in enumerate(read_rows(folder / "colors.csv"), start=2):
            where = f"colors.csv, рядок {n}"
            if not row.get("name"):
                raise CommandError(f"{where}: порожня назва.")
            # Порожні клітинки не стирають уже заповнені координати
            # (наприклад, завантажені командою load_color_lab_reference).
            lab = {k: to_float(row.get(k, ""), where) for k in ("lab_l", "lab_a", "lab_b")}
            Color.objects.update_or_create(name=row["name"], defaults={k: v for k, v in lab.items() if v is not None})
            stats["colors"] += 1

        names_in_file = set()
        for n, row in enumerate(read_rows(folder / "subcategories.csv"), start=2):
            where = f"subcategories.csv, рядок {n}"
            if not row.get("name"):
                raise CommandError(f"{where}: порожня назва.")
            try:
                category = Category.objects.get(name=row.get("category", ""))
            except Category.DoesNotExist:
                raise CommandError(f"{where}: категорії «{row.get('category', '')}» немає в categories.csv.")
            fmin = to_level(row.get("def_formality_min", ""), where)
            fmax = to_level(row.get("def_formality_max", ""), where)
            if fmin and fmax and fmin > fmax:
                raise CommandError(f"{where}: def_formality_min більший за def_formality_max.")
            Subcategory.objects.update_or_create(name=row["name"], defaults={
                "category": category,
                "def_spring": to_bool(row.get("def_spring", ""), where),
                "def_summer": to_bool(row.get("def_summer", ""), where),
                "def_autumn": to_bool(row.get("def_autumn", ""), where),
                "def_winter": to_bool(row.get("def_winter", ""), where),
                "def_formality_min": fmin,
                "def_formality_max": fmax,
                "def_warmth": to_level(row.get("def_warmth", ""), where),
                "clip_prompts": row.get("clip_prompts", ""),
            })
            names_in_file.add(row["name"])
            stats["subcategories"] += 1

        if options["prune"]:
            for sub in Subcategory.objects.exclude(name__in=names_in_file):
                try:
                    with transaction.atomic():      # точка збереження: невдале видалення не скасовує решту змін
                        sub.delete()
                    self.stdout.write(f"Видалено підкатегорію «{sub.name}».")
                except ProtectedError:
                    self.stdout.write(self.style.WARNING(
                        f"Підкатегорію «{sub.name}» не видалено: на неї посилаються предмети або вподобання."))

        self.stdout.write(self.style.SUCCESS(
            f"Довідники завантажено: категорій {stats['categories']}, кольорів {stats['colors']}, "
            f"підкатегорій {stats['subcategories']}."
        ))
        if stats["subcategories"] == 0:
            self.stdout.write(self.style.WARNING(
                "Файл subcategories.csv порожній. Додавання предметів можливе лише після його заповнення."))
