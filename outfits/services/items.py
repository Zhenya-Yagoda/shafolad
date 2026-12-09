"""Адаптер предметів гардероба для генератора образів і правил за умовами використання одягу.

Пріоритет характеристик (рішення застосунку):
1. підтверджені користувачем характеристики конкретного предмета (заповнені поля речі);
2. типові характеристики підкатегорії з довідника (subcategory_context.csv, групи аксесуарів);
3. якщо характеристика невідома, діє політика невизначеності правил (діапазон утеплення, «перевага сумніву»).
Правилам передаються: позначені сезони -> seasons, formality_max -> f_max, warmth -> підтверджене утеплення.
formality_min правила не використовують: нижньої межі формальності предмета в правилах немає. Колір жорсткі
правила не використовують; його враховує лише персоналізоване ранжування (уподобання кольорів).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from wardrobe.models import SEASON_FIELDS, STATUS_AVAILABLE

from .engine import get_rules

# Поле сезону в моделі речі -> код сезону в правилах.
SEASON_CODES = {"season_spring": "spring", "season_summer": "summer",
                "season_autumn": "autumn", "season_winter": "winter"}
SEASON_LABELS = dict(SEASON_FIELDS)
CODE_SEASON_LABELS = {"winter": "зима", "spring": "весна", "summer": "літо", "autumn": "осінь"}
FORMALITY_LABELS = {1: "повсякденний", 2: "напівформальний", 3: "формальний"}
WARMTH_LABELS = {1: "легкий", 2: "середній", 3: "теплий"}


def spec_for(item):
    """Рядок таблиці ролей модуля за назвою підкатегорії Django (або None)."""
    rules = get_rules()
    for spec in rules.roles.values():
        if spec.name == item.subcategory.name:
            return spec
    return None


def polyvore_type_for(item) -> str | None:
    """Тип Polyvore для моделі C за підкатегорією речі; None, якщо підкатегорія не бере участі в підборі."""
    spec = spec_for(item)
    if spec is None or not spec.in_generation or not spec.polyvore_type:
        return None
    return spec.polyvore_type


def typical_seasons(subcategory) -> frozenset:
    """Типові сезони підкатегорії з довідника модуля (subcategory_context.csv або група аксесуарів).

    Те саме джерело використовують правила під час підбору (seasons_of_item), тож фільтр гардероба,
    форма редагування й підбір образів бачать однаковий ефективний набір сезонів.
    """
    rules = get_rules()
    spec = next((sp for sp in rules.roles.values() if sp.name == subcategory.name), None)
    if spec is None:
        return frozenset()
    ref = rules.reference.get(spec.code)
    if ref is not None and ref.seasons:
        return frozenset(ref.seasons)
    group = rules.cfg.get("accessory_groups", {}).get(spec.accessory_group or "", {})
    return frozenset(group.get("seasons", []))


def subcategory_ids_with_typical_season(season_code: str) -> list[int]:
    """Ідентифікатори підкатегорій, для яких сезон є типовим (для фільтра гардероба)."""
    from wardrobe.models import Subcategory
    return [s.pk for s in Subcategory.objects.all() if season_code in typical_seasons(s)]


def confirmed_seasons(item) -> list[str]:
    """Коди сезонів, які користувач позначив для речі."""
    return [code for field_name, code in SEASON_CODES.items() if getattr(item, field_name)]


@dataclass
class Attribute:
    """Значення характеристики для показу та його походження."""
    value: str
    source: str            # confirmed, typical, unknown, auto (колір визначено автоматично), na (не застосовується)

    @property
    def source_label(self):
        """Підпис походження поряд зі значенням (для підтвердженого - порожній)."""
        return {"confirmed": "", "typical": "типове для підкатегорії", "unknown": "не визначено",
                "auto": "визначено автоматично", "na": ""}[self.source]


def describe(item) -> dict[str, Attribute]:
    """Характеристики предмета для показу з позначкою походження.

    Порядок той самий, що й під час підбору: спочатку підтверджене значення речі, потім типове для підкатегорії.
    """
    rules = get_rules()
    spec = spec_for(item)
    ref = rules.reference.get(spec.code) if spec else None
    group = rules.cfg.get("accessory_groups", {}).get(spec.accessory_group or "", {}) if spec else {}
    out = {}
    seasons = confirmed_seasons(item)
    if seasons:
        out["seasons"] = Attribute(", ".join(CODE_SEASON_LABELS[s] for s in ("spring", "summer", "autumn", "winter") if s in seasons), "confirmed")
    else:
        typical = (ref.seasons if ref else None) or frozenset(group.get("seasons", []))
        out["seasons"] = (Attribute(", ".join(CODE_SEASON_LABELS[s] for s in ("spring", "summer", "autumn", "winter") if s in typical), "typical")
                          if typical else Attribute("", "unknown"))
    if item.formality_max is not None:
        lo, hi = item.formality_min, item.formality_max
        out["formality"] = Attribute(FORMALITY_LABELS[hi] if lo == hi else f"{FORMALITY_LABELS[lo]} - {FORMALITY_LABELS[hi]}", "confirmed")
    elif ref is not None:
        out["formality"] = Attribute(f"до рівня «{FORMALITY_LABELS[ref.f_max]}»", "typical")
    elif spec is not None and spec.roles == ("accessory",):
        out["formality"] = Attribute("не використовується для аксесуарів", "na")
    else:
        out["formality"] = Attribute("", "unknown")
    if item.warmth is not None:
        out["warmth"] = Attribute(WARMTH_LABELS[item.warmth], "confirmed")
    elif ref is not None:
        out["warmth"] = Attribute(WARMTH_LABELS[ref.w_typ] if ref.w_min == ref.w_max
                                  else f"{WARMTH_LABELS[ref.w_min]} - {WARMTH_LABELS[ref.w_max]}", "typical")
    elif spec is not None and spec.accessory_group in rules.cfg.get("accessory_warmth_rules", {}):
        # Шапки й шарфи: утеплення враховують правила лише тоді, коли його задано для конкретної речі.
        out["warmth"] = Attribute("не задано (температурні правила утеплення не діють)", "unknown")
    elif spec is not None and spec.roles == ("accessory",):
        out["warmth"] = Attribute("не використовується для аксесуарів", "na")
    else:
        out["warmth"] = Attribute("", "unknown")
    if item.color_id:
        out["color"] = Attribute(item.color.name, "auto" if item.color_source == "auto" else "confirmed")
    else:
        out["color"] = Attribute("", "unknown")
    return out


@dataclass
class Wardrobe:
    """Гардероб профілю в поданні генератора: предмети, вектори, підтверджені характеристики й причини виключення."""
    items: list                       # предмети генератора (outfit_generator.Item)
    by_id: dict                       # id -> wardrobe.Item
    vectors: dict                     # id -> np.ndarray (512)
    confirmed_warmth: dict            # id -> 1..3
    overrides: dict                   # id -> {"seasons": [...], "f_max": n}
    excluded: dict = field(default_factory=dict)   # причина -> кількість
    revision_mismatch: int = 0                     # кількість речей із вектором іншої ревізії FashionCLIP


def build_wardrobe(profile, revision: str) -> Wardrobe:
    """Предмети профілю, придатні для генератора: підкатегорія бере участь у генерації і є вектор потрібної ревізії.

    Пропущені речі рахуються за причинами (excluded). Речі з іншим статусом, ніж «доступна», передаються
    генератору разом зі статусом, і генератор їх не використовує. Підтверджене утеплення, сезони й f_max
    збираються окремо й мають пріоритет над довідником у правилах.
    """
    from ..engine import outfit_generator as og
    from wardrobe.models import Item

    rules = get_rules()
    by_name = {spec.name: spec for spec in rules.roles.values()}
    qs = (Item.objects.filter(profile=profile)
          .select_related("subcategory__category", "color", "embedding", "external_ref")
          .order_by("pk"))   # детермінований порядок: від нього залежить відтворювана вибірка кандидатів генератора
    w = Wardrobe([], {}, {}, {}, {})

    def skip(reason):
        w.excluded[reason] = w.excluded.get(reason, 0) + 1

    for item in qs:
        spec = by_name.get(item.subcategory.name)
        if spec is None:
            skip("підкатегорія не описана в таблиці ролей модуля")
            continue
        if not spec.in_generation:
            skip("підкатегорія не бере участі в образах")
            continue
        embedding = getattr(item, "embedding", None)
        if embedding is None:
            skip("немає вектора FashionCLIP")
            continue
        if embedding.revision != revision:
            w.revision_mismatch += 1
            skip("вектор іншої ревізії FashionCLIP")
            continue
        # Ідентифікатор для ядра: для імпортованих речей - item_id Polyvore (від рядкових ідентифікаторів залежить
        # відтворювана вибірка кандидатів генератора, тож результати збігаються з експериментами модуля).
        ref = getattr(item, "external_ref", None)
        key = ref.external_id if ref is not None else f"item-{item.pk}"
        status = "available" if item.status == STATUS_AVAILABLE else item.status
        w.items.append(og.make_item(key, spec, polyvore_type=embedding.polyvore_type, status=status))
        w.by_id[key] = item
        w.vectors[key] = embedding.as_array()
        if item.warmth is not None:
            w.confirmed_warmth[key] = int(item.warmth)
        override = {}
        seasons = confirmed_seasons(item)
        if seasons:
            override["seasons"] = seasons
        if item.formality_max is not None:
            override["f_max"] = int(item.formality_max)
        if override:
            w.overrides[key] = override
    return w
