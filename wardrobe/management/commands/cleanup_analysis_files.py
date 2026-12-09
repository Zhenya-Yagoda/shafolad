"""Видаляє тимчасові результати аналізу фото всіх профілів, старші за 1 годину.

Змінює лише файли в папці MEDIA_ROOT/analysis; БД і фото збережених предметів не зачіпає. Тимчасові файли профілю
також прибираються перед кожним його новим аналізом, тому команда потрібна лише для періодичного очищення.

    python manage.py cleanup_analysis_files
"""
from django.core.management.base import BaseCommand

from wardrobe.digitization.service import cleanup_expired


class Command(BaseCommand):
    help = "Видаляє тимчасові результати аналізу фотографій, старші за 1 годину."

    def handle(self, *args, **options):
        self.stdout.write(f"Видалено тимчасових каталогів: {cleanup_expired()}")
