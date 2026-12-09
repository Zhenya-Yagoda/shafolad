"""Обчислює вектори FashionCLIP для предметів користувачів, у яких їх немає (імпортовані вектори не змінюються).

Змінює базу: створює записи ItemEmbedding. --email обмежує обробку одним обліковим записом. Якщо повідомлення
про недоступність стосується FashionCLIP чи torch, обробка зупиняється; інші невдачі рахуються, і за наявності
невдач команда завершується CommandError.
"""
from django.core.management.base import BaseCommand, CommandError

from outfits.embeddings import compute_for_item
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable
from wardrobe.models import ORIGIN_USER, Item


class Command(BaseCommand):
    help = "Обчислює відсутні вектори FashionCLIP для речей, доданих користувачами."

    def add_arguments(self, parser):
        parser.add_argument("--email", help="лише для цього облікового запису")

    def handle(self, *args, email=None, **options):
        qs = Item.objects.filter(origin=ORIGIN_USER, embedding__isnull=True).select_related("subcategory", "profile__user")
        if email:
            qs = qs.filter(profile__user__email__iexact=email)
        done = skipped = 0
        for item in qs:
            try:
                compute_for_item(item)
                done += 1
            except DigitizationUnavailable as exc:
                skipped += 1
                self.stdout.write(f"Предмет {item.pk} ({item.subcategory}): {exc.user_message}")
                if "FashionCLIP" in exc.user_message or "torch" in exc.user_message:
                    break
            except DigitizationFailed as exc:
                skipped += 1
                self.stdout.write(f"Предмет {item.pk}: {exc.user_message}")
        if skipped:
            raise CommandError(f"Обчислено: {done}; не вдалося: {skipped}.")
        self.stdout.write(self.style.SUCCESS(f"Обчислено: {done}."))
