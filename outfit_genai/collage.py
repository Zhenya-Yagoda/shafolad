"""Формування пронумерованого колажу з фотографій речей образу засобами Pillow.

Номери речей у колажі відповідають їхнім характеристикам у тексті запиту.
За однакових фотографій, їхнього порядку, параметрів і версії Pillow колаж є детермінованим,
що дає змогу використовувати його хеш для формування ключа кешування.

Прозорий фон замінюється білим, світлі поля обрізаються. Зображення вписується в комірку
зі збереженням пропорцій і збільшенням не більше ніж удвічі. Номер розміщується у темному
квадраті у верхньому лівому куті.
"""
from __future__ import annotations

import hashlib
import io

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

CELL = 512                 # розмір комірки
PAD = 24
LABEL = 56                 # квадрат із номером у лівому верхньому куті


def _font(size):
    try:
        return ImageFont.load_default(size=size)          # Pillow >= 10.1
    except TypeError:
        return ImageFont.load_default()


def _cell(photo: Image.Image, number: int) -> Image.Image:
    cell = Image.new("RGB", (CELL, CELL), "white")
    img = ImageOps.exif_transpose(photo)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        bg.alpha_composite(img)
        img = bg.convert("RGB")
    else:
        img = img.convert("RGB")
    # Обрізати світлі поля навколо речі й вписати її в комірку (зі збільшенням малих фото), щоб деталі не губилися.
    diff = ImageChops.difference(img, Image.new("RGB", img.size, "white")).convert("L").point(lambda v: 255 if v > 18 else 0)
    bbox = diff.getbbox()
    if bbox:
        img = img.crop(bbox)
    box_w, box_h = CELL - 2 * PAD, CELL - 2 * PAD - LABEL // 2
    scale = min(box_w / img.width, box_h / img.height, 2.0)    # збільшення не більше ніж удвічі
    img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    cell.paste(img, ((CELL - img.width) // 2, (CELL - img.height) // 2 + LABEL // 4))
    draw = ImageDraw.Draw(cell)
    draw.rectangle([8, 8, 8 + LABEL, 8 + LABEL], fill=(60, 45, 40))
    text = str(number)
    font = _font(34)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    draw.text((8 + (LABEL - (right - left)) / 2 - left, 8 + (LABEL - (bottom - top)) / 2 - top), text,
              fill="white", font=font)
    draw.rectangle([0, 0, CELL - 1, CELL - 1], outline=(220, 210, 200), width=2)
    return cell


def build(photos: list[Image.Image]) -> Image.Image:
    """Сітка 2 колонки (до 4 речей) або 3 колонки (5-9 речей), заповнення рядками зліва направо;
    порядок = номери в запиті. Більше 9 речей або порожній перелік - ValueError."""
    if not photos:
        raise ValueError("Немає фото для колажу.")
    if len(photos) > 9:
        raise ValueError("Забагато речей для одного колажу (більше 9).")
    cols = 2 if len(photos) <= 4 else 3
    rows = (len(photos) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * CELL, rows * CELL), "white")
    for k, photo in enumerate(photos):
        sheet.paste(_cell(photo, k + 1), ((k % cols) * CELL, (k // cols) * CELL))
    return sheet


def fingerprint(sheet: Image.Image) -> str:
    """Хеш пікселів колажу (не PNG-файлу): не залежить від налаштувань стиснення."""
    h = hashlib.sha256()
    h.update(f"{sheet.mode}:{sheet.width}x{sheet.height}:".encode())
    h.update(sheet.tobytes())
    return h.hexdigest()


def to_png(sheet: Image.Image) -> bytes:
    buf = io.BytesIO()
    sheet.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
