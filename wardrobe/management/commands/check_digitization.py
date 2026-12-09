"""Перевірка готовності оцифрування на цьому комп'ютері.

Запускає U²-Net і FashionCLIP з локальних файлів на згенерованому тестовому зображенні (не на фото користувача)
і показує час завантаження й обробки, а також кількість кольорів з координатами CIELAB і підкатегорій з описами.
Це перевірка запуску, а не оцінювання якості моделей. Команда не змінює БД і не зберігає файлів; ваги з
інтернету не завантажує.

    python manage.py check_digitization
"""
import time

from django.core.management.base import BaseCommand
from PIL import Image, ImageDraw

from wardrobe.digitization import background, color, config, subcategory
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable
from wardrobe.digitization.service import color_palette
from wardrobe.models import Color, Subcategory


def test_image():
    """Синтетичне зображення: синій силует футболки на бежевому фоні (очікуваний колір - «Синій»)."""
    im = Image.new("RGB", (640, 800), (214, 205, 190))
    d = ImageDraw.Draw(im)
    d.polygon([(170, 180), (270, 140), (370, 140), (470, 180), (550, 280), (480, 330), (450, 300),
               (450, 680), (190, 680), (190, 300), (160, 330), (90, 280)], fill=(3, 67, 223))
    return im


class Command(BaseCommand):
    help = "Перевіряє, чи запускаються моделі видалення фону та FashionCLIP."

    def handle(self, *args, **options):
        image = test_image()
        self.stdout.write(f"Оцифрування увімкнено: {'так' if config.enabled() else 'ні'}")

        processed = None
        try:
            t = time.perf_counter()
            background.get_session()
            t_load = time.perf_counter() - t
            t = time.perf_counter()
            processed = background.remove_background(image)
            self.stdout.write(self.style.SUCCESS(
                f"U²-Net: працює (завантаження {t_load:.1f} с, обробка {time.perf_counter() - t:.2f} с)"))
        except (DigitizationUnavailable, DigitizationFailed) as exc:
            self.stdout.write(self.style.ERROR(f"U²-Net: {exc.user_message}"))

        palette = color_palette()
        self.stdout.write(f"Кольорів з координатами CIELAB: {len(palette)} з {Color.objects.count()}")
        if processed is not None and palette:
            res = color.dominant_color(processed, palette, config.color_clusters(), config.color_metric())
            name = Color.objects.get(pk=res.ranked_color_ids[0]).name if res.reliable else res.message
            self.stdout.write(f"Колір тестового зображення (очікувано «Синій», метрика {config.color_metric()}): {name}")

        cands = subcategory.candidates(Subcategory.objects.order_by("pk"))
        self.stdout.write(f"Підкатегорій з описами clip_prompts: {len(cands)} з {Subcategory.objects.count()}")
        try:
            t = time.perf_counter()
            subcategory.load_model()
            t_load = time.perf_counter() - t
            t = time.perf_counter()
            res = subcategory.classify(image, cands)
            names = [Subcategory.objects.get(pk=i).name for i in res.ranked_ids]
            self.stdout.write(self.style.SUCCESS(
                f"FashionCLIP: працює (завантаження {t_load:.1f} с, перший аналіз {time.perf_counter() - t:.2f} с)"))
            self.stdout.write(f"  найближчі варіанти для тестового силуету: {', '.join(names)}"
                              f"{'' if res.reliable else ' (нижче порога η, автоматично не вибрано)'}")
        except (DigitizationUnavailable, DigitizationFailed) as exc:
            self.stdout.write(self.style.ERROR(f"FashionCLIP: {exc.user_message}"))
