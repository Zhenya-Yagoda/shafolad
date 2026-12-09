"""Оновлює лише ознаку used_in_outfits наявних категорій з reference_data/categories.csv.

Команда для точкового оновлення вже наповненої БД. Вона змінює лише поле used_in_outfits (в одній транзакції),
не створює й не видаляє категорії. Оновлення виконується лише тоді, коли перелік категорій у файлі й у базі
збігається повністю, а назви у файлі не повторюються; інакше нічого не записується. З --dry-run команда лише
показує зміни.

    python manage.py update_category_flags --dry-run   # лише показати зміни
    python manage.py update_category_flags             # записати (одна транзакція)
"""
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from wardrobe.management.commands.load_reference_data import read_rows, to_bool
from wardrobe.models import Category

DEFAULT_FILE = Path(settings.BASE_DIR) / "reference_data" / "categories.csv"


class Command(BaseCommand):
    help = "Оновлює лише used_in_outfits наявних категорій з CSV (без створення, видалення та зміни інших полів)."

    def add_arguments(self, parser):
        parser.add_argument("--file", default=str(DEFAULT_FILE), help="CSV з колонками name і used_in_outfits")
        parser.add_argument("--dry-run", action="store_true", help="лише показати зміни, нічого не записувати")

    def handle(self, *args, **options):
        path = Path(options["file"])
        rows = read_rows(path)
        if not rows or "used_in_outfits" not in rows[0]:
            raise CommandError(f"У файлі {path.name} немає стовпця used_in_outfits.")
        flags = {}
        for n, row in enumerate(rows, start=2):
            name = row.get("name", "")
            if not name or name in flags:
                raise CommandError(f"рядок {n}: порожня або повторена назва категорії, нічого не змінено.")
            flags[name] = to_bool(row.get("used_in_outfits", ""), f"{path.name}, рядок {n}")
        current = dict(Category.objects.values_list("name", "used_in_outfits"))
        if set(flags) != set(current):
            raise CommandError("Перелік категорій у файлі й базі не збігається, нічого не змінено. "
                               f"Лише у файлі: {sorted(set(flags) - set(current))}; "
                               f"лише в базі: {sorted(set(current) - set(flags))}.")
        changes = sorted(name for name, value in flags.items() if current[name] != value)
        for name in changes:
            self.stdout.write(f"{name}: {int(current[name])} -> {int(flags[name])}")
        if options["dry_run"]:
            self.stdout.write(self.style.WARNING(
                f"Перевірка без запису: зміниться {len(changes)} з {len(flags)} категорій. Нічого не записано."))
            return
        with transaction.atomic():
            for name in changes:
                Category.objects.filter(name=name).update(used_in_outfits=flags[name])
        self.stdout.write(self.style.SUCCESS(f"Оновлено ознаку для категорій: {len(changes)} з {len(flags)}."))
