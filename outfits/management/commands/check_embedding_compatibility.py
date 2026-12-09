"""Перевірка сумісності: вектори, які обчислює застосунок, проти готових векторів дослідного модуля.

Для N імпортованих предметів Polyvore вектор обчислюється заново з того самого фото тією самою процедурою, що
й у дослідному clip_features.py (без накладання на білий фон і доповнення до квадрата), і порівнюється зі
збереженим вектором. Очікується косинус близько 1 (різниця лише від округлення float16). Потрібна завантажена
модель FashionCLIP (python manage.py download_digitization_models).

Лише читання: база й файли не змінюються. --count - скільки імпортованих векторів перевірити. Поріг сумісності -
мінімальний косинус 0,999; нижче - CommandError.
"""
import numpy as np
from django.core.management.base import BaseCommand, CommandError
from PIL import Image

from outfits.embeddings import get_encoder
from outfits.models import SOURCE_RESEARCH, ItemEmbedding
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable


class Command(BaseCommand):
    help = "Порівнює вектори застосунку з готовими векторами дослідного модуля."

    def add_arguments(self, parser):
        parser.add_argument("--count", type=int, default=20)

    def handle(self, *args, count, **options):
        rows = list(ItemEmbedding.objects.filter(source=SOURCE_RESEARCH).select_related("item")[:count])
        if not rows:
            raise CommandError("Немає імпортованих векторів. Спочатку виконайте import_polyvore_wardrobe.")
        try:
            encoder = get_encoder()
        except (DigitizationUnavailable, DigitizationFailed) as exc:
            raise CommandError(exc.user_message)
        cosines = []
        for emb in rows:
            with emb.item.original_image.open("rb") as f:
                image = Image.open(f).convert("RGB")
            ours = encoder.encode([image])[0]
            ref = emb.as_array()
            cosines.append(float(np.dot(ours, ref) / (np.linalg.norm(ours) * np.linalg.norm(ref))))
        worst = min(cosines)
        self.stdout.write(f"Предметів: {len(cosines)}; косинус: мінімальний {worst:.6f}, середній {np.mean(cosines):.6f}")
        if worst >= 0.999:
            self.stdout.write(self.style.SUCCESS("Сумісно: застосунок отримує ті самі вектори, що й дослідний модуль."))
        else:
            raise CommandError("Вектори відрізняються: перевірте ревізію моделі й обробку зображень. "
                               "Надішліть цей вивід для аналізу.")
