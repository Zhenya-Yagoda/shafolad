"""Параметри оцифрування.

Значення читаються зі змінних середовища (файл .env завантажується під час старту Django); якщо змінну не задано,
діють типові значення нижче. Увімкнення оцифрування можна також задати параметром DIGITIZATION_ENABLED
у налаштуваннях Django (він має пріоритет над змінною середовища).
"""
import os

from django.conf import settings


def _bool(name, default):
    """Логічне значення змінної середовища: 1, true або yes - увімкнено."""
    return os.environ.get(name, "1" if default else "0").lower() in ("1", "true", "yes")


def enabled():
    """Чи увімкнено автоматичне оцифрування; без нього форма працює лише в ручному режимі."""
    return getattr(settings, "DIGITIZATION_ENABLED", _bool("DIGITIZATION_ENABLED", True))


def rembg_model():
    """Назва моделі видалення фону в бібліотеці rembg; типово u2net (U²-Net)."""
    return os.environ.get("REMBG_MODEL", "u2net")


def fashionclip_model():
    """Ідентифікатор моделі FashionCLIP 2.0 у Hugging Face.

    FashionCLIP 2.0 - модель CLIP laion/CLIP-ViT-B-32-laion2B-s34B-b79K, донавчена на зображеннях одягу.
    """
    return os.environ.get("FASHIONCLIP_MODEL", "patrickjohncyh/fashion-clip")


def fashionclip_revision():
    """Ревізія (commit) моделі FashionCLIP у Hugging Face.

    Фіксується та сама ревізія, на векторах якої навчено модель сумісності C. Вона використовується і для
    визначення підкатегорії, і для векторних представлень нових предметів: вектори іншої ревізії модуль
    формування образів не використовує.
    """
    return os.environ.get("FASHIONCLIP_REVISION", "7e3ba62ce16b379a1ab479346b66f192e76f51b7")


def fashionclip_threshold():
    """Поріг η автоматичного вибору підкатегорії (типово 0,6).

    Якщо найбільша оцінка π(s) не менша за η, підкатегорія одразу підставляється у форму; інакше користувачу
    показуються лише варіанти. Значення 0,6 - інженерне налаштування, яке можна змінити змінною середовища.
    """
    return float(os.environ.get("FASHIONCLIP_THRESHOLD", "0.6"))


def color_clusters():
    """Кількість кластерів методу k-середніх для пікселів предмета (типово 3).

    Кілька кластерів відокремлюють основний колір від дрібних деталей і тіней: основним вважається найбільший.
    """
    return int(os.environ.get("COLOR_CLUSTERS", "3"))


def color_metric():
    """Метрика зіставлення з палітрою: cie76 - евклідова відстань у CIELAB (типово, використовується в системі).

    ciede2000 залишено лише для експериментального порівняння; невідоме значення замінюється на cie76.
    """
    value = os.environ.get("COLOR_DISTANCE", "cie76").lower()
    return value if value in ("cie76", "ciede2000") else "cie76"


# Найбільша сторона робочої копії, яку отримують моделі (обмеження пам'яті й часу); початкове фото не зменшується.
MAX_PROCESSING_SIDE = 1600
# Час зберігання тимчасових результатів аналізу, якщо предмет так і не збережено, с (1 година).
ANALYSIS_TTL_SECONDS = 3600
