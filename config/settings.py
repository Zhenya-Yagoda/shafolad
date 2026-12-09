"""Налаштування Django для локального прототипу системи «ШафоЛад».

Секрети та параметри підключення до БД читаються зі змінних середовища
(файл .env, див. README.md).
"""
import os
from pathlib import Path

from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
# Змінні, уже задані в середовищі, мають пріоритет.
load_dotenv(BASE_DIR / ".env")


def env_bool(name, default=False):
    return os.environ.get(name, "1" if default else "0").lower() in ("1", "true", "yes")


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
DEBUG = env_bool("DJANGO_DEBUG", default=False)

if not SECRET_KEY:
    if DEBUG:
        # Лише для локальної розробки. У робочому середовищі ключ обов'язковий.
        SECRET_KEY = "dev-only-insecure-key-change-me"
    else:
        raise ImproperlyConfigured("Задайте змінну середовища DJANGO_SECRET_KEY.")

ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "accounts",
    "wardrobe",
    "outfits",
    "outfit_visualization",   # дошка образу; вилучення: прибрати цей рядок і контекст-процесор нижче
    "outfit_genai",           # Gemini: візуалізація й оцінювання образів і капсул;
                              # без непорожнього ключа нові звернення недоступні
    "capsules",               # капсульні набори: формування, збереження й оцінювання капсул
    "planner",                # календарне планування: події користувача й підбір образів (outfits.day_outfits)
    "administration",         # облікові записи, статистика, аналітика рекомендацій, журнал подій (власні моделі)
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "outfit_visualization.context_processors.visualization",
                "outfit_genai.context_processors.genai",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# База даних: PostgreSQL (основна СУБД; частину обмежень цілісності задано SQL-командами міграцій).
# DB_ENGINE=sqlite - альтернатива для запуску без PostgreSQL, не для роботи; сумісність усіх міграцій і тестів
# зі SQLite не підтверджено.
if os.environ.get("DB_ENGINE") == "sqlite":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("POSTGRES_DB", "wardrobe_db"),
            "USER": os.environ.get("POSTGRES_USER", "wardrobe"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
            "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
            "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        }
    }

AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "uk"
TIME_ZONE = "Europe/Kyiv"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Фотографії речей і згенеровані зображення зберігаються в MEDIA_ROOT, окремо від статичних файлів; маршруту
# для media немає. Файли віддають представлення з перевіркою власника (wardrobe.views.item_photo,
# outfit_genai.views.image тощо).
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "wardrobe:home"
LOGOUT_REDIRECT_URL = "accounts:login"

SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

# Відновлення доступу: посилання діє 30 хв.
PASSWORD_RESET_TIMEOUT = 1800

# Пошта. За замовчуванням console backend: лист виводиться в термінал сервера.
# Для реального надсилання задайте в .env SMTP-бекенд і параметри сервера.
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "25"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", default=False)
EMAIL_TIMEOUT = 10  # секунд очікування поштового сервера
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "wardrobe@localhost")

# Gemini API (outfit_genai): візуалізація й допоміжне оцінювання образів і капсул. Без непорожнього ключа нові
# звернення недоступні. Нова спроба - лише за явною дією й передбаченим сервісом підтвердженням; готовий результат
# за відповідних умов використовується повторно. Денні ліміти рахують зарезервовані спроби, а не підтверджені
# звернення до API; повторні спроби можуть спричинити додаткові витрати. Ліміт оцінок капсул - типово 10 на день:
# getattr(settings, "GENAI_CAPSULE_EVAL_DAILY_LIMIT", 10) в outfit_genai.conf; змінної середовища для нього немає.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GENAI_MODEL = os.environ.get("GENAI_MODEL", "gemini-3.1-flash-lite-image")
GENAI_DAILY_LIMIT = int(os.environ.get("GENAI_DAILY_LIMIT", "10"))
GENAI_TIMEOUT = int(os.environ.get("GENAI_TIMEOUT", "60"))
GENAI_EVAL_MODEL = os.environ.get("GENAI_EVAL_MODEL", "gemini-3.1-flash-lite")
GENAI_EVAL_DAILY_LIMIT = int(os.environ.get("GENAI_EVAL_DAILY_LIMIT", "20"))

# Журнал системних подій (administration/journal.py): секрет HMAC для псевдоніма користувача user_ref
# (псевдонімізація, не анонімізація). Лише зі змінних середовища (.env), не коротший за 32 символи. Події
# записуються, якщо журнал запущено (system_events start) і відбиток ключа збігається зі збереженим; стан
# кешується в процесі до 60 с. За зміни ключа той самий користувач отримав би інший user_ref, тож після оновлення
# кешу стану запис припиняється до перезапуску журналу (system_events start --restart).
SYSTEM_EVENT_HMAC_KEY = os.environ.get("SYSTEM_EVENT_HMAC_KEY", "")

# Ліміти завантаження фотографій. DATA_UPLOAD_MAX_MEMORY_SIZE - межа тіла запиту без файлів;
# FILE_UPLOAD_MAX_MEMORY_SIZE - поріг, після якого Django зберігає завантаження в тимчасовий файл, а не в пам'яті;
# WARDROBE_MAX_UPLOAD_BYTES і WARDROBE_MAX_IMAGE_SIDE - межа розміру файла й довшої сторони (wardrobe.forms).
DATA_UPLOAD_MAX_MEMORY_SIZE = 12 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
WARDROBE_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
WARDROBE_MAX_IMAGE_SIDE = 6000
