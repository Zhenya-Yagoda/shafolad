"""Формування денного плану з викликом run_group для кожної групи подій. Без запису в БД та кешування.

Групування: основна група містить усі враховані події без позначки «окремий образ».
Кожна позначена подія утворює окрему групу. Якщо хоча б для однієї події групи відсутні необхідні
дані про місце або температуру, підбір не виконується. Ключ групи - відсортовані id подій.

Окремий образ: перевага в порядку відображення надається варіанту з основою, відмінною від основного
образу дня. Верхній одяг, взуття й аксесуари можуть повторюватися. Змінюється лише порядок показу
результатів run_group, без зміни правил, моделі C та ранжування. За відсутності такого варіанта
серед підібраних образів порядок зберігається.

Слоти підтвердження: "main" для основного образу, "event-<id>" для окремого.
Під час формування плану на кілька днів підтверджені слоти пропускаються (skip_slots),
а непідтверджені групи підбираються. Якщо основний образ підтверджено, він використовується
для порівняння з окремим образом (main_reference).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import context as ctx_service


@dataclass
class GroupPlan:
    """Група подій дня: події з умовами, результат run_group і пояснення для сторінки."""
    key: str                                   # "12-15-17"
    events: list                               # [EventContext]
    separate: bool
    result: object | None = None               # GroupResult або None (не планувалася)
    blocked: list = field(default_factory=list)   # причини, чому група не планувалася
    preference_label: str = ""
    order_note: str = ""                       # пояснення порядку для окремого образу
    slot: str = ""                             # "main" або "event-<id>"
    skipped_confirmed: bool = False            # не підбиралася: слот уже має підтверджений образ
    not_run: bool = False                      # не підбиралася (підтверджений слот або підбір не запитано)


@dataclass
class DayPlan:
    """Групи одного дня, невраховані події й час підбору."""
    day: object
    groups: list = field(default_factory=list)
    skipped: list = field(default_factory=list)   # невраховані події
    seconds: float = 0.0


def group_key(events) -> str:
    return "-".join(str(pk) for pk in sorted(e.pk for e in events))


def slot_for(members, separate) -> str:
    return f"event-{members[0].pk}" if separate else "main"


def split_groups(events):
    """[(події, окремий)] у порядку часу: спершу основна група, далі окремі."""
    included = [e for e in events if e.included]
    main = [e for e in included if not e.separate_outfit]
    groups = [(main, False)] if main else []
    groups += [([e], True) for e in included if e.separate_outfit]
    return groups


BASE_ROLES = ("top", "bottom", "full_body")


def base_of(outfit) -> frozenset:
    """Основа образу: пари (річ, роль) верху, низу й суцільного одягу."""
    return frozenset((p.item.pk, p.role) for p in outfit.items if p.role in BASE_ROLES)


def prefer_different_base(group, main_outfit) -> None:
    """Для окремого образу - першим варіант з іншою основою, ніж рекомендований основний образ дня."""
    outfits = group.result.outfits if group.result is not None else []
    if not outfits or main_outfit is None:
        return
    main = base_of(main_outfit)
    if base_of(outfits[0]) != main:
        return
    k = next((i for i, o in enumerate(outfits) if base_of(o) != main), None)
    if k is None:
        group.order_note = ("Серед підібраних варіантів немає образу з іншою основою, ніж основний образ дня. "
                            "Щоб отримати інший образ, спробуйте побажання (наприклад, «лише сукня» або конкретну "
                            "річ).")
        return
    outfits.insert(0, outfits.pop(k))
    group.order_note = "Першим показано варіант з іншою основою, ніж основний образ дня."


def plan_day(profile, day, events, *, preferences=None, run_group=None, forecast=None, skip_slots=frozenset(),
             main_reference=None, only_slots=None) -> DayPlan:
    """events - PlannerEvent цього дня (вже відфільтровані за власником). preferences - {ключ групи: Preference}.
    skip_slots - слоти з підтвердженим образом, які не підбираються; only_slots - якщо задано, підбираються лише ці
    слоти (порожня множина - лише склад груп, без підбору й погоди); main_reference - підтверджений основний образ
    (об'єкт з items[.item, .role]) для порядку окремих образів. run_group і forecast - для тестів."""
    from outfits.services.recommendation import event_options
    if run_group is None:
        from outfits.services.day_outfits import run_group
    started = time.perf_counter()
    preferences = preferences or {}
    by_code = {e["code"]: e for e in event_options()}
    plan = DayPlan(day, skipped=[e for e in events if not e.included])
    for members, separate in split_groups([e for e in events if e.day == day]):
        slot = slot_for(members, separate)
        if slot in skip_slots or (only_slots is not None and slot not in only_slots):
            # без підбору й без запиту погоди: підтверджений слот або підбір для нього не запитано
            contexts = [ctx_service.EventContext(e, None, ctx_service.WEATHER_UNAVAILABLE) for e in members]
            plan.groups.append(GroupPlan(group_key(members), contexts, separate, slot=slot,
                                         skipped_confirmed=slot in skip_slots, not_run=True))
            continue
        contexts = [ctx_service.build(e, profile, by_code, forecast=forecast) for e in members]
        g = GroupPlan(group_key(members), contexts, separate, slot=slot)
        g.blocked = [f"«{c.event.title}»: {c.problem}" for c in contexts if c.group_event is None]
        if not g.blocked:
            pref = preferences.get(g.key)
            g.result = run_group(profile, [c.group_event for c in contexts], preference=pref)
        plan.groups.append(g)
    main = next((g for g in plan.groups if not g.separate), None)
    main_outfit = main.result.outfits[0] if main and main.result is not None and main.result.outfits else None
    if main_reference is not None:
        main_outfit = main_reference
    for g in plan.groups:
        if g.separate:
            prefer_different_base(g, main_outfit)
    plan.seconds = time.perf_counter() - started
    return plan
