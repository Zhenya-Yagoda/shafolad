"""Оцінювання показаних рекомендацій: підписані дані картки, стабільний ключ ідентичності, збереження й статистика.

Оцінки - дані для відгуків і аналізу. Ранжування сторінки «Образи» читає їх лише через feedback.py
(зворотний зв'язок, перемикач rating_feedback у ranking.json); модель C, генератор і жорсткі правила - ні.

Ключ ідентичності: SHA-256 від нормалізованих умов рекомендації (дата, подія, місце, формальність, T_min, T_max,
дощ, сніг), стратегії й відсортованого складу (річ, роль). Позиція й оцінка моделі C до ключа не входять. Однакові
дані в різному текстовому поданні (5 і "5.0", "C" і "c", інший порядок речей) дають той самий ключ.

Дані картки підписуються на сервері (django.core.signing) і разом із id профілю повертаються під час збереження,
тож користувач не може підмінити склад чи умови рекомендації. Шкали: overall обов'язкова, решта необов'язкові,
усі від 1 до 5.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date

from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q

from wardrobe.models import Item

from .models import OutfitRating, OutfitRatingItem

SALT = "outfits.rating"               # сіль підпису даних картки
MAX_AGE = 7 * 24 * 3600               # строк дії підписаних даних картки, с
CRITERIA = (("overall", "Загальна оцінка"), ("weather_fit", "Відповідність погоді"),
            ("occasion_fit", "Відповідність події"), ("look", "Поєднання речей"))
STRATEGY_LABELS = {"C": "За сумісністю", "P": "Для вас", "": "Інші"}


class RatingError(ValueError):
    """Оцінку не можна зберегти: повідомлення показується користувачеві."""


# ---------------------------------------------------------------- нормалізація й ключ
def _num(value):
    """Число, округлене до 0,1 (температура), або None для порожнього значення."""
    if value is None or value == "":
        return None
    x = float(value)
    if not math.isfinite(x):
        raise RatingError("Некоректне число в даних рекомендації.")
    x = round(x, 1) + 0.0                  # -0.0 -> 0.0
    return x


def _int(value):
    """Ціле число або None для порожнього значення."""
    if value is None or value == "":
        return None
    return int(float(value))


def _bool(value):
    """True / False або None для порожнього значення; рядки «1», «true», «так» - True."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "так")
    return bool(value)


def _day(value):
    """Дата в ISO-форматі."""
    return value.isoformat() if isinstance(value, date) else date.fromisoformat(str(value).strip()).isoformat()


def normalize(payload: dict) -> dict:
    """Подання даних рекомендації (те саме для будь-якого текстового запису однакових значень).

    Склад - відсортовані унікальні пари (річ, роль). Пошкоджені дані - RatingError.
    """
    try:
        items = sorted({(int(pk), str(role).strip()) for pk, role in payload["items"]})
        strategy = (payload.get("strategy") or "").strip().upper()
        if strategy not in ("", "C", "P"):
            raise RatingError("Невідома стратегія ранжування.")
        return {
            "day": _day(payload["day"]),
            "event": str(payload["event"]).strip(),
            "venue_key": (payload.get("venue_key") or "").strip(),
            "formality": _int(payload.get("formality")),
            "t_min": _num(payload.get("t_min")),
            "t_max": _num(payload.get("t_max")),
            "rain": _bool(payload.get("rain")),
            "snow": _bool(payload.get("snow")),
            "strategy": strategy,
            "items": [[pk, role] for pk, role in items],
        }
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, RatingError):
            raise
        raise RatingError("Дані рекомендації пошкоджено. Оновіть сторінку.") from exc


def identity_key(payload: dict) -> str:
    """SHA-256 канонічного JSON нормалізованих даних."""
    canon = json.dumps(normalize(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- підписані дані картки
def card_payload(profile, outfit, *, day, event, venue_key, formality, t_min, t_max, rain, snow):
    """Дані картки образу для оцінювання: профіль, умови рекомендації, стратегія, позиція, логіт і склад."""
    keys = outfit.keys or {}
    return {
        "u": profile.pk, "day": day.isoformat(), "event": event, "venue_key": venue_key or "",
        "formality": formality, "t_min": t_min, "t_max": t_max, "rain": rain, "snow": snow,
        "strategy": keys.get("stream", ""), "position": outfit.position, "rank": outfit.rank,
        "logit": round(float(outfit.logit), 6),
        "items": [[p.item.pk, p.role] for p in outfit.items],
        # знімні шари для дороги (лише для допоміжної оцінки ШІ; до ключа ідентичності не входять)
        "removable": [p.item.pk for p in outfit.items if getattr(p, "removable", False)],
    }


def sign(payload: dict) -> str:
    """Підписаний і стиснений рядок даних картки."""
    return signing.dumps(payload, salt=SALT, compress=True)


def unsign(token: str, profile) -> dict:
    """Перевіряє підпис, строк дії (MAX_AGE) і власника; помилки - RatingError з текстом для користувача."""
    try:
        payload = signing.loads(token or "", salt=SALT, max_age=MAX_AGE)
    except signing.SignatureExpired as exc:
        raise RatingError("Ця рекомендація застаріла (понад 7 днів). Підберіть образи знову й оцініть.") from exc
    except signing.BadSignature as exc:
        raise RatingError("Дані рекомендації не пройшли перевірку. Оновіть сторінку.") from exc
    if payload.get("u") != profile.pk:
        raise RatingError("Ця рекомендація належить іншому профілю.")
    return payload


# ---------------------------------------------------------------- оцінки
def clean_scores(data, has_temperature: bool) -> dict:
    """overall - обов'язково 1-5; решта - порожньо або 1-5; відповідність погоді лише за наявної температури."""
    out = {}
    for name, label in CRITERIA:
        raw = data.get(name)
        if raw in (None, "", "0"):
            value = None
        else:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise RatingError(f"{label}: оберіть від 1 до 5 зірок.")
            if not 1 <= value <= 5:
                raise RatingError(f"{label}: оберіть від 1 до 5 зірок.")
        out[name] = value
    if out["overall"] is None:
        raise RatingError("Поставте загальну оцінку від 1 до 5 зірок.")
    if out["weather_fit"] is not None and not has_temperature:
        raise RatingError("Відповідність погоді оцінюється лише тоді, коли для підбору була задана температура.")
    return out


def _find(profile, key):
    """Наявна оцінка з тим самим ключем, заблокована до кінця транзакції (select_for_update)."""
    return OutfitRating.objects.select_for_update().filter(profile=profile, identity_key=key).first()


def save_from_card(profile, payload: dict, data) -> tuple[OutfitRating, bool]:
    """Створює оцінку показаної рекомендації або оновлює наявну з тим самим ключем. Повертає (оцінка, створено).

    Під час створення всі речі мають існувати й належати профілю; склад, контекст, стратегія, позиція й оцінка
    моделі записуються один раз. Повторне чи одночасне збереження з тим самим ключем оновлює лише шкали:
    унікальність (user_id, identity_key) гарантує база даних, а конфлікт вставки обробляється повторною спробою
    (вона вже знаходить створений запис і оновлює його).
    """
    norm = normalize(payload)
    key = identity_key(payload)
    scores = clean_scores(data, norm["t_min"] is not None)
    for attempt in range(2):
        try:
            with transaction.atomic():
                rating = _find(profile, key)
                if rating is not None:
                    for name, value in scores.items():
                        setattr(rating, name, value)
                    rating.save(update_fields=[n for n, _ in CRITERIA] + ["updated_at"])
                    return rating, False
                pks = [pk for pk, _ in norm["items"]]
                items = {i.pk: i for i in Item.objects.filter(profile=profile, pk__in=pks)
                         .select_related("subcategory", "color")}
                if not pks or len(items) != len(set(pks)):
                    raise RatingError("Частини речей цього образу вже немає в гардеробі, тому новий образ "
                                      "оцінити не можна.")
                rating = OutfitRating.objects.create(
                    profile=profile, identity_key=key, day=date.fromisoformat(norm["day"]), event=norm["event"],
                    venue_key=norm["venue_key"], formality=norm["formality"], t_min=norm["t_min"],
                    t_max=norm["t_max"], rain=norm["rain"], snow=norm["snow"], strategy=norm["strategy"],
                    position=_int(payload.get("position")), rank=_int(payload.get("rank")) or 0,
                    model_logit=float(payload.get("logit") or 0.0), **scores)
                OutfitRatingItem.objects.bulk_create([
                    OutfitRatingItem(rating=rating, ordinal=k, item=items[pk], item_ref=pk, role=role,
                                     subcategory_name=items[pk].subcategory.name,
                                     color_name=items[pk].color.name if items[pk].color else "")
                    for k, (pk, role) in enumerate(payload_items_in_order(payload, norm))])
                return rating, True
        except IntegrityError:
            if attempt:                     # друга невдача - не через гонку, а справжня помилка даних
                raise
    raise RuntimeError("недосяжно")


def payload_items_in_order(payload, norm):
    """Склад у порядку картки (для відображення); дублікати відкинуто, як у нормалізованому ключі."""
    seen, out = set(), []
    for pk, role in payload["items"]:
        pair = (int(pk), str(role).strip())
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def update_scores(rating: OutfitRating, data) -> OutfitRating:
    """Редагування збереженої оцінки: лише шкали.

    Склад і умови рекомендації не змінюються й не перевіряються повторно, тож редагування працює й тоді, коли
    частину речей уже видалено.
    """
    scores = clean_scores(data, rating.t_min is not None)
    for name, value in scores.items():
        setattr(rating, name, value)
    rating.save(update_fields=[n for n, _ in CRITERIA] + ["updated_at"])
    return rating


# ---------------------------------------------------------------- статистика
def statistics(profile) -> dict:
    """Лише збережені оцінки (по одній на рекомендацію): кількість, середні, розподіл, частка 4-5, стратегії."""
    qs = OutfitRating.objects.filter(profile=profile)
    total = qs.count()
    agg = qs.aggregate(**{f"{n}_avg": Avg(n) for n, _ in CRITERIA},
                       **{f"{n}_n": Count("id", filter=Q(**{f"{n}__isnull": False})) for n, _ in CRITERIA},
                       high=Count("id", filter=Q(overall__gte=4)))
    dist = {k: 0 for k in range(1, 6)}
    for row in qs.values("overall").annotate(n=Count("id")):
        dist[row["overall"]] = row["n"]
    strategies = []
    for row in qs.values("strategy").annotate(n=Count("id"), avg=Avg("overall")).order_by("strategy"):
        strategies.append({"code": row["strategy"], "label": STRATEGY_LABELS.get(row["strategy"], row["strategy"]),
                           "n": row["n"], "avg": row["avg"]})
    order = {"C": 0, "P": 1, "": 2}
    strategies.sort(key=lambda s: order.get(s["code"], 3))
    return {
        "total": total,
        "overall_avg": agg["overall_avg"],
        "high": agg["high"], "high_share": (agg["high"] / total) if total else None,
        "distribution": [(k, dist[k], (dist[k] / total) if total else 0) for k in range(5, 0, -1)],
        "criteria": [{"name": n, "label": label, "avg": agg[f"{n}_avg"], "n": agg[f"{n}_n"]} for n, label in CRITERIA],
        "strategies": strategies,
    }
