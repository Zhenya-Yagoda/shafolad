"""Налаштування автоматизованого тестування на основі config.settings.

Особливості тестового середовища:
- окрема тестова БД із перевіркою назви перед створенням;
- тимчасова MEDIA_ROOT, яка видаляється після завершення тестування;
- порожній GEMINI_API_KEY, у відповідних тестах клієнт API підміняється;
- автономний режим Hugging Face із використанням локального кешу моделей;
- надсилання електронної пошти лише в пам'яті (locmem);
- GuardedTestRunner для контролю ізоляції та формування машиночитаного звіту.

Запуск тестів:
    python manage.py test --settings=config.settings_test --noinput
"""
import os

os.environ["HF_HUB_OFFLINE"] = "1"          
os.environ["TRANSFORMERS_OFFLINE"] = "1"

from .settings import *  # noqa: E402,F401,F403

GEMINI_API_KEY = ""
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
TEST_RUNNER = "config.test_runner.GuardedTestRunner"
