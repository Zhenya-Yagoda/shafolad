"""Повертає початкові фото речей демонстраційного профілю: прибирає фото без фону (файли теж видаляються).

Початкові фото, кольори, ціни й вектори FashionCLIP не змінюються. Обробляються лише імпортовані речі.
Змінює базу (processed_image = NULL) і видаляє файли фото без фону зі сховища медіа, якщо не задано --dry-run.
"""
from django.core.management.base import BaseCommand
from django.db.models import Q

from outfits.management.demo import demo_profile
from wardrobe.models import ORIGIN_POLYVORE, Item


class Command(BaseCommand):
    help = "Прибирає фото без фону в імпортованих речах вказаного профілю."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, email, dry_run, **options):
        profile = demo_profile(email)
        qs = (Item.objects.filter(profile=profile, origin=ORIGIN_POLYVORE, processed_image__isnull=False)
              .exclude(processed_image=""))
        names = list(qs.values_list("processed_image", flat=True))
        self.stdout.write(f"Речей із фото без фону: {len(names)}.")
        if dry_run:
            self.stdout.write(self.style.SUCCESS("--dry-run: нічого не змінено."))
            return
        storage = Item._meta.get_field("processed_image").storage
        updated = qs.update(processed_image=None)
        for name in names:
            storage.delete(name)
        self.stdout.write(self.style.SUCCESS(f"Повернуто початкові фото: {updated}."))
