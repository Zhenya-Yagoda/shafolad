"""Заповнює еталонні координати CIELAB кольорів палітри з reference_data/color_lab_reference.csv.

Команда змінює БД: в одній транзакції оновлює лише lab_l, lab_a, lab_b кольорів з тими самими назвами; нових
кольорів не створює. Якщо в рядку файлу бракує координати, команда зупиняється, і жодних змін не записується.
Кольори без координат не беруть участі в автоматичному визначенні кольору. Походження значень описано
в reference_data/COLOR_REFERENCE.md.

    python manage.py load_color_lab_reference
"""
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from wardrobe.management.commands.load_reference_data import read_rows, to_float
from wardrobe.models import Color

DEFAULT_FILE = Path(settings.BASE_DIR) / "reference_data" / "color_lab_reference.csv"


class Command(BaseCommand):
    help = "Заповнює еталонні координати CIELAB для кольорів палітри."

    def add_arguments(self, parser):
        parser.add_argument("--file", default=str(DEFAULT_FILE))

    @transaction.atomic
    def handle(self, *args, **options):
        updated, missing = 0, []
        for n, row in enumerate(read_rows(Path(options["file"])), start=2):
            where = f"рядок {n}"
            values = [to_float(row.get(k, ""), where) for k in ("lab_l", "lab_a", "lab_b")]
            if None in values:
                raise CommandError(f"{where}: потрібні всі три координати lab_l, lab_a, lab_b.")
            count = Color.objects.filter(name=row.get("name", "")).update(
                lab_l=values[0], lab_a=values[1], lab_b=values[2])
            if count:
                updated += count
            else:
                missing.append(row.get("name", ""))
        self.stdout.write(self.style.SUCCESS(f"Оновлено координати для кольорів: {updated}."))
        if missing:
            self.stdout.write(self.style.WARNING("У базі немає кольорів з назвами: " + ", ".join(missing)))
        without = list(Color.objects.filter(lab_l=None).values_list("name", flat=True))
        if without:
            self.stdout.write(self.style.WARNING("Без координат (не беруть участі в автоматичному "
                                                 "визначенні): " + ", ".join(without)))
