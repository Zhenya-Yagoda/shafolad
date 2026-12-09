"""Аналіз фото під час додавання предмета й тимчасове зберігання результатів.

analyze запускає кроки оцифрування над робочою копією фото й повертає пропозиції для форми. Предмет на цьому
етапі ще не створюється. Початкове фото, зображення без фону й результат аналізу зберігаються в тимчасовій папці
MEDIA_ROOT/analysis/<id профілю>/<токен>/, файли якої видаються лише власнику профілю. Під час збереження
предмета форма бере файли з цієї папки за токеном, після чого папка видаляється. Незбережені результати
видаляються через годину. Таку саму тимчасову папку використовує й повторне видалення фону для вже збереженого
предмета.
"""
import io
import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path

from django.conf import settings
from PIL import Image

from wardrobe.models import Color, Subcategory

from . import background, color, config, subcategory
from .errors import DigitizationFailed, DigitizationUnavailable

logger = logging.getLogger(__name__)
# Токен - 32 шістнадцяткові символи (uuid4). Перевірка формату не дає підставити в шлях довільний текст.
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
ORIGINAL = "original.jpg"
ORIGINAL_PNG = "original.png"
PROCESSED = "processed.png"
META = "result.json"


def analysis_root():
    """Коренева папка тимчасових результатів аналізу."""
    return Path(settings.MEDIA_ROOT) / "analysis"


def analysis_dir(profile_id, token):
    """Папка результатів аналізу профілю або None, якщо токен має неправильний формат."""
    if not TOKEN_RE.match(token or ""):
        return None
    return analysis_root() / str(int(profile_id)) / token


def find_file(profile_id, token, kind):
    """Шлях до тимчасового файлу аналізу ('original' або 'processed') або None.

    Пошук ведеться лише в папці вказаного профілю, тому чужий токен файлу не знайде.
    """
    folder = analysis_dir(profile_id, token)
    if folder is None or not folder.is_dir():
        return None
    names = [PROCESSED] if kind == "processed" else [ORIGINAL, ORIGINAL_PNG]
    for name in names:
        path = folder / name
        if path.is_file():
            return path
    return None


def cleanup_expired(profile_id=None, max_age=config.ANALYSIS_TTL_SECONDS):
    """Видаляє папки аналізу, старші за max_age секунд; повертає їхню кількість.

    Викликається перед кожним новим аналізом (для папок цього профілю) і командою cleanup_analysis_files
    (для всіх профілів).
    """
    root = analysis_root()
    if not root.is_dir():
        return 0
    removed = 0
    profiles = [root / str(int(profile_id))] if profile_id is not None else [p for p in root.iterdir() if p.is_dir()]
    now = time.time()
    for profile_dir in profiles:
        if not profile_dir.is_dir():
            continue
        for folder in profile_dir.iterdir():
            if folder.is_dir() and now - folder.stat().st_mtime > max_age:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
    return removed


def discard(profile_id, token):
    """Видаляє папку аналізу, коли її файли вже не потрібні (наприклад, після збереження предмета)."""
    folder = analysis_dir(profile_id, token)
    if folder is not None and folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


def _limit_size(image):
    """Робоча копія для моделей: довша сторона не більше MAX_PROCESSING_SIDE зі збереженням пропорцій."""
    side = config.MAX_PROCESSING_SIDE
    if max(image.size) <= side:
        return image
    copy = image.copy()
    copy.thumbnail((side, side), Image.LANCZOS)
    return copy


def color_palette():
    """Еталонна палітра для визначення кольору: кольори довідника з усіма трьома координатами CIELAB."""
    return [(c.pk, (c.lab_l, c.lab_a, c.lab_b))
            for c in Color.objects.exclude(lab_l=None).exclude(lab_a=None).exclude(lab_b=None)]


def analyze(profile, sanitized_file):
    """Аналізує фото й повертає пропозиції для форми додавання предмета.

    sanitized_file - фото після перевірки формою: орієнтацію за EXIF уже враховано, метадані видалено.
    Повертає словник з токеном тимчасової папки й результатами трьох кроків; status кожного кроку: ok,
    uncertain (лише підкатегорія нижче порога), unavailable (модель недоступна), failed (помилка обробки)
    або disabled (оцифрування вимкнено).
    """
    cleanup_expired(profile.pk)
    token = uuid.uuid4().hex
    folder = analysis_dir(profile.pk, token)
    folder.mkdir(parents=True, exist_ok=True)

    original_name = ORIGINAL_PNG if sanitized_file.name.endswith(".png") else ORIGINAL
    data = sanitized_file.read()
    (folder / original_name).write_bytes(data)
    original = Image.open(io.BytesIO(data))
    original.load()
    working = _limit_size(original)         # робоча копія для моделей; початкове фото зберігається без змін

    result = {"token": token, "background": {}, "subcategory": {}, "color": {}}

    # 1. Видалення фону (U²-Net)
    processed = None
    if not config.enabled():
        result["background"] = {"status": "disabled", "message": "Автоматичне оцифрування вимкнено."}
    else:
        try:
            started = time.perf_counter()
            processed = background.remove_background(working)
            processed.save(folder / PROCESSED, format="PNG", optimize=True)
            result["background"] = {"status": "ok", "seconds": round(time.perf_counter() - started, 2)}
        except (DigitizationUnavailable, DigitizationFailed) as exc:
            result["background"] = {"status": "unavailable" if isinstance(exc, DigitizationUnavailable) else "failed",
                                    "message": exc.user_message}

    # 2. Підкатегорія (FashionCLIP) за робочою копією початкового фото, без видалення фону
    if not config.enabled():
        result["subcategory"] = {"status": "disabled", "message": "Автоматичне оцифрування вимкнено."}
    else:
        try:
            cands = subcategory.candidates(Subcategory.objects.order_by("pk"))
            started = time.perf_counter()
            sub = subcategory.classify(working, cands)
            result["subcategory"] = {
                "status": "ok" if sub.reliable else "uncertain",
                "suggested_id": sub.suggested_id,
                "ranked_ids": sub.ranked_ids,
                "message": sub.message,
                "seconds": round(time.perf_counter() - started, 2),
            }
        except (DigitizationUnavailable, DigitizationFailed) as exc:
            result["subcategory"] = {"status": "unavailable" if isinstance(exc, DigitizationUnavailable) else "failed",
                                     "message": exc.user_message}

    # 3. Основний колір за маскою предмета - альфа-каналом результату кроку 1. Колір визначається, навіть якщо
    #    користувач потім залишить початкове фото.
    if processed is None:
        result["color"] = {"status": "unavailable",
                           "message": "Колір визначається за маскою предмета, а фон не видалено. Оберіть колір вручну."}
    else:
        col = color.dominant_color(processed, color_palette(), config.color_clusters(), config.color_metric())
        if col.reliable:
            result["color"] = {"status": "ok", "suggested_id": col.ranked_color_ids[0],
                               "ranked_ids": col.ranked_color_ids[:3]}
        else:
            result["color"] = {"status": "unavailable", "message": col.message}

    (folder / META).write_text(json.dumps(result), encoding="utf-8")
    return result
