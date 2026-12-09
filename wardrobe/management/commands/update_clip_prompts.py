"""Оновлює лише текстові описи FashionCLIP (поле clip_prompts) наявних підкатегорій з reference_data/subcategories.csv.

Команда для точкового оновлення вже наповненої БД. Вона змінює лише поле clip_prompts (в одній транзакції),
не створює й не видаляє підкатегорії та не змінює інших полів. Оновлення виконується лише тоді, коли перелік
підкатегорій у файлі й у базі збігається повністю, усі описи непорожні та жоден опис не повторюється в різних
підкатегоріях (без урахування регістру й зайвих пробілів). Інакше нічого не записується.

    python manage.py update_clip_prompts --dry-run     # лише показати зміни
    python manage.py update_clip_prompts               # записати (одна транзакція)
"""
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from wardrobe.digitization.subcategory import split_prompts
from wardrobe.management.commands.load_reference_data import read_rows
from wardrobe.models import Subcategory

DEFAULT_FILE = Path(settings.BASE_DIR) / "reference_data" / "subcategories.csv"


def normalized(prompt):
    """Опис для порівняння: нижній регістр, зайві пробіли прибрано."""
    return " ".join(prompt.lower().split())


def read_prompts(path):
    """{назва підкатегорії: рядок описів через «|»} з перевіркою повноти й повторів. Помилки - CommandError."""
    rows = read_rows(path)
    if not rows:
        raise CommandError(f"Файл {path.name} порожній.")
    if "clip_prompts" not in rows[0]:
        raise CommandError(f"У файлі {path.name} немає стовпця clip_prompts.")
    result, errors, owner = {}, [], {}
    for n, row in enumerate(rows, start=2):
        name = row.get("name", "")
        if not name:
            errors.append(f"рядок {n}: порожня назва")
            continue
        if name in result:
            errors.append(f"рядок {n}: підкатегорія «{name}» повторюється")
            continue
        prompts = split_prompts(row.get("clip_prompts", ""))
        if not prompts:
            errors.append(f"рядок {n}: для «{name}» не задано описів")
        for prompt in prompts:
            key = normalized(prompt)
            if key in owner and owner[key] != name:
                errors.append(f"рядок {n}: опис «{prompt}» уже є в «{owner[key]}»")
            elif key in owner:
                errors.append(f"рядок {n}: опис «{prompt}» повторюється в «{name}»")
            owner.setdefault(key, name)
        result[name] = "|".join(prompts)
    if errors:
        raise CommandError("Описи не оновлено:\n  " + "\n  ".join(errors))
    return result


class Command(BaseCommand):
    help = "Оновлює лише clip_prompts наявних підкатегорій з CSV (без створення, видалення та зміни інших полів)."

    def add_arguments(self, parser):
        parser.add_argument("--file", default=str(DEFAULT_FILE), help="CSV з колонками name і clip_prompts")
        parser.add_argument("--dry-run", action="store_true", help="лише показати зміни, нічого не записувати")

    def handle(self, *args, **options):
        prompts = read_prompts(Path(options["file"]))
        current = dict(Subcategory.objects.values_list("name", "clip_prompts"))
        only_file = sorted(set(prompts) - set(current))
        only_db = sorted(set(current) - set(prompts))
        if only_file or only_db:
            lines = []
            if only_file:
                lines.append("є у файлі, але немає в базі: " + ", ".join(only_file))
            if only_db:
                lines.append("є в базі, але немає у файлі: " + ", ".join(only_db))
            raise CommandError("Перелік підкатегорій у файлі й базі не збігається, нічого не змінено:\n  "
                               + "\n  ".join(lines))
        changes = sorted(name for name, text in prompts.items() if current[name] != text)
        for name in changes:
            self.stdout.write(f"{name}: «{current[name] or '-'}» -> «{prompts[name]}»")
        if options["dry_run"]:
            self.stdout.write(self.style.WARNING(
                f"Перевірка без запису: зміниться {len(changes)} з {len(prompts)} підкатегорій. Нічого не записано."))
            return
        with transaction.atomic():
            for name in changes:
                Subcategory.objects.filter(name=name).update(clip_prompts=prompts[name])
        self.stdout.write(self.style.SUCCESS(
            f"Оновлено описи: {len(changes)} з {len(prompts)} підкатегорій. Інші поля не змінювались."))
