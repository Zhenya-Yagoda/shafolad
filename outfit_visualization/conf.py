import os

from django.conf import settings


def enabled() -> bool:
    """Чи увімкнено модуль: налаштування OUTFIT_VISUALIZATION_ENABLED, інакше змінна середовища; типово - увімкнено."""
    value = getattr(settings, "OUTFIT_VISUALIZATION_ENABLED", None)
    if value is None:
        value = os.environ.get("OUTFIT_VISUALIZATION_ENABLED", "1")
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")
