"""Додає п'ять підкатегорій прикрас у категорію «Аксесуари», якщо їх ще немає.

Команда змінює БД лише створенням відсутніх підкатегорій (пошук за назвою); наявні записи не змінюються, тому
повторний запуск безпечний. Нові записи створюються лише з назвою й категорією, без clip_prompts.
Поточний reference_data/subcategories.csv уже містить ці підкатегорії з описами, тож після load_reference_data
команда нічого не додає. Її викликають тести після завантаження довідників, а міграція 0009 радить її виконати,
якщо на момент міграції категорії «Аксесуари» ще немає.

    python manage.py ensure_jewellery_subcategories
"""
from django.core.management.base import BaseCommand, CommandError

from wardrobe.models import Category, Subcategory

NAMES = ["Сережки", "Намисто", "Браслет", "Каблучка", "Годинник"]


class Command(BaseCommand):
    help = "Додає підкатегорії прикрас (Сережки, Намисто, Браслет, Каблучка, Годинник)."

    def handle(self, *args, **options):
        category = Category.objects.filter(name="Аксесуари").first()
        if category is None:
            raise CommandError("Немає категорії «Аксесуари». Спочатку виконайте load_reference_data.")
        created = [n for n in NAMES if Subcategory.objects.get_or_create(name=n, defaults={"category": category})[1]]
        self.stdout.write(self.style.SUCCESS("Додано: " + (", ".join(created) if created else "нічого (уже є)")))
