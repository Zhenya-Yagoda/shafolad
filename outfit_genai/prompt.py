"""Формування структурованого текстового запиту для генеративної візуалізації образу (v3).

Запит містить характеристики речей за номерами колажу, порядок шарів зсередини назовні,
опис манекена, фону та розташування аксесуарів. Інструкції подаються англійською,
назви речей і кольори - українською.

Манекен без ознак статі, пластиковий, безшовний, з вухами, без стійки, руки вздовж тіла.
Розташування аксесуарів визначається їхньою групою.

Текст запиту, версія шаблону та тип манекена враховуються у ключі кешування.
Зміна тексту або порядку речей формує новий ключ і може потребувати нової генерації.

У версії v3 окуляри згадуються лише за їх наявності в образі.
Сумісність зі збереженими зображеннями v2 забезпечується відтворенням попередніх
ключів кешування через prompt_v2 (services.prepare -> legacy_keys).
"""
from __future__ import annotations

# Порядок у колажі й запиті: основа й шари зсередини назовні, потім низ, взуття, аксесуари.
ROLE_ORDER = {"full_body": 0, "top": 1, "mid": 2, "outer": 3, "bottom": 4, "shoes": 5, "accessory": 6}
ROLE_TEXT = {
    "full_body": "one-piece garment (dress or jumpsuit), the base layer",
    "top": "top, the innermost upper layer",
    "mid": "middle layer, worn over the top",
    "outer": "outer layer, worn open so the inner layers stay visible",
    "bottom": "bottom garment",
    "shoes": "shoes, on both feet",
}
# Місце аксесуара за групою з довідника модуля (subcategory_roles.csv, колонка accessory_group).
ACCESSORY_PLACEMENT = {
    "bag": "bag, worn on the shoulder or across the body by its strap",
    "headwear": "headwear, worn on the head",
    "scarf": "scarf, worn around the neck",
    "eyewear": "glasses, worn on the face at eye level (the only item allowed on the face)",
    "belt": "belt, worn around the waist",
    "gloves": "gloves, worn on both hands",
    "earrings": "earrings, one on each earlobe at the sides of the head, never on the face",
    "necklace": "necklace, worn around the neck",
    "bracelet": "bracelet, worn on one wrist",
    "ring": "ring, worn on one finger",
    "watch": "watch, worn on one wrist",
}
SMALL_JEWELLERY = {"earrings", "ring", "bracelet", "necklace"}
# Речення про обличчя: окуляри згадуються лише за їх наявності серед речей.
FACE_BARE = "The mannequin's face stays bare: put nothing on it."
FACE_WITH_EYEWEAR = "Put nothing on the face except the glasses listed above."

MANNEQUIN_TYPE = "neutral-plastic-v1"      # тип манекена (входить до ключа кешування)
MANNEQUIN = (
    "one full-body adult display mannequin with natural human proportions, made of smooth seamless matte "
    "plastic in a light warm tone; the head is smooth with no seams, hair, eyes, nose or mouth, and has clearly "
    "shaped ears; front view; it stands upright on its own feet directly on the floor, with no stand, base or "
    "support pole; both arms hang naturally along the sides of the body, hands and fingers visible, not in pockets")
BACKGROUND = "a plain warm-white wall, a light wooden floor with a white baseboard, soft even daylight"


def accessory_group(item) -> str:
    from outfits.services.items import spec_for
    spec = spec_for(item)
    return (spec.accessory_group or "") if spec else ""


def order_items(items):
    """items: [(річ, роль)] -> відсортовано для колажу й запиту (стабільно в межах ролі - за ідентифікатором)."""
    return sorted(items, key=lambda p: (ROLE_ORDER.get(p[1], 9), p[0].pk))


def small_jewellery(items) -> list:
    """Дрібні прикраси образу: модель може їх пропустити (вікно про це попереджає)."""
    return [item for item, role in items if role == "accessory" and accessory_group(item) in SMALL_JEWELLERY]


def describe(item, role) -> str:
    if role == "accessory":
        return ACCESSORY_PLACEMENT.get(accessory_group(item), "accessory, worn or carried as intended")
    return ROLE_TEXT.get(role, "item")


def has_eyewear(items) -> bool:
    return any(role == "accessory" and accessory_group(item) == "eyewear" for item, role in items)


def build(items) -> str:
    """items - уже впорядковані [(річ, роль)]; номер = позиція в колажі."""
    lines, layers = [], []
    for n, (item, role) in enumerate(items, 1):
        color = item.color.name.lower() if item.color else "colour as in the photo"
        lines.append(f'{n}. "{item.subcategory.name}" ({color}) - {describe(item, role)}.')
        if role in ("full_body", "top", "mid", "outer"):
            layers.append(str(n))
    layering = (f"Upper-body layers from the inside out: {' -> '.join(layers)}.\n" if len(layers) > 1 else "")
    jewellery = ("If a very small jewellery item cannot be shown naturally in its correct place, leave it out "
                 "instead of placing it elsewhere.\n" if small_jewellery(items) else "")
    return (
        "Create one photorealistic full-length photo of an outfit on " + MANNEQUIN + ". "
        "The whole mannequin from head to feet is visible, centered. Background: " + BACKGROUND + "; "
        "no other objects or people.\n"
        "The reference image is a collage of the outfit items, each marked with a number. "
        "Dress the mannequin in exactly these items:\n"
        + "\n".join(lines) + "\n"
        + layering + jewellery +
        "Keep each item's original colour, pattern, texture, shape and proportions. Do not add, remove or replace "
        "items. " + (FACE_WITH_EYEWEAR if has_eyewear(items) else FACE_BARE) + " The collage numbers are labels only: "
        "no numbers, text, logos or watermarks in the photo."
    )
