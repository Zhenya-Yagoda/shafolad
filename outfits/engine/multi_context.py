"""Поєднання правил за умовами використання одягу для формування одного образу на кілька подій дня.

Для кожної події образ перевіряється з урахуванням її умов:
- надворі та у приміщенні з дорогою перевіряється повний образ. У режимі travel погодні перевірки
  поширюються на взуття та знімні речі, а верхній одяг не враховується при визначенні формальності;
- у приміщенні без дороги знімні речі вважаються знятими, якщо вони використовуються на інших
  подіях групи. Якщо жодна подія не передбачає їх використання, діють звичайні обмеження.

Аксесуари, виключені для певної події (cr.event_excluded), обробляються аналогічно.
Наприклад, у групі подій «Дім» і «Робота» сумка допустима, якщо її дозволено для роботи.
Для групи лише з подіями «Дім» сумка виключається.

Функція combine повертає об'єкт Constraints, що забезпечує сумісність із чинним генератором:
- role_filter: знімна річ має використовуватися хоча б на одній події та відповідати правилам
  усіх подій, на яких вона використовується. Незнімна річ має відповідати правилам кожної події;
- require_slots: об'єднання обов'язкових ролей усіх подій;
- candidate_filter, violations, explain, passed: перевірки та пояснення для кожної події
  з урахуванням відповідного складу образу.

Для однієї події результати відповідають її власним обмеженням.
Класи температури, погодний режим та role_reasons визначаються окремо для кожної події (Part).
Нові правила формування образів не вводяться.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from . import context_rules as cr
from .outfit_generator import Candidate, Item


@dataclass
class Part:
    """Одна подія групи: умови використання, її обмеження й назва для пояснень."""
    ctx: cr.ContextInput
    constraints: cr.Constraints
    label: str


def wears_removable(ctx: cr.ContextInput, cfg: dict) -> bool:
    """Чи вдягнені на події знімні речі: усе, крім приміщення без дороги (за тією самою умовою, що й у правилах)."""
    venue_rules = bool({k: bool(v) for k, v in cfg.get("features", {}).items()}.get("removable_by_venue"))
    return not (venue_rules and ctx.venue == "indoor" and not ctx.commute)


def event_view(candidate: Candidate, ctx: cr.ContextInput, cfg: dict, strip: bool = True) -> Candidate:
    """Образ, як його носять на цій події: без знімних речей, якщо їх тут не вдягають, і без аксесуарів,
    яких не носять на цій ситуації.

    strip=False - група без подій, що вдягають знімні речі: знімні речі не зрізаються (для групи їх і так
    забороняє фільтр ролей, а правила події самі пояснюють їх наявність).
    """
    drop_removable = strip and not wears_removable(ctx, cfg)
    if not drop_removable and not cr.event_excluded_groups(ctx, cfg):
        return candidate
    kept = [(i, r) for i, r in zip(candidate.items, candidate.roles)
            if not (drop_removable and cr.is_removable(i, r, cfg)) and not cr.event_excluded(i, r, ctx, cfg)]
    if len(kept) == len(candidate.items):
        return candidate
    return Candidate(candidate.structure, tuple(i for i, _ in kept), tuple(r for _, r in kept))


def _role_ok(part: Part, item: Item, role: str) -> bool:
    """Чи пропускає фільтр ролей події річ у цій ролі (без фільтра - так)."""
    f = part.constraints.role_filter
    return f is None or f(item, role)


def accepted_by(part: Part, item: Item, role: str, cfg: dict) -> bool | None:
    """Рішення події щодо речі в ролі: True / False або None, якщо подія цю річ не носить.

    None - знімна річ у приміщенні без дороги або аксесуар, якого не носять на цій ситуації.
    """
    if cr.is_removable(item, role, cfg) and not wears_removable(part.ctx, cfg):
        return None
    if cr.event_excluded(item, role, part.ctx, cfg):
        return None
    return _role_ok(part, item, role)


def combine(parts: Sequence[Part], cfg: dict) -> cr.Constraints:
    """Поєднані обмеження групи подій (правила поєднання - в описі модуля)."""
    if not parts:
        raise ValueError("Потрібна хоча б одна подія.")
    parts = list(parts)
    strip = any(wears_removable(p.ctx, cfg) for p in parts)

    def role_filter(item: Item, role: str) -> bool:
        decisions = [accepted_by(p, item, role, cfg) for p in parts]
        worn = [d for d in decisions if d is not None]
        return bool(worn) and all(worn)

    def candidate_filter(c: Candidate) -> bool:
        for p in parts:
            f = p.constraints.candidate_filter
            if f is not None and not f(event_view(c, p.ctx, cfg, strip)):
                return False
        return True

    def labelled(name: str) -> Callable[[Candidate], list[str]]:
        def collect(c: Candidate) -> list[str]:
            out = []
            for p in parts:
                fn = getattr(p.constraints, name)
                if fn is None:
                    continue
                lines = fn(event_view(c, p.ctx, cfg, strip))
                out += [f"{p.label}: {line}" for line in lines] if len(parts) > 1 else list(lines)
            return out
        return collect

    require = frozenset().union(*[p.constraints.require_slots for p in parts])
    active = []
    for p in parts:
        active += [f"{p.label}: {a}" for a in p.constraints.active] if len(parts) > 1 else list(p.constraints.active)
    has_passed = any(p.constraints.passed is not None for p in parts)
    has_user = any(p.constraints.explain_user is not None for p in parts)
    return cr.Constraints(parts[0].ctx, role_filter, require, candidate_filter, labelled("explain"),
                          labelled("violations"), active, None, None, labelled("passed") if has_passed else None,
                          labelled("explain_user") if has_user else None)


def rejecting_events(parts: Sequence[Part], item: Item, roles: Sequence[str], cfg: dict) -> list[str]:
    """Назви подій, правила яких не приймають річ у жодній з указаних ролей (для пояснення побажання)."""
    out = []
    for p in parts:
        decisions = [accepted_by(p, item, r, cfg) for r in roles]
        if decisions and all(d is False for d in decisions):
            out.append(p.label)
    return out


def role_reasons(part: Part, item: Item, role: str) -> list[str]:
    """Причини, з яких правила події не приймають річ у ролі (лише для пояснення; рішення - accepted_by).

    Порожньо, якщо подія річ приймає або не носить.
    """
    fn = part.constraints.role_reasons
    return list(fn(item, role)) if fn is not None else []


def rejection_details(parts: Sequence[Part], item: Item, roles: Sequence[str], cfg: dict) -> list[tuple[str, list[str]]]:
    """Для тих самих подій, що й rejecting_events: чому подія не приймає річ у жодній з ролей.

    Повертає [(назва події, причини без повторів у порядку перевірок правил)].
    """
    out = []
    for p in parts:
        decisions = [accepted_by(p, item, r, cfg) for r in roles]
        if decisions and all(d is False for d in decisions):
            reasons = []
            for r in roles:
                for text in role_reasons(p, item, r):
                    if text not in reasons:
                        reasons.append(text)
            out.append((p.label, reasons))
    return out


def group_strips(parts: Sequence[Part], cfg: dict) -> bool:
    """Чи зрізаються знімні речі для подій без дороги: лише коли їх вдягає хоча б одна подія групи."""
    return any(wears_removable(p.ctx, cfg) for p in parts)


def conflicts(items: Sequence[Item], parts: Sequence[Part], cfg: dict, roles: Sequence[str]) -> list[tuple[str, str, str]]:
    """Пояснення для ролей без жодної спільної речі: [(роль, подія_a, подія_b)].

    - обов'язковий шар (require_slots), який одна подія вимагає, а інша не допускає жодної речі: (роль, хто вимагає,
      хто не допускає);
    - роль, для якої подія сама не має речей: (роль, подія, "");
    - пара подій з порожнім перетином допустимих речей: (роль, подія_i, подія_j);
    - три й більше подій без спільної речі, хоча кожна пара її має: (роль, "подія, подія, ...", "").
    """
    out = []
    pool = [i for i in items if i.status == "available"]
    for role in roles:
        allowed = []
        for p in parts:
            ok = set()
            for item in pool:
                if role not in item.roles:
                    continue
                d = accepted_by(p, item, role, cfg)
                if d is None or d:
                    ok.add(item.id)
            allowed.append(ok)
        requiring = [p for p in parts if role in p.constraints.require_slots]
        empty = [p for p, ok in zip(parts, allowed) if not ok]
        if requiring and empty:
            for e in empty:
                req = next((q for q in requiring if q is not e), None)
                out.append((role, req.label, e.label) if req is not None else (role, e.label, ""))
            continue
        if empty:
            out += [(role, e.label, "") for e in empty]
            continue
        found = False
        for i in range(len(parts)):
            for j in range(i + 1, len(parts)):
                if not (allowed[i] & allowed[j]):
                    out.append((role, parts[i].label, parts[j].label))
                    found = True
        if not found and len(parts) > 2 and not set.intersection(*allowed):
            out.append((role, ", ".join(p.label for p in parts), ""))
    return out
