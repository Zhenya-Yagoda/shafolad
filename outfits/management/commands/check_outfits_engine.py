"""Перевірка ядра рекомендацій: файл моделі C, ревізія FashionCLIP, тотожність оцінок з оригіналом, вектори.

Лише читання. Завантажує модель C (контрольна сума й ревізія перевіряються в services/engine.get_engine), порівнює
логіти на еталонних входах з оригінальною реалізацією (verification.compare_with_reference, допуск ATOL) і рахує
збережені вектори за джерелом і ревізією. Будь-яка невідповідність - CommandError.
"""
from django.core.management.base import BaseCommand, CommandError

from outfits.models import ItemEmbedding
from outfits.services.engine import EngineUnavailable, checkpoint_path, get_engine
from outfits.verification import ATOL, compare_with_reference
from wardrobe.digitization import config as digit_config


class Command(BaseCommand):
    help = "Перевіряє модель C, конфігурації модуля й наявність векторів."

    def handle(self, *args, **options):
        self.stdout.write(f"Файл моделі C: {checkpoint_path()}")
        try:
            engine = get_engine()
        except EngineUnavailable as exc:
            raise CommandError(f"Модель C недоступна: {exc.user_message} ({exc})")
        self.stdout.write(self.style.SUCCESS("Контрольна сума збігається з затвердженим model_seed42.pt."))
        self.stdout.write(f"Ревізія FashionCLIP моделі C і застосунку: {engine.scorer.revision[:8]} "
                          f"(застосунок: {digit_config.fashionclip_revision()[:8]})")
        diff, ok = compare_with_reference(engine.scorer)
        msg = f"Логіти на еталонних входах: максимальна різниця з оригіналом {diff:.2e} (допуск {ATOL:.0e})"
        if not ok:
            raise CommandError(msg)
        self.stdout.write(self.style.SUCCESS(msg))
        rules = engine.rules
        self.stdout.write(f"Типів подій: {len(rules.events)}; підкатегорій у таблиці ролей: {len(rules.roles)}")
        by_source = {}
        for source, rev in ItemEmbedding.objects.values_list("source", "revision"):
            key = (source, rev[:8])
            by_source[key] = by_source.get(key, 0) + 1
        for (source, rev), n in sorted(by_source.items()):
            self.stdout.write(f"Векторів: {n} (джерело {source}, ревізія {rev})")
