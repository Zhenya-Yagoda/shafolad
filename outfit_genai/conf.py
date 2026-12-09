"""Налаштування модуля з .env (через config/settings.py). Без ключа модуль вимкнений."""
from django.conf import settings

DEFAULT_MODEL = "gemini-3.1-flash-lite-image"
PROMPT_VERSION = "v3"             # поточна версія запиту
# Попередні версії запиту, зображення яких лишаються доступними: їхній ключ кешу точно відтворюється замороженим
# будівником (prompt_v2) з тими самими моделлю, константами й фото. Повторний платний запит для них не робиться.
COMPATIBLE_PROMPT_VERSIONS = ("v2",)
COLLAGE_VERSION = "grid-v1"            # параметри колажу (сітка, розмір комірки, нумерація)
ASPECT_RATIO = "3:4"                   # вертикальний кадр на весь зріст манекена


def api_key() -> str:
    return (getattr(settings, "GEMINI_API_KEY", "") or "").strip()


def enabled() -> bool:
    return bool(api_key())


def model() -> str:
    return (getattr(settings, "GENAI_MODEL", "") or DEFAULT_MODEL).strip()


def daily_limit() -> int:
    return max(0, int(getattr(settings, "GENAI_DAILY_LIMIT", 10)))


def timeout_seconds() -> int:
    return max(10, int(getattr(settings, "GENAI_TIMEOUT", 60)))


# ---------------------------------------------------------------- допоміжна оцінка образу (текстова модель)
DEFAULT_EVAL_MODEL = "gemini-3.1-flash-lite"   # мультимодальна модель із текстовою (JSON) відповіддю
EVAL_PROMPT_VERSION = "e3"                     # версія шкали й промпту оцінювання (входить до ключа кешування)
# Версії, чиї бали порівнянні з поточною (шкала й правила оцінювання ті самі): їхні пари показуються й входять
# до статистики. e3 відрізняється від e2 лише форматом пояснень (речі за назвою, без номерів колажу).
EVAL_COMPATIBLE_VERSIONS = ("e2", "e3")
# e2: формальність речей - персональні позначки користувача; ШІ оцінює за загальними нормами й називає розбіжність;
#     подія з кількома місцями - за заданим рівнем формальності, а не за найсуворішим місцем
EVAL_THINKING_LEVEL = "low"
EVAL_MEDIA_RESOLUTION = "high"                 # до 1120 токенів на колаж (документація Gemini 3)


def eval_model() -> str:
    return (getattr(settings, "GENAI_EVAL_MODEL", "") or DEFAULT_EVAL_MODEL).strip()


def eval_daily_limit() -> int:
    return max(0, int(getattr(settings, "GENAI_EVAL_DAILY_LIMIT", 20)))


# ---------------------------------------------------------------- допоміжна оцінка капсули (та сама текстова модель)
CAPSULE_EVAL_PROMPT_VERSION = "c2"             # версія інструкції й шкали оцінювання капсул (входить до ключа)
CAPSULE_EVAL_COMPATIBLE_VERSIONS = ("c2",)     # версії, порівнянні з поточною (показ і статистика); c1 - ні
CAPSULE_COLLAGE_VERSION = "capsule-grid-v1"


def capsule_eval_daily_limit() -> int:
    return max(0, int(getattr(settings, "GENAI_CAPSULE_EVAL_DAILY_LIMIT", 10)))
