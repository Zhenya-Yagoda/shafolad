"""Збереження капсул: чернетка сформованого результату в сесії → знімок у PostgreSQL.

Під час збереження нічого не перераховується: записується саме показаний результат (речі, комплекти з точними
ролями й знімністю, умови події й погода кожного комплекту). Заміна попередньої капсули - одна транзакція після
підтвердження. Перед записом перевіряється, що всі речі чернетки належать профілю й ще існують.
"""
from __future__ import annotations

import secrets

from django.db import transaction
from django.utils.html import format_html

from .models import Capsule, CapsuleItem, CapsuleNeed, CapsuleOutfitItem

SESSION_KEY = "capsule_drafts"
MAX_DRAFTS = 3                       # скільки останніх чернеток зберігається в сесії


class CapsuleSaveError(Exception):
    """Чернетку не можна зберегти (текст показується користувачу)."""
    pass


def put_draft(session, draft):
    """Зберігає чернетку в сесії під випадковим токеном; найстаріші понад MAX_DRAFTS вилучаються."""
    drafts = session.get(SESSION_KEY, {})
    token = secrets.token_urlsafe(12)
    drafts[token] = draft
    for old in list(drafts)[:-MAX_DRAFTS]:
        drafts.pop(old, None)
    session[SESSION_KEY] = drafts
    session.modified = True
    return token


def get_draft(session, token):
    """Чернетка цієї сесії за токеном або None (чернетки інших сесій недоступні)."""
    return session.get(SESSION_KEY, {}).get(token)


def _owned_items(profile, draft):
    """Речі чернетки - лише з гардероба цього профілю й усі наявні (інакше результат уже неактуальний)."""
    from wardrobe.models import Item
    pks = {i["pk"] for i in draft["items"]} | {p["pk"] for n in draft["needs"] for p in n["parts"]}
    items = {it.pk: it for it in Item.objects.filter(profile=profile, pk__in=pks)
             .select_related("subcategory__category", "color")}
    if len(items) != len(pks):
        raise CapsuleSaveError("Частини речей уже немає у вашому гардеробі: сформуйте капсулу знову.")
    return items


def _capsule_fields(draft, title):
    """Поля Capsule з чернетки; порожня назва - автоматична назва чернетки."""
    return {"title": (title or draft["title"])[:120], "scenario": draft["scenario"],
            "purpose": draft.get("purpose", ""), "season": draft.get("season", ""),
            "date_from": draft["date_from"], "date_to": draft["date_to"], "location_name": draft["location_name"],
            "weather_mode": draft["weather_mode"], "weather_note": draft["weather_note"],
            "max_items": draft["max_items"], "params": draft["params"], "coverage": draft["coverage"],
            "total_needs": draft["total_needs"], "notes": draft["notes"]}


def _need_fields(pos, nd):
    """Поля CapsuleNeed для рядка чернетки з позицією pos."""
    return {"position": pos, "day": nd["day"], "group": nd.get("group"), "season": nd.get("season", ""),
            "condition_label": nd.get("condition", "")[:200], "event": nd["event"], "venue": nd["venue"],
            "venue_key": nd["venue_key"], "formality": nd["formality"], "t_min": nd["t_min"], "t_max": nd["t_max"],
            "covered": nd["covered"], "reason": nd["reason"][:300], "logit": nd["logit"]}


def save_draft(profile, draft, *, title, replace=None):
    """Записує чернетку як нову капсулу або (replace - капсула власника) замінює нею попередню в одній транзакції.

    Під час заміни попередні рядки й речі капсули видаляються й записуються заново; якщо запис переривається,
    транзакція відкочується й попередня капсула лишається без змін.
    """
    items = _owned_items(profile, draft)
    if replace is not None and replace.profile_id != profile.pk:
        raise CapsuleSaveError("Капсулу не знайдено.")
    with transaction.atomic():
        fields = _capsule_fields(draft, title)
        if replace is not None:
            capsule = Capsule.objects.select_for_update().get(pk=replace.pk, profile=profile)
            capsule.needs.all().delete()               # каскадно - речі образів
            capsule.lines.all().delete()
            for k, v in fields.items():
                setattr(capsule, k, v)
            capsule.save()
        else:
            capsule = Capsule.objects.create(profile=profile, **fields)
        CapsuleItem.objects.bulk_create([CapsuleItem(capsule=capsule, item=items[i["pk"]], profile=profile,
                                                     is_accessory=i["acc"], position=n)
                                         for n, i in enumerate(draft["items"])])
        for pos, nd in enumerate(draft["needs"]):
            need = CapsuleNeed.objects.create(capsule=capsule, profile=profile, **_need_fields(pos, nd))
            CapsuleOutfitItem.objects.bulk_create([
                CapsuleOutfitItem(need=need, item=items[p["pk"]], profile=profile, role=p["role"],
                                  removable=p["removable"], position=n) for n, p in enumerate(nd["parts"])])
    return capsule


def _as_stored(obj):
    """Значення полів у тих типах, які повертає БД (дата з рядка ISO тощо), - без запису."""
    for field in obj._meta.concrete_fields:
        if not field.is_relation and getattr(field, "column", None):
            setattr(obj, field.attname, field.to_python(getattr(obj, field.attname)))
    return obj


def draft_preview(profile, draft):
    """Чернетка як незбережена капсула: (Capsule, [CapsuleItem], [(CapsuleNeed, [CapsuleOutfitItem])]) - ті самі
    поля й порядок, що записав би save_draft, але лише в пам'яті: без запису в БД, сигналів і операцій із файлами.
    Для показу й підготовки запиту оцінки ШІ (services_v3.universal_view_from).
    """
    items = _owned_items(profile, draft)
    capsule = _as_stored(Capsule(profile=profile, **_capsule_fields(draft, "")))
    lines = [_as_stored(CapsuleItem(capsule=capsule, item=items[i["pk"]], profile=profile, is_accessory=i["acc"],
                                    position=n)) for n, i in enumerate(draft["items"])]
    needs = []
    for pos, nd in enumerate(draft["needs"]):
        need = _as_stored(CapsuleNeed(capsule=capsule, profile=profile, **_need_fields(pos, nd)))
        needs.append((need, [_as_stored(CapsuleOutfitItem(need=need, item=items[p["pk"]], profile=profile,
                                                          role=p["role"], removable=p["removable"], position=n))
                             for n, p in enumerate(nd["parts"])]))
    return capsule, lines, needs


def protected_capsules_message(exc):
    """Повідомлення для видалення речі: назви капсул із посиланнями (з ProtectedError, без залежності гардероба)."""
    capsules = {}
    for obj in getattr(exc, "protected_objects", ()):
        cap = getattr(obj, "capsule", None)
        if isinstance(cap, Capsule):
            capsules[cap.pk] = cap
    if not capsules:
        return None
    links = format_html(", ".join(['<a href="{}">{}</a>'] * len(capsules)),
                        *[x for c in capsules.values() for x in (c.get_absolute_url(), c.title)])
    return format_html("Річ входить до збережених капсул: {}. Видаліть капсулу або сформуйте її знову без цієї речі, "
                       "щоб видалити річ.", links)
