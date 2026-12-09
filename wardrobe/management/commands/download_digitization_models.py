"""Одноразове завантаження ваг моделей оцифрування .

U²-Net (~176 МБ) зберігається в каталозі rembg (типово %USERPROFILE%\\.rembg),
FashionCLIP 2.0 (~600 МБ) - у кеші Hugging Face (%USERPROFILE%\\.cache\\huggingface).
Під час роботи застосунку ваги лише читаються з диска. Команда змінює тільки ці файли на диску, БД не змінює.

    python manage.py download_digitization_models
    python manage.py download_digitization_models --only rembg
"""
from django.core.management.base import BaseCommand

from wardrobe.digitization import background, config, subcategory
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable


class Command(BaseCommand):
    help = "Завантажує ваги U²-Net і FashionCLIP для автоматизованого оцифрування."

    def add_arguments(self, parser):
        parser.add_argument("--only", choices=["rembg", "fashionclip"], help="Завантажити лише одну модель.")

    def handle(self, *args, only=None, **options):
        ok = True
        if only in (None, "rembg"):
            self.stdout.write(f"U²-Net ({config.rembg_model()}): завантаження...")
            try:
                background.get_session(allow_download=True)
                self.stdout.write(self.style.SUCCESS(f"  готово: {background.model_file()}"))
            except (DigitizationUnavailable, DigitizationFailed) as exc:
                ok = False
                self.stdout.write(self.style.ERROR(f"  помилка: {exc.user_message} ({exc})"))
        if only in (None, "fashionclip"):
            self.stdout.write(f"FashionCLIP ({config.fashionclip_model()}): завантаження...")
            try:
                subcategory.load_model(allow_download=True)
                self.stdout.write(self.style.SUCCESS("  готово"))
            except (DigitizationUnavailable, DigitizationFailed) as exc:
                ok = False
                self.stdout.write(self.style.ERROR(f"  помилка: {exc.user_message} ({exc})"))
        if not ok:
            self.stdout.write(self.style.WARNING("Ручне додавання предметів працює і без моделей."))
