"""Оцінювання капсул користувачами за шкалами від 1 до 5.

result_key - відбиток SHA-256 від параметрів формування (без назви, вилучених речей і службових полів)
та складу капсули з комплектами, ролями речей і погодними умовами.
Однаковому результату відповідає одна оцінка, зміненому результату - окрема оцінка.

Ключ записується в params чернетки та зберігається разом із капсулою.
За відсутності ключа він обчислюється зі збережених даних капсули (capsule_source).

Обов'язкова лише загальна оцінка. Пропущені шкали зберігаються як NULL і не враховуються
під час обчислення середніх значень. Власний знімок результату забезпечує збереження оцінки
після видалення капсули чи речі. Вибірки обмежені профілем власника.

Оцінки характеризують суб'єктивне сприйняття рекомендацій та не впливають на формування
капсул, модель C і персоналізацію. Оцінки ШІ зберігаються окремо в outfit_genai.capsule_eval,
а їх парне порівняння з оцінками користувачів виконується в ai_pairs.
"""
from __future__ import annotations

import hashlib
import json

from django.db import transaction

from .models import RATING_SCALE_FIELDS, Capsule, CapsuleRating, CapsuleRatingItem

# (поле, назва, питання для користувача); поля й порядок - як RATING_SCALE_FIELDS моделі.
SCALES = (
    ("overall", "Загальна оцінка", "Наскільки вам підходить ця капсула?"),
    ("weather_fit", "Погода / сезон", "Чи підходять речі до погоди чи сезону?"),
    ("purpose_fit", "Призначення", "Чи відповідає капсула меті: подорожі, роботі чи навчанню, особливій події?"),
    ("combinability", "Поєднуваність", "Чи добре речі поєднуються між собою?"),
    ("compactness", "Компактність", "Чи немає зайвих речей, чи зручно взяти таку кількість?"),
    ("sufficiency", "Достатність", "Чи вистачає образів і нічого не бракує?"),
)
assert tuple(s[0] for s in SCALES) == RATING_SCALE_FIELDS

KEY_IGNORED_PARAMS = ("title", "replace_id", "excluded", "result", "result_key", "version")   # не входять у відбиток
NEED_FIELDS = ("group", "season", "event", "venue_key", "formality", "t_min", "t_max")


class RatingError(ValueError):
    """Повідомлення для користувача."""


EMPTY_CAPSULE = "Капсула не містить жодного образу, тому її не можна оцінити."


def has_outfits(params) -> bool:
    """У результаті є хоча б один образ (params капсули чи чернетки). Порожній результат не оцінюється."""
    return bool(((params or {}).get("result") or {}).get("outfits"))


# ---------------------------------------------------------------------- відбиток результату
def _num(value):
    """Температура з округленням до 0.01: однаковий відбиток для значень із форми й з БД."""
    return None if value is None else round(float(value), 2)


def _normal_need(need: dict) -> dict:
    """Рядок комплекту для відбитка: поля NEED_FIELDS, день і впорядкований склад (річ, роль, знімність)."""
    out = {k: need.get(k) for k in NEED_FIELDS}
    out["t_min"], out["t_max"] = _num(out["t_min"]), _num(out["t_max"])
    out["day"] = str(need.get("day") or "")
    out["parts"] = sorted([int(p["pk"]), p["role"], bool(p["removable"])] for p in need.get("parts", []))
    return out


def result_key(params: dict, items: list, needs: list) -> str:
    """SHA-256 результату. params - як у Capsule.params; items - [{"pk", "acc"}]; needs - рядки комплектів
    із "parts". Порядок речей і рядків на ключ не впливає.
    """
    data = {
        "params": {k: v for k, v in sorted(params.items()) if k not in KEY_IGNORED_PARAMS},
        "items": sorted([int(i["pk"]), bool(i["acc"])] for i in items),
        "needs": sorted((_normal_need(n) for n in needs), key=lambda n: json.dumps(n, sort_keys=True, default=str)),
    }
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def draft_key(draft: dict) -> str:
    """Відбиток чернетки конструктора."""
    return result_key(draft["params"], draft["items"], draft["needs"])


def capsule_source(capsule: Capsule) -> dict:
    """Збережена капсула у форматі чернетки (лише поля, потрібні для оцінки)."""
    items = [{"pk": line.item_id, "acc": line.is_accessory} for line in capsule.lines.all()]
    needs = []
    for need in capsule.needs.prefetch_related("parts"):
        needs.append({"day": need.day.isoformat() if need.day else None, "group": need.group, "season": need.season,
                      "event": need.event, "venue_key": need.venue_key, "formality": need.formality,
                      "t_min": need.t_min, "t_max": need.t_max,
                      "parts": [{"pk": p.item_id, "role": p.role, "removable": p.removable} for p in need.parts.all()]})
    return {"params": capsule.params, "items": items, "needs": needs, "coverage": capsule.coverage,
            "total_needs": capsule.total_needs}


def capsule_key(capsule: Capsule) -> str:
    """Відбиток збереженої капсули: result_key з params або обчислений із її рядків."""
    key = (capsule.params or {}).get("result_key")
    return key or draft_key(capsule_source(capsule))


def find(profile, key):
    """Оцінка цього результату власниці або None."""
    return CapsuleRating.objects.filter(profile=profile, result_key=key).first()


# ---------------------------------------------------------------------- шкали
def clean_scores(data) -> dict:
    """Бали шкал з POST: overall обов'язкова, решта - ціле 1-5 або порожньо (None). Помилка - RatingError."""
    out = {}
    for name, label, _ in SCALES:
        raw = str(data.get(name) or "").strip()
        if not raw:
            if name == "overall":
                raise RatingError("Поставте загальну оцінку від 1 до 5.")
            out[name] = None
            continue
        try:
            value = int(raw)
        except ValueError:
            raise RatingError(f"«{label}»: оцінка має бути від 1 до 5.")
        if not 1 <= value <= 5:
            raise RatingError(f"«{label}»: оцінка має бути від 1 до 5.")
        out[name] = value
    return out


def scales_for(rating=None) -> list[dict]:
    """Шкали для шаблону з поточними значеннями (порожньо - не оцінено)."""
    return [{"name": name, "label": label, "question": question, "required": name == "overall",
             "value": getattr(rating, name, None) if rating else None} for name, label, question in SCALES]


# ---------------------------------------------------------------------- збереження
def _counts(source: dict) -> dict:
    """Кількості для знімка оцінки: речі, аксесуари, образи, комплекти й виконання вимог."""
    params = source["params"] or {}
    snap = params.get("result") or {}
    outfits = snap.get("outfits") or []
    reqs = snap.get("requirements") or []
    return {
        "items_count": sum(1 for i in source["items"] if not i["acc"]),
        "accessories_count": sum(1 for i in source["items"] if i["acc"]),
        "outfits_count": len(outfits),
        "kits_count": sum(len(o.get("variant_summaries") or o.get("contexts") or [None]) for o in outfits),
        "coverage": source.get("coverage", sum(min(r.get("achieved", 0), r.get("required", 0)) for r in reqs)),
        "total_needs": source.get("total_needs", sum(r.get("required", 0) for r in reqs)),
        "fully_covered": bool(snap.get("fully_covered")),
    }


def _context(source: dict) -> dict:
    """Параметри формування для знімка оцінки (рядки обрізаються до довжини полів моделі)."""
    p = source["params"] or {}
    kind = p.get("kind") or ""
    return {
        "kind": kind[:20], "variant": (p.get("travel_variant") or p.get("character") or "")[:20],
        "kind_label": ((p.get("result") or {}).get("kind_label") or "")[:120],
        "weather_mode": (p.get("weather_mode") or "")[:20], "season": (p.get("season") or "")[:10],
        "days": p.get("days") if p.get("weather_mode") == "forecast" else None,
        "outfits_requested": int(p.get("outfits") or 0),
        "dressy_event": (p.get("dressy_event") or "")[:30] if p.get("dressy") else "",
        "dressy_outfits": int(p.get("dressy_outfits") or 0) if p.get("dressy") else 0,
        "max_items": p.get("max_items") or None,
    }


def _snapshot(source: dict) -> dict:
    """JSON-знімок: параметри без вилучених речей і ключа та комплекти з речами, ролями й погодою."""
    params = {k: v for k, v in (source["params"] or {}).items() if k not in ("excluded", "result_key")}
    kits = [{"day": n.get("day"), "group": n.get("group"), "event": n.get("event"), "venue_key": n.get("venue_key"),
             "formality": n.get("formality"), "t_min": n.get("t_min"), "t_max": n.get("t_max"),
             "parts": [{"pk": p["pk"], "role": p["role"], "removable": bool(p["removable"])} for p in n["parts"]]}
            for n in source["needs"]]
    return {"params": params, "needs": kits}


def save_rating(profile, source: dict, key: str, data, *, capsule=None) -> tuple[CapsuleRating, bool]:
    """Нова оцінка результату або оновлення наявної. Повертає (оцінка, створено).

    Результат без образів не оцінюється. Наявна оцінка того самого ключа (заблокована на час транзакції)
    отримує нові бали, а знімок і склад не змінюються; якщо оцінку ще не прив'язано до капсули, прив'язується.
    Нова оцінка записує знімок, параметри, кількості й склад; речі беруться лише з гардероба цього профілю, для
    відсутньої речі в складі лишається позначка «річ видалено».
    """
    from wardrobe.models import Item
    if not has_outfits(source["params"]):
        raise RatingError(EMPTY_CAPSULE)
    scores = clean_scores(data)
    with transaction.atomic():
        rating = CapsuleRating.objects.select_for_update().filter(profile=profile, result_key=key).first()
        if rating is not None:
            for name, value in scores.items():
                setattr(rating, name, value)
            if capsule is not None and rating.capsule_id is None:
                rating.capsule = capsule
            rating.save()
            return rating, False
        pks = [int(i["pk"]) for i in source["items"]]
        items = Item.objects.filter(profile=profile, pk__in=pks).select_related("subcategory", "color").in_bulk()
        if not items:
            raise RatingError("Речей цієї капсули вже немає у вашому гардеробі: оцінити її неможливо.")
        rating = CapsuleRating.objects.create(profile=profile, result_key=key, capsule=capsule,
                                              snapshot=_snapshot(source), **_context(source), **_counts(source),
                                              **scores)
        lines = []
        for n, entry in enumerate(source["items"]):
            item = items.get(int(entry["pk"]))
            lines.append(CapsuleRatingItem(
                rating=rating, ordinal=n, item=item, item_ref=int(entry["pk"]), is_accessory=bool(entry["acc"]),
                subcategory_name=item.subcategory.name if item else "річ видалено",
                color_name=item.color.name if item and item.color else ""))
        CapsuleRatingItem.objects.bulk_create(lines)
    return rating, True


def link_saved(profile, capsule: Capsule):
    """Після збереження чи заміни капсули: оцінка саме цього результату прив'язується до капсули, оцінки попереднього
    результату заміненої капсули відв'язуються (лишаються в «Оцінених капсулах» зі своїм знімком)."""
    key = capsule_key(capsule)
    CapsuleRating.objects.filter(profile=profile, capsule=capsule).exclude(result_key=key).update(capsule=None)
    CapsuleRating.objects.filter(profile=profile, result_key=key).update(capsule=capsule)


# ---------------------------------------------------------------------- статистика
def statistics(profile) -> dict:
    """Статистика оцінок власниці: для кожної шкали - середнє й кількість відповідей (пропуск не рахується як 0),
    розподіл загальної оцінки, середні за видами капсул і кількість оцінок 4-5 (high).
    """
    ratings = list(CapsuleRating.objects.filter(profile=profile))
    total = len(ratings)
    criteria = []
    for name, label, _ in SCALES:
        values = [getattr(r, name) for r in ratings if getattr(r, name) is not None]
        criteria.append({"name": name, "label": label, "n": len(values),
                         "avg": sum(values) / len(values) if values else None})
    distribution = [(s, sum(1 for r in ratings if r.overall == s)) for s in range(5, 0, -1)]
    by_kind = []
    for kind, label in (("travel", "Подорож"), ("seasonal", "Сезонна")):
        values = [r.overall for r in ratings if r.kind == kind]
        if values:
            by_kind.append({"label": label, "n": len(values), "avg": sum(values) / len(values)})
    return {"total": total, "criteria": criteria, "distribution": distribution, "by_kind": by_kind,
            "high": sum(1 for r in ratings if r.overall >= 4)}


def ai_pairs(ai_rows, *, since=None) -> dict:
    """Парне порівняння оцінок користувачів і ШІ для сторінки оцінених капсул
    та адміністративної статистики. Лише читання БД.

    ai_rows - останні успішні оцінки ШІ для кожного оціненого результату,
    отримані поточною моделлю за порівнянними версіями інструкції.

    Для кожного критерію враховуються лише пари з наявними балами користувача
    на момент запиту (user_*) та ШІ. Відсутні оцінки не прирівнюються до нуля.
    Розрахунки виконуються засобами outfits.rating_pairs.

    since - нижня часова межа для додаткового підрахунку пар загальної оцінки
    за датою запиту до ШІ.
    """
    from outfits.rating_pairs import by_criteria
    rows = [r for r in ai_rows if r.user_overall is not None]
    names = [name for name, _, _ in SCALES]
    labels = {name: label for name, label, _ in SCALES}
    criteria = by_criteria(rows, names, lambda r, n: getattr(r, f"user_{n}"), lambda r, n: getattr(r, n))
    paired = [r for r in rows if any(getattr(r, f"user_{n}") is not None and getattr(r, n) is not None for n in names)]
    out = {"total": len(rows), "not_assessable": sum(r.overall is None for r in rows),
           "criteria": [{"label": labels[c["name"]], **c} for c in criteria],
           "users": len({getattr(r, "profile_id", None) for r in paired})}
    if since is not None:
        out["overall_since"] = sum(1 for r in rows if r.overall is not None and r.requested_at >= since)
    return out
