"""Видалення фону моделлю U²-Net через бібліотеку rembg.

U²-Net - попередньо навчена нейронна мережа для виділення основного об'єкта на зображенні. Для кожного пікселя ω
вона формує значення маски M(ω) ∈ [0, 1]; rembg повертає зображення RGBA, у якому маска стає альфа-каналом
(непрозорістю). За цим альфа-каналом далі визначається основний колір предмета.

Модель виконується в ONNX Runtime. Сесія (модель, завантажена в пам'ять) створюється один раз на процес і
використовується повторно. Під час обробки запиту ваги з інтернету не завантажуються: якщо файлу моделі немає,
користувач отримує зрозуміле повідомлення, а завантаження виконує окрема команда download_digitization_models.
"""
import logging
import threading

from PIL import Image

from . import config
from .errors import DigitizationFailed, DigitizationUnavailable

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_session = None

NOT_INSTALLED = ("Видалення фону зараз недоступне: на сервері не встановлено потрібну бібліотеку. "
                 "Характеристики можна задати вручну.")
NOT_DOWNLOADED = ("Видалення фону зараз недоступне: на сервері не завантажено модель видалення фону. "
                  "Характеристики можна задати вручну.")


def _session_class():
    """Клас сесії rembg для моделі з налаштувань; помилка, якщо rembg не встановлено або модель невідома."""
    try:
        from rembg.sessions import sessions_class
    except ImportError as exc:
        raise DigitizationUnavailable(NOT_INSTALLED, str(exc))
    name = config.rembg_model()
    for cls in sessions_class:
        if cls.name() == name:
            return cls
    raise DigitizationUnavailable(f"Невідома модель видалення фону: {name}.")


def model_file():
    """Шлях до вже завантаженого файлу ваг або None."""
    cls = _session_class()
    return cls.resolve_existing(f"{cls.name()}.onnx")


def is_ready():
    """Чи є на диску файл ваг моделі (без її запуску)."""
    try:
        return model_file() is not None
    except DigitizationUnavailable:
        return False


def get_session(allow_download=False):
    """Повертає спільну сесію U²-Net, створюючи її під час першого виклику.

    allow_download=True дозволяє rembg завантажити ваги з інтернету; це використовує лише команда
    download_digitization_models. Блокування не дає паралельним запитам створити сесію двічі.
    """
    global _session
    if _session is not None:
        return _session
    with _lock:
        if _session is None:
            if not allow_download and model_file() is None:
                raise DigitizationUnavailable(NOT_DOWNLOADED)
            from rembg import new_session
            try:
                _session = new_session(config.rembg_model())
            except MemoryError as exc:
                raise DigitizationFailed("Недостатньо пам'яті для завантаження моделі видалення фону.", str(exc))
            except Exception as exc:  # noqa: BLE001
                logger.exception("Не вдалося створити сесію rembg")
                raise DigitizationUnavailable("Не вдалося запустити модель видалення фону.", str(exc))
    return _session


def remove_background(image):
    """Повертає RGBA-зображення з прозорим фоном; альфа-канал - маска предмета.

    Отримує робочу копію фото. Помилки моделі й нестача пам'яті перетворюються на DigitizationFailed
    з повідомленням для користувача.
    """
    session = get_session()
    from rembg import remove
    try:
        with _lock:  # одна обробка одночасно: обмежує використання пам'яті
            result = remove(image.convert("RGB"), session=session)
    except MemoryError as exc:
        raise DigitizationFailed("Недостатньо пам'яті для видалення фону цього зображення.", str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Помилка rembg")
        raise DigitizationFailed("Не вдалося видалити фон цього зображення.", str(exc))
    if not isinstance(result, Image.Image):
        raise DigitizationFailed("Модель видалення фону повернула некоректний результат.")
    return result.convert("RGBA")
