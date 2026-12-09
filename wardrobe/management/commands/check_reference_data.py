"""Звірка довідників бази даних з файлами reference_data/*.csv і конфігурацією модуля рекомендацій. Лише читання.

Команда нічого не створює, не змінює й не видаляє: у PostgreSQL перевірка виконується в транзакції READ ONLY,
яка наприкінці відкочується. Розбіжності лише виводяться; виправлення - окремими командами за рішенням адміністратора.

Що перевіряється:
  * категорії (categories.csv): склад і ознака used_in_outfits;
  * кольори (colors.csv) і координати CIELAB (color_lab_reference.csv, допуск 0,01);
  * підкатегорії (subcategories.csv): склад, категорія, типові сезони, формальність, утеплення (def_*), clip_prompts;
  * прикраси: підкатегорії, які додає ensure_jewellery_subcategories;
  * узгодженість із конфігурацією модуля рекомендацій (outfits/engine/configs): назва й категорія кожної
    підкатегорії в subcategory_roles.csv, типові характеристики в subcategory_context.csv для речей основного одягу.

Порожні поля def_* у файлі допустимі: довідкові характеристики підкатегорій задає subcategory_context.csv.
Тому порожнє значення і в файлі, і в базі - не розбіжність; значення в базі за порожньої клітинки у файлі - лише
попередження (load_reference_data його очистив би).

Код завершення: 0 - розбіжностей немає (попередження можливі), 1 - є розбіжності.

    python manage.py check_reference_data
"""
import csv
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from wardrobe.management.commands.ensure_jewellery_subcategories import NAMES as JEWELLERY_NAMES
from wardrobe.management.commands.load_reference_data import read_rows, to_bool, to_float, to_level
from wardrobe.models import Category, Color, Subcategory

DEFAULT_DIR = Path(settings.BASE_DIR) / "reference_data"
ENGINE_CONFIG_DIR = Path(settings.BASE_DIR) / "outfits" / "engine" / "configs"
LAB_FIELDS = ("lab_l", "lab_a", "lab_b")
LAB_TOLERANCE = 0.01
SEASONS = ("def_spring", "def_summer", "def_autumn", "def_winter")
LEVELS = ("def_formality_min", "def_formality_max", "def_warmth")
JEWELLERY_CATEGORY = "Аксесуари"


def split_prompts(text):
    """Розбиває рядок clip_prompts на окремі описи (роздільник «|»), відкидаючи порожні."""
    return [p.strip() for p in (text or "").split("|") if p.strip()]


def read_engine_table(path):
    """Читає CSV-таблицю конфігурації модуля рекомендацій (UTF-8, роздільник «;»)."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


class Report:
    """Накопичує розбіжності (errors) і попередження (warnings) як пари (розділ, текст)."""

    def __init__(self):
        self.errors, self.warnings = [], []

    def error(self, section, text):
        self.errors.append((section, text))

    def warning(self, section, text):
        self.warnings.append((section, text))


def check_categories(folder, rep):
    """Звіряє склад категорій і ознаку used_in_outfits; повертає кількість категорій у файлі."""
    expected = {}
    for n, row in enumerate(read_rows(folder / "categories.csv"), start=2):
        expected[row["name"]] = to_bool(row.get("used_in_outfits", "1"), f"categories.csv, рядок {n}")
    actual = dict(Category.objects.values_list("name", "used_in_outfits"))
    for name in sorted(set(expected) - set(actual)):
        rep.error("Категорії", f"«{name}» є у файлі, але немає в базі")
    for name in sorted(set(actual) - set(expected)):
        rep.error("Категорії", f"«{name}» є в базі, але немає у файлі")
    for name in sorted(set(expected) & set(actual)):
        if expected[name] != actual[name]:
            rep.error("Категорії", f"«{name}»: used_in_outfits у базі {int(actual[name])}, у файлі {int(expected[name])}")
    return len(expected)


def check_colors(folder, rep):
    """Звіряє склад кольорів і координати CIELAB; повертає кількість кольорів у файлі.

    Еталонні координати беруться з colors.csv, а за наявності color_lab_reference.csv - з нього (він має пріоритет).
    """
    names, expected_lab = [], {}
    for n, row in enumerate(read_rows(folder / "colors.csv"), start=2):
        names.append(row["name"])
        lab = tuple(to_float(row.get(k, ""), f"colors.csv, рядок {n}") for k in LAB_FIELDS)
        if None not in lab:
            expected_lab[row["name"]] = lab
    lab_file = folder / "color_lab_reference.csv"
    if lab_file.exists():
        for n, row in enumerate(read_rows(lab_file), start=2):
            lab = tuple(to_float(row.get(k, ""), f"color_lab_reference.csv, рядок {n}") for k in LAB_FIELDS)
            if None not in lab:
                expected_lab[row["name"]] = lab
    actual = {c.name: (c.lab_l, c.lab_a, c.lab_b) for c in Color.objects.all()}
    for name in sorted(set(names) - set(actual)):
        rep.error("Кольори", f"«{name}» є у файлі, але немає в базі")
    for name in sorted(set(actual) - set(names)):
        rep.error("Кольори", f"«{name}» є в базі, але немає у файлі")
    for name in sorted(set(names) & set(actual)):
        lab, ref = actual[name], expected_lab.get(name)
        if ref is None:
            if None in lab:
                rep.warning("Кольори", f"«{name}»: координат CIELAB немає ні у файлах, ні в базі")
            continue
        if None in lab:
            rep.error("Кольори", f"«{name}»: у базі немає координат CIELAB (у файлі {ref})")
        elif any(abs(a - b) > LAB_TOLERANCE for a, b in zip(lab, ref)):
            rep.error("Кольори", f"«{name}»: CIELAB у базі {tuple(round(v, 2) for v in lab)}, у файлі {ref}")
    for name in sorted(set(expected_lab) - set(names)):
        rep.warning("Кольори", f"«{name}» є в color_lab_reference.csv, але немає в colors.csv")
    return len(names)


def check_subcategories(folder, rep):
    """Звіряє підкатегорії (категорія, def_*, clip_prompts); повертає очікувані й фактичні значення за назвою."""
    expected = {}
    for n, row in enumerate(read_rows(folder / "subcategories.csv"), start=2):
        where = f"subcategories.csv, рядок {n}"
        values = {f: to_bool(row.get(f, ""), where) for f in SEASONS}
        values.update({f: to_level(row.get(f, ""), where) for f in LEVELS})
        values["category"] = row.get("category", "")
        values["clip_prompts"] = split_prompts(row.get("clip_prompts", ""))
        expected[row["name"]] = values
    actual = {}
    for sub in Subcategory.objects.select_related("category"):
        values = {f: getattr(sub, f) for f in SEASONS + LEVELS}
        values["category"] = sub.category.name
        values["clip_prompts"] = split_prompts(sub.clip_prompts)
        actual[sub.name] = values
    for name in sorted(set(expected) - set(actual)):
        rep.error("Підкатегорії", f"«{name}» є у файлі, але немає в базі")
    for name in sorted(set(actual) - set(expected)):
        items = Subcategory.objects.get(name=name).items.count()
        rep.error("Підкатегорії", f"«{name}» є в базі, але немає у файлі (предметів: {items})")
    for name in sorted(set(expected) & set(actual)):
        exp, act = expected[name], actual[name]
        if exp["category"] != act["category"]:
            rep.error("Підкатегорії", f"«{name}»: категорія в базі «{act['category']}», у файлі «{exp['category']}»")
        for f in SEASONS + LEVELS:
            file_empty = exp[f] in (None, False)
            if exp[f] == act[f]:
                continue
            if file_empty:
                rep.warning("Підкатегорії", f"«{name}»: {f} у базі {act[f]!r}, у файлі порожньо "
                                            "(load_reference_data очистив би це значення)")
            else:
                rep.error("Підкатегорії", f"«{name}»: {f} у базі {act[f]!r}, у файлі {exp[f]!r}")
        if exp["clip_prompts"] != act["clip_prompts"]:
            rep.error("Підкатегорії", f"«{name}»: clip_prompts відрізняються (у базі {len(act['clip_prompts'])} "
                                      f"описів, у файлі {len(exp['clip_prompts'])})")
        elif not act["clip_prompts"]:
            rep.warning("Підкатегорії", f"«{name}»: немає описів clip_prompts (FashionCLIP її не пропонуватиме)")
    return expected, actual


def check_jewellery(actual, rep):
    """Перевіряє наявність підкатегорій прикрас у категорії «Аксесуари»."""
    for name in JEWELLERY_NAMES:
        if name not in actual:
            rep.error("Прикраси", f"«{name}» немає в базі")
        elif actual[name]["category"] != JEWELLERY_CATEGORY:
            rep.error("Прикраси", f"«{name}»: категорія «{actual[name]['category']}», очікується «{JEWELLERY_CATEGORY}»")


def check_engine(config_dir, actual, rep):
    """Звіряє підкатегорії БД з довідниками модуля рекомендацій (subcategory_roles.csv і subcategory_context.csv).

    Підкатегорія, відсутня в subcategory_roles.csv, не братиме участі в підборі образів. Для підкатегорій основного
    одягу, що беруть участь у генерації (in_generation=1, без групи аксесуарів), потрібні типові характеристики
    в subcategory_context.csv.
    """
    roles = {row["name"]: row for row in read_engine_table(config_dir / "subcategory_roles.csv")}
    context_codes = {row["code"] for row in read_engine_table(config_dir / "subcategory_context.csv")}
    for name in sorted(set(actual) - set(roles)):
        rep.error("Модуль рекомендацій", f"«{name}» немає в subcategory_roles.csv (річ не братиме участі в підборі)")
    for name in sorted(set(roles) - set(actual)):
        rep.warning("Модуль рекомендацій", f"«{name}» є в subcategory_roles.csv, але немає в базі")
    for name in sorted(set(actual) & set(roles)):
        row = roles[name]
        if row["category"] != actual[name]["category"]:
            rep.error("Модуль рекомендацій", f"«{name}»: категорія в subcategory_roles.csv «{row['category']}», "
                                             f"у базі «{actual[name]['category']}»")
        if row["in_generation"] == "1" and not row["accessory_group"] and row["code"] not in context_codes:
            rep.error("Модуль рекомендацій", f"«{name}» ({row['code']}): немає типових характеристик "
                                             "у subcategory_context.csv")


class Command(BaseCommand):
    help = "Звіряє довідники бази з reference_data/*.csv і конфігурацією рекомендацій (лише читання)."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=str(DEFAULT_DIR), help="Папка з CSV-файлами довідників.")

    def handle(self, *args, **options):
        folder = Path(options["dir"])
        rep = Report()
        # SET TRANSACTION READ ONLY можна виконати лише як першу дію зовнішньої транзакції; якщо команду викликано
        # всередині іншої транзакції (наприклад, у тесті), обмежуються відкотом наприкінці.
        outermost = not connection.in_atomic_block
        with transaction.atomic():
            if connection.vendor == "postgresql" and outermost:     # уся перевірка - у транзакції лише для читання
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
            counts = {"categories": check_categories(folder, rep), "colors": check_colors(folder, rep)}
            expected, actual = check_subcategories(folder, rep)
            counts["subcategories"] = len(expected)
            check_jewellery(actual, rep)
            check_engine(ENGINE_CONFIG_DIR, actual, rep)
            transaction.set_rollback(True)                          # відкіт транзакції: БД гарантовано не змінюється

        self.stdout.write(f"Файли: {folder}")
        self.stdout.write(f"У файлах: категорій {counts['categories']}, кольорів {counts['colors']}, "
                          f"підкатегорій {counts['subcategories']}.")
        for kind, rows, style in (("ПОПЕРЕДЖЕННЯ", rep.warnings, self.style.WARNING),
                                  ("РОЗБІЖНІСТЬ", rep.errors, self.style.ERROR)):
            for section, text in rows:
                self.stdout.write(style(f"{kind} [{section}] {text}"))
        if rep.errors:
            raise CommandError(f"Знайдено розбіжностей: {len(rep.errors)}, попереджень: {len(rep.warnings)}. "
                               "Базу не змінено.")
        self.stdout.write(self.style.SUCCESS(
            f"Розбіжностей немає (попереджень: {len(rep.warnings)}). Базу не змінено."))
