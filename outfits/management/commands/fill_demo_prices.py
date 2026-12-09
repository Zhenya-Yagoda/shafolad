"""Умовна вартість (грн) для імпортованих речей демонстраційного профілю.

Синтетичні значення лише для тестування аналітики: у межах діапазонів підкатегорій з
reference_data\\demo_price_ranges.csv (рядки з approved = 1). Значення відтворюване: залежить лише від seed і
ідентифікатора речі (item_id Polyvore). Округлення: до 50 грн, якщо верхня межа понад 1000, інакше до 10 грн.
- Лише origin = polyvore_import; лише речі без вартості; задані ціни не змінюються.
- Підкатегорії без погодженого діапазону лишаються без ціни.
Змінює базу (поле cost), якщо не задано --dry-run. Параметри: --table (таблиця діапазонів), --seed, --limit.
"""
import csv
import hashlib
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from outfits.management.demo import demo_profile
from wardrobe.models import ORIGIN_POLYVORE, Item

DEFAULT_TABLE = Path(settings.BASE_DIR) / "reference_data" / "demo_price_ranges.csv"


def load_ranges(path):
    """{підкатегорія: (мінімум, максимум)} лише для погоджених рядків таблиці; некоректний діапазон - CommandError."""
    ranges = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for n, row in enumerate(csv.DictReader(f, delimiter=";"), start=2):
            row = {k.strip(): (v or "").strip() for k, v in row.items()}
            if row.get("approved") != "1":
                continue
            lo, hi = int(row["min_uah"]), int(row["max_uah"])
            if not 0 < lo <= hi:
                raise CommandError(f"Рядок {n}: некоректний діапазон {lo}-{hi}.")
            ranges[row["subcategory"]] = (lo, hi)
    return ranges


def synthetic_price(key, lo, hi, seed):
    """Відтворювана ціна в межах [lo, hi]: частка u з SHA-256 від seed і ключа речі, округлення до кроку 10 або 50."""
    u = int(hashlib.sha256(f"{seed}:{key}".encode()).hexdigest()[:12], 16) / float(16 ** 12)
    step = 50 if hi > 1000 else 10
    value = round((lo + u * (hi - lo)) / step) * step
    return Decimal(min(max(value, lo), hi))


class Command(BaseCommand):
    help = "Заповнює порожню вартість імпортованих речей демонстраційного профілю умовними значеннями."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--table", default=str(DEFAULT_TABLE))
        parser.add_argument("--seed", type=int, default=2026)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, email, table, seed, limit, dry_run, **options):
        profile = demo_profile(email)
        ranges = load_ranges(Path(table))
        qs = (Item.objects.filter(profile=profile, origin=ORIGIN_POLYVORE, cost__isnull=True)
              .select_related("subcategory", "external_ref").order_by("pk"))
        items = list(qs[:limit] if limit else qs)
        filled, missing = 0, {}
        for item in items:
            rng = ranges.get(item.subcategory.name)
            if rng is None:
                missing[item.subcategory.name] = missing.get(item.subcategory.name, 0) + 1
                continue
            ref = getattr(item, "external_ref", None)
            price = synthetic_price(ref.external_id if ref else f"item-{item.pk}", *rng, seed)
            if not dry_run:
                Item.objects.filter(pk=item.pk, cost__isnull=True).update(cost=price)
            filled += 1
        self.stdout.write(f"Речей без вартості: {qs.count()}; оброблено зараз: {len(items)}; "
                          + ("було б заповнено" if dry_run else "заповнено") + f": {filled}.")
        if missing:
            self.stdout.write("Без погодженого діапазону (лишаються без ціни): "
                              + ", ".join(f"{k} {v}" for k, v in sorted(missing.items())))
        if dry_run:
            self.stdout.write(self.style.SUCCESS("--dry-run: у базі нічого не змінено."))
