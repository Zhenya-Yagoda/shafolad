"""Підтвердження, заміна, скасування та перевірка актуальності запланованих образів.

Поточна рекомендація не зберігається. Підтверджений образ записується як PlannedOutfit лише за явною
дією користувача. Модуль не читає та не створює записів фактичного використання одягу (WearRecord).

Підтвердження: для кожної картки формується підписаний токен (django.core.signing, TOKEN_MAX_AGE),
що містить власника, дату, слот, ключ групи, знімки подій, склад образу, ранг, позицію показу,
стратегію C/P, побажання та умови подій. Підпис забезпечує контроль цілісності, але не конфіденційність.

Сервер перевіряє підпис, строк дії токена, власника, дату (сьогодні або майбутні дні), актуальність
групи та параметрів подій, належність і доступність речей, відповідність складу правилам за умовами
рекомендації. Збереження виконується в одній транзакції.
За наявності плану в слоті виникає ReplaceNeeded. Заміна потребує явної згоди та номера наявного плану.
Повторення комплекту в різні дні дозволене. Автоматичне оновлення підтверджених образів не виконується.

Перевірка актуальності (check) визначає допустимість збереженого комплекту без запуску генератора
та моделі C:
- швидка перевірка: склад групи, параметри подій і стан речей за даними БД, без запиту погоди;
- поглиблена перевірка (deep): поточні умови подій та поєднані обмеження
  (multi_context.combine, accepts / violations). Виконується за запитом користувача.

Результат поглибленої перевірки зберігається через save_check та поєднується зі швидкою перевіркою
через effective. Пріоритет станів: review (є причини невідповідності), unchecked (перевірка неможлива),
ok (порушень не виявлено). Зміна прогнозу без порушення правил має інформаційний характер.
Перевірка не змінює склад підтвердженого образу.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..models import (PLAN_ALTERNATIVE, PLAN_RECOMMENDED, REVIEW_NEEDED, REVIEW_OK, REVIEW_UNCHECKED,
                      PlannedOutfit, PlannedOutfitEvent, PlannedOutfitItem, PlannerEvent)
from . import context as ctx_service
from .planning import group_key, slot_for, split_groups

TOKEN_SALT = "planner.plan-confirm"
TOKEN_MAX_AGE = 6 * 3600          # секунд: рекомендацію, підібрану давно, треба підібрати знову

# Параметри подій, які впливають на підбір (назва не впливає).
EVENT_FIELDS = {"day": "дата", "start": "час", "end": "час", "type": "тип ситуації", "formality": "формальність",
                "venue": "місце", "lat": "місто", "lon": "місто", "t_min": "ручна температура",
                "t_max": "ручна температура"}


class ConfirmError(Exception):
    """Підтвердження відхилено; user_message показується користувачці."""

    def __init__(self, user_message):
        super().__init__(user_message)
        self.user_message = user_message


class ReplaceNeeded(Exception):
    """Слот уже має підтверджений образ (existing); без явної заміни нічого не змінено."""

    def __init__(self, existing):
        super().__init__("slot already has a plan")
        self.existing = existing


@dataclass
class CheckResult:
    """reasons - причини з БД (події, речі); rule_reasons - порушення правил;
    info - інформаційні рядки; unchecked - погоду чи правила не вдалося перевірити."""
    reasons: list = field(default_factory=list)
    rule_reasons: list = field(default_factory=list)
    info: list = field(default_factory=list)
    unchecked: bool = False

    @property
    def state(self) -> str:                    # review > unchecked > ok
        if self.reasons or self.rule_reasons:
            return REVIEW_NEEDED
        return REVIEW_UNCHECKED if self.unchecked else REVIEW_OK

    @property
    def all_reasons(self) -> list:
        return self.reasons + [r for r in self.rule_reasons if r not in self.reasons]


# ---------------------------------------------------------------- знімки
def _num(v):
    return None if v is None else str(v)


def event_snapshot(e) -> dict:
    """Знімок події для токена й плану: параметри підбору (EVENT_FIELDS), назва, включення й окремий образ."""
    return {"pk": e.pk, "title": e.title, "day": e.day.isoformat(),
            "start": e.start_time.strftime("%H:%M") if e.start_time else None,
            "end": e.end_time.strftime("%H:%M") if e.end_time else None,
            "type": e.event_type, "formality": e.formality, "venue": e.venue, "place": e.place_name,
            "lat": _num(e.place_lat), "lon": _num(e.place_lon), "t_min": _num(e.t_min), "t_max": _num(e.t_max),
            "included": e.included, "separate": e.separate_outfit}


def _relevant(snap: dict) -> dict:
    """Лише параметри, що впливають на підбір."""
    return {k: snap.get(k) for k in EVENT_FIELDS}


def context_snapshot(contexts) -> list:
    """Умови кожної події групи, з якими образ було рекомендовано."""
    out = []
    for c in contexts:
        req = c.group_event.request if c.group_event is not None else None
        p = getattr(req, "precipitation", None) if req is not None else None
        out.append({"event": c.event.pk, "title": c.event.title, "venue": c.venue_key, "weather": c.weather,
                    "t_min": req.t_min if req is not None else None, "t_max": req.t_max if req is not None else None,
                    "precipitation": None if p is None else {"rain_mm": p.rain_mm, "snowfall_cm": p.snowfall_cm,
                                                             "probability": p.probability_max},
                    "lines": list(c.weather_lines)})
    return out


# ---------------------------------------------------------------- токен
def make_token(profile, day, group, outfit, position: int) -> str:
    """position - 1 для рекомендованого образу, 2… для альтернатив ."""
    payload = {
        "p": profile.pk, "d": day.isoformat(), "s": group.slot, "k": group.key, "sep": bool(group.separate),
        "ev": [event_snapshot(c.event) for c in group.events],
        "items": [[part.item.pk, part.role, bool(part.removable)] for part in outfit.items],
        "pos": int(position), "rank": int(outfit.rank), "stream": (outfit.keys or {}).get("stream", "") or "",
        "pref": (group.result.preference_note if group.result is not None else "") or "",
        "ctx": context_snapshot(group.events), "bv": getattr(group, "board_venue", "") or "",
    }
    return signing.dumps(payload, salt=TOKEN_SALT, compress=True)


def read_token(token: str, profile) -> dict:
    """Повертає вміст токена власника профілю з розібраною датою (payload["day"]).
    Якщо токен недійсний або прострочений, виникає ConfirmError.
    """
    try:
        payload = signing.loads(token or "", salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
    except signing.SignatureExpired:
        raise ConfirmError("Рекомендацію підібрано надто давно. Підберіть образи ще раз і підтвердіть знову.")
    except signing.BadSignature:
        raise ConfirmError("Недійсні дані підтвердження. Підберіть образи ще раз.")
    if not isinstance(payload, dict) or payload.get("p") != profile.pk:
        raise ConfirmError("Недійсні дані підтвердження. Підберіть образи ще раз.")
    try:
        payload["day"] = date.fromisoformat(payload["d"])
    except (KeyError, TypeError, ValueError):
        raise ConfirmError("Недійсні дані підтвердження. Підберіть образи ще раз.")
    return payload


# ---------------------------------------------------------------- перевірка складу правилами
def _request(event, t_min, t_max):
    """Запит для правил із заданими температурами; опади на правила не впливають, тож не передаються."""
    from outfits.services.recommendation import VENUE_CHOICES, RecommendationRequest
    venue = event.venue if event.venue in VENUE_CHOICES else None
    return RecommendationRequest(event.event_type, event.day, t_min, t_max, event.formality, venue, None)


def _label(item) -> str:
    color = f", {item.color.name.lower()}" if getattr(item, "color", None) else ""
    return f"{item.subcategory.name}{color}"


def excluded_subcategories(profile) -> set:
    from wardrobe.models import PREF_EXCLUDED, ProfileSubcategory
    return set(ProfileSubcategory.objects.filter(profile=profile, preference=PREF_EXCLUDED)
               .values_list("subcategory_id", flat=True))


def item_problems(profile, lines, excluded=None) -> list:
    """Речі плану: видалені, недоступні, виключені підкатегорії, неможлива роль. lines - [(item|None, роль, знімок)]."""
    from outfits.services.engine import get_rules
    from outfits.services.recommendation import ROLE_LABELS
    from wardrobe.models import STATUS_AVAILABLE
    rules = get_rules()
    specs = {spec.name: spec for spec in rules.roles.values()}
    excluded = excluded_subcategories(profile) if excluded is None else excluded
    out = []
    for item, role, snap in lines:
        if item is None:
            out.append(f"Річ «{snap}» видалено з гардероба.")
            continue
        if item.status != STATUS_AVAILABLE:
            out.append(f"Річ «{_label(item)}» зараз має статус «{item.get_status_display().lower()}».")
        if item.subcategory_id in excluded:
            out.append(f"Підкатегорію «{item.subcategory.name}» виключено в персональних параметрах.")
        spec = specs.get(item.subcategory.name)
        if spec is None or not spec.in_generation:
            out.append(f"Річ «{_label(item)}» більше не бере участі в підборі образів.")
        elif role not in spec.roles:
            out.append(f"Річ «{_label(item)}» більше не може бути в ролі «{ROLE_LABELS.get(role, role)}».")
    return out


def rule_problems(profile, events, temps, lines, *, cache: dict | None = None) -> list:
    """Причини, з яких склад не проходить поточні правила для подій групи (порожньо - проходить). events -
    PlannerEvent групи; temps - {pk: (t_min, t_max)}; lines - [(item, роль)] з наявними речами. Модель C
    і генератор не використовуються.
    """
    from wardrobe.digitization import config as digit_config
    from outfits.engine import context_rules as cr
    from outfits.engine import multi_context as mc
    from outfits.engine import outfit_generator as og
    from outfits.services.engine import get_rules
    from outfits.services.items import build_wardrobe
    from outfits.services.recommendation import ROLE_LABELS, context_for

    from outfits.services.weather_settings import rules_for
    rules = rules_for(profile, get_rules())         # погодні параметри профілю (ті самі, що в підборі)
    cfg = rules.cfg
    # cache - спільний гардероб у межах одного запиту (групове підтвердження): будується один раз
    if cache is not None and "wardrobe" in cache:
        wardrobe = cache["wardrobe"]
    else:
        wardrobe = build_wardrobe(profile, digit_config.fashionclip_revision())
        if cache is not None:
            cache["wardrobe"] = wardrobe
    key_of = {it.pk: key for key, it in wardrobe.by_id.items()}
    engine = {i.id: i for i in wardrobe.items}
    items, roles, out = [], [], []
    for item, role in lines:
        key = key_of.get(item.pk)
        if key is None:
            out.append(f"Річ «{_label(item)}» не можна перевірити: для неї немає даних для підбору.")
            continue
        items.append(engine[key])
        roles.append(role)
    if out:
        return out
    structure_cfg = rules.structure
    clothing = [(i, r) for i, r in zip(items, roles) if r != "accessory"]
    accessories = [i for i, r in zip(items, roles) if r == "accessory"]
    groups = [a.accessory_group for a in accessories]
    structure = None
    for name, required in structure_cfg.structures.items():
        if og._assignment_ok([i for i, _ in clothing], [r for _, r in clothing], name, structure_cfg):
            structure = name
            break
    if (structure is None or len(items) > structure_cfg.max_items
            or len(accessories) > structure_cfg.max_accessories or None in groups
            or len(set(groups)) != len(groups)):
        return ["Склад комплекту більше не відповідає структурі образу."]
    candidate = og.Candidate(structure, tuple(items), tuple(roles))
    parts = []
    for e in events:
        t_min, t_max = temps.get(e.pk, (None, None))
        ctx = context_for(_request(e, t_min, t_max), rules)
        parts.append(mc.Part(ctx, cr.build_constraints(items, ctx, rules.reference, cfg, wardrobe.confirmed_warmth,
                                                       wardrobe.overrides), e.title))
    combined = mc.combine(parts, cfg)
    if combined.accepts(candidate):
        return []
    for role in sorted(set(combined.require_slots) - set(roles)):
        out.append(f"Бракує обов'язкового шару: {ROLE_LABELS.get(role, role)}.")
    for item, role in zip(items, roles):
        if not combined.role_filter(item, role):
            out.append(f"Річ «{_label(wardrobe.by_id[item.id])}» у ролі «{ROLE_LABELS.get(role, role)}» не відповідає "
                       "правилам для подій групи.")
    out += [f"Правила: {v}." for v in combined.violations(candidate)]
    return out or ["Образ не відповідає чинним правилам для подій групи."]


# ---------------------------------------------------------------- підтвердження
def _current_group(events, day, slot):
    """(члени, окремий) поточної групи слота або None."""
    for members, separate in split_groups([e for e in events if e.day == day]):
        if slot_for(members, separate) == slot:
            return members, separate
    return None


def confirm(profile, payload: dict, *, replace_pk: int | None = None, today: date | None = None,
            cache: dict | None = None) -> PlannedOutfit:
    """Створює або замінює підтверджений образ слота в межах транзакції.

    ConfirmError - відмова з поясненням.
    ReplaceNeeded - слот уже зайнятий, зміни не внесено.

    Наявний план блокується на час транзакції. За явного підтвердження заміни він видаляється
    разом із пов'язаними рядками та створюється новий. Обмеження унікальності слота запобігає
    одночасному створенню двох планів (ReplaceNeeded).
    """
    from wardrobe.models import Item
    today = today or timezone.localdate()
    day, slot = payload["day"], payload.get("s")
    if day < today:
        raise ConfirmError("Підтверджувати можна лише образи на сьогодні й майбутні дні.")
    stale = "Події дня змінилися після підбору. Підберіть образи ще раз і підтвердіть потрібний образ."
    events = list(PlannerEvent.objects.filter(profile=profile, day=day))
    current = _current_group(events, day, slot)
    if current is None:
        raise ConfirmError(stale)
    members, separate = current
    if group_key(members) != payload.get("k") or separate != payload.get("sep"):
        raise ConfirmError(stale)
    snaps = {s.get("pk"): s for s in payload.get("ev", [])}
    if set(snaps) != {e.pk for e in members} or any(_relevant(snaps[e.pk]) != _relevant(event_snapshot(e))
                                                    for e in members):
        raise ConfirmError(stale)

    spec = payload.get("items") or []
    pks = [row[0] for row in spec]
    if not spec or len(set(pks)) != len(pks):
        raise ConfirmError("Недійсні дані підтвердження. Підберіть образи ще раз.")
    items = {i.pk: i for i in Item.objects.filter(profile=profile, pk__in=pks).select_related("subcategory", "color")}
    if len(items) != len(pks):
        raise ConfirmError("Деяких речей цього образу вже немає у вашому гардеробі. Підберіть образи ще раз.")
    lines = [(items[pk], role, bool(rem)) for pk, role, rem in spec]
    problems = item_problems(profile, [(i, r, _label(i)) for i, r, _ in lines])
    ctx = payload.get("ctx") or []
    temps = {c.get("event"): (c.get("t_min"), c.get("t_max")) for c in ctx}
    if not problems:
        problems = rule_problems(profile, members, temps, [(i, r) for i, r, _ in lines], cache=cache)
    if problems:
        raise ConfirmError("Цей образ не можна підтвердити: " + " ".join(problems))

    position = int(payload.get("pos") or 1)
    stream = payload.get("stream") or ""
    with transaction.atomic():
        existing = (PlannedOutfit.objects.select_for_update()
                    .filter(profile=profile, day=day, slot=slot).first())
        if existing is not None:
            if replace_pk is None or existing.pk != replace_pk:
                raise ReplaceNeeded(existing)
            existing.delete()
        now = timezone.now()
        try:
            with transaction.atomic():
                plan = PlannedOutfit.objects.create(
                    profile=profile, day=day, slot=slot, separate=separate, group_key=payload["k"],
                    source=PLAN_RECOMMENDED if position == 1 else PLAN_ALTERNATIVE, shown_position=position,
                    rank=int(payload.get("rank") or position), stream=stream if stream in ("C", "P") else "",
                    preference=(payload.get("pref") or "")[:200], context=ctx, board_venue=payload.get("bv") or "",
                    review_state=REVIEW_OK, review_reasons=[], review_info=[], checked_at=None, confirmed_at=now)
        except IntegrityError:                     # паралельне підтвердження того самого слота
            raise ReplaceNeeded(PlannedOutfit.objects.get(profile=profile, day=day, slot=slot))
        PlannedOutfitItem.objects.bulk_create([
            PlannedOutfitItem(plan=plan, profile=profile, item=item, role=role, removable=rem, position=n,
                              name=item.subcategory.name, color=item.color.name if item.color else "")
            for n, (item, role, rem) in enumerate(lines, start=1)])
        PlannedOutfitEvent.objects.bulk_create([PlannedOutfitEvent(plan=plan, event=e, snapshot=event_snapshot(e))
                                                for e in members])
    return plan


def cancel(profile, pk: int) -> date:
    """Видаляє підтверджений образ власниці й повертає його день (чужий план - PlannedOutfit.DoesNotExist).
    Події й записи використання не змінюються."""
    with transaction.atomic():
        plan = PlannedOutfit.objects.select_for_update().get(profile=profile, pk=pk)
        day = plan.day
        plan.delete()
    return day


# ---------------------------------------------------------------- перевірка актуальності
def _fmt_temp(a, b):
    if a is None or b is None:
        return "невідомо"
    return f"{float(a):g}…{float(b):g} °C"


def check(plan, events, *, deep=False, forecast=None, excluded=None, by_code=None) -> CheckResult:
    """Перевіряє актуальність плану без збереження результату.

    events - події власника профілю, що можуть стосуватися плану (щонайменше події дня та збереженого плану).
    deep=False - перевірка лише за даними БД.
    deep=True - додаткова перевірка погоди та правил за наявності поточних подій, усіх речей
    і необхідних погодних даних. Якщо ці умови не виконано, встановлюється ознака unchecked.
    """
    res = CheckResult()
    day_events = [e for e in events if e.day == plan.day]
    by_pk = {e.pk: e for e in events}
    links = list(plan.event_links.all())
    stored = [(lk.event_id or lk.snapshot.get("pk"), lk.snapshot) for lk in links]
    current = _current_group(day_events, plan.day, plan.slot)
    members = current[0] if current else []

    # склад групи
    for pk, snap in stored:
        title = snap.get("title", "")
        e = by_pk.get(pk) if pk is not None else None
        if e is None and pk is not None:
            e = PlannerEvent.objects.filter(pk=pk, profile=plan.profile).first()      # подію могли перенести
        if e is None:
            res.reasons.append(f"Подію «{title}» видалено.")
        elif e.day != plan.day:
            res.reasons.append(f"Подію «{e.title}» перенесено на {e.day:%d.%m.%Y}.")
        elif not e.included:
            res.reasons.append(f"Подію «{e.title}» більше не враховано в плані.")
        elif plan.slot == "main" and e.separate_outfit:
            res.reasons.append(f"Подію «{e.title}» позначено як окремий образ.")
        elif plan.slot != "main" and not e.separate_outfit:
            res.reasons.append(f"Подію «{e.title}» більше не позначено як окремий образ.")
        else:
            changed = sorted({label for k, label in EVENT_FIELDS.items()
                              if _relevant(event_snapshot(e))[k] != _relevant(snap).get(k)})
            if changed:
                res.reasons.append(f"Змінено подію «{e.title}»: {', '.join(changed)}.")
    stored_pks = {pk for pk, _ in stored}
    for e in members:
        if e.pk not in stored_pks:
            res.reasons.append(f"До групи додано подію «{e.title}».")
    if current is None and not res.reasons:
        res.reasons.append("Для цього образу в цей день більше немає відповідних подій.")

    # речі
    plan_lines = list(plan.lines.all())
    res.reasons += item_problems(plan.profile, [(ln.item, ln.role, ln.label) for ln in plan_lines], excluded)
    if not deep:
        return res

    # погода й правила - для поточних подій слота
    if not members:
        res.info.append("Перевірку правилами не виконано: у слоті немає поточних подій.")
        res.unchecked = True
        return res
    if any(ln.item is None for ln in plan_lines):
        res.info.append("Перевірку правилами не виконано: частину речей видалено.")
        res.unchecked = True
        return res
    if by_code is None:
        from outfits.services.recommendation import event_options
        by_code = {x["code"]: x for x in event_options()}
    snap_ctx = {c.get("event"): c for c in (plan.context or [])}
    temps, unknown = {}, False
    for e in members:
        c = ctx_service.build(e, plan.profile, by_code, forecast=forecast)
        if c.group_event is None:
            unknown = True
            res.info.append(f"Погоду для «{e.title}» не перевірено: {c.problem}")
            continue
        req = c.group_event.request
        temps[e.pk] = (req.t_min, req.t_max)
        old = snap_ctx.get(e.pk)
        if old is not None and (old.get("t_min"), old.get("t_max")) != (req.t_min, req.t_max) \
                and ctx_service.needs_weather(c.venue_key):
            res.info.append(f"Температура для «{e.title}» змінилася: було {_fmt_temp(old.get('t_min'), old.get('t_max'))}, "
                            f"тепер {_fmt_temp(req.t_min, req.t_max)}.")
    if unknown:
        res.unchecked = True
        return res
    res.rule_reasons = rule_problems(plan.profile, members, temps, [(ln.item, ln.role) for ln in plan_lines])
    return res


def save_check(plan, res: CheckResult) -> None:
    """Зберігає результат поглибленої перевірки. Причини й рядки - з позначкою виду: на сторінці періоду причини з БД
    обчислюються заново, а з поглибленої перевірки беруться збережені порушення правил і «не перевірено»."""
    reasons = [{"kind": "quick", "text": t} for t in res.reasons] + \
              [{"kind": "rules", "text": t} for t in res.rule_reasons]
    info = [{"text": t, "unchecked": res.unchecked} for t in res.info]
    if res.unchecked and not res.info:
        info.append({"text": "Актуальність не перевірено.", "unchecked": True})
    plan.review_state, plan.review_reasons, plan.review_info = res.state, reasons, info
    plan.checked_at = timezone.now()
    PlannedOutfit.objects.filter(pk=plan.pk).update(review_state=plan.review_state, review_reasons=reasons,
                                                    review_info=info, checked_at=plan.checked_at)


def stored_rules(plan) -> CheckResult:
    """Збережена частина останньої поглибленої перевірки: порушення правил, інформаційні рядки й «не перевірено»."""
    res = CheckResult()
    for r in plan.review_reasons or []:
        if isinstance(r, dict) and r.get("kind") == "rules":
            res.rule_reasons.append(r.get("text", ""))
    for x in plan.review_info or []:
        if isinstance(x, dict):
            res.info.append(x.get("text", ""))
            res.unchecked = res.unchecked or bool(x.get("unchecked"))
    return res


def effective(plan, quick: CheckResult) -> CheckResult:
    """Визначає стан плану без запиту погоди, поєднуючи поточні результати швидкої перевірки
    з порушеннями правил та ознакою unchecked з останньої поглибленої перевірки."""
    saved = stored_rules(plan)
    return CheckResult(list(quick.reasons), saved.rule_reasons, saved.info, saved.unchecked)


def reason_texts(plan) -> list:
    """Тексти збережених причин стану review."""
    return [r.get("text", "") if isinstance(r, dict) else str(r) for r in plan.review_reasons or []]


# ---------------------------------------------------------------- подання для шаблонів
@dataclass
class PlanPart:
    item: object                     # Item або None (річ видалено)
    role: str
    role_label: str
    removable: bool
    label: str


@dataclass
class PlanView:
    """Підтверджений образ для шаблонів: речі, події зі знімків і стан перевірки."""
    plan: object
    items: list
    events: list                     # [(назва, час)] зі знімків
    check: CheckResult
    board_id: str
    board_ok: bool                   # усі речі є - можна показати дошку й форму запису використання

    @property
    def state(self):
        return self.check.state

    @property
    def signature(self):
        return frozenset((p.item.pk, p.role) for p in self.items if p.item is not None)


def plan_view(plan, res: CheckResult) -> PlanView:
    from outfits.services.recommendation import ROLE_LABELS
    parts = [PlanPart(ln.item, ln.role, ROLE_LABELS.get(ln.role, ln.role), ln.removable, ln.label)
             for ln in plan.lines.all()]
    events = []
    for lk in plan.event_links.all():
        snap = lk.snapshot or {}
        time_label = f"{snap['start']}–{snap['end']}" if snap.get("start") and snap.get("end") else "весь день"
        events.append((snap.get("title", ""), time_label))
    return PlanView(plan, parts, events, res, f"plan{plan.pk}", all(p.item is not None for p in parts))


def outfit_signature(outfit) -> frozenset:
    """Склад образу як множина (річ, роль) - для порівняння з підтвердженим планом."""
    return frozenset((p.item.pk, p.role) for p in outfit.items)


# ---------------------------------------------------------------- групове підтвердження
MAX_CHOICES = 60                  # вибраних образів в одному запиті (14 днів × кілька груп)
SAVED, ALREADY, OTHER_EXISTS, REJECTED, REPLACED = "saved", "already", "other_exists", "rejected", "replaced"


@dataclass
class Outcome:
    """Результат одного вибору групового підтвердження."""
    status: str                      # SAVED / REPLACED / ALREADY / OTHER_EXISTS / REJECTED
    message: str
    day: date | None = None
    slot: str = ""
    plan: object | None = None

    @property
    def ok(self) -> bool:
        return self.status in (SAVED, REPLACED, ALREADY)


def _token_signature(payload) -> frozenset:
    return frozenset((row[0], row[1]) for row in payload.get("items") or [])


def confirm_many(profile, tokens: list, *, replace_pk: int | None = None, replace_ok: bool = False,
                 today: date | None = None) -> list:
    """Підтверджує один або кілька вибраних образів.

    Кожен план зберігається в окремій транзакції (confirm), тому помилка одного вибору не скасовує інших
    і не залишає часткових записів. Наявні плани не перезаписуються: однаковий склад - ALREADY,
    відмінний склад - OTHER_EXISTS.

    Заміна дозволена лише для одного вибору за явної згоди (replace_ok) та з номером наявного плану
    (replace_pk). Повторний вибір для одного дня й слота в межах запиту не допускається.
    Гардероб для перевірки правил формується один раз.
    """
    out, seen = [], set()
    tokens = [t for t in tokens if t]
    if not tokens:
        return [Outcome(REJECTED, "Не вибрано жодного образу.")]
    if len(tokens) > MAX_CHOICES:
        return [Outcome(REJECTED, f"За один раз можна зберегти до {MAX_CHOICES} образів.")]
    if replace_pk is not None and (len(tokens) != 1 or not replace_ok):
        return [Outcome(REJECTED, "Заміна підтвердженого образу потребує окремої явної згоди для одного образу.")]
    cache = {}
    for token in tokens:
        try:
            payload = read_token(token, profile)
        except ConfirmError as exc:
            out.append(Outcome(REJECTED, exc.user_message))
            continue
        day, slot = payload["day"], payload.get("s", "")
        if (day, slot) in seen:
            out.append(Outcome(REJECTED, "Для цієї групи подій уже вибрано інший образ у цьому ж запиті.", day, slot))
            continue
        seen.add((day, slot))
        try:
            plan = confirm(profile, payload, replace_pk=replace_pk, today=today, cache=cache)
        except ConfirmError as exc:
            out.append(Outcome(REJECTED, exc.user_message, day, slot))
        except ReplaceNeeded as exc:
            same = frozenset(exc.existing.lines.values_list("item_id", "role")) == _token_signature(payload)
            if same:
                out.append(Outcome(ALREADY, "Цей образ уже збережено раніше.", day, slot, exc.existing))
            else:
                out.append(Outcome(OTHER_EXISTS, "Не змінено: для цієї групи вже підтверджено інший образ. Щоб "
                                                 "змінити його, скористайтеся «Замінити образ».", day, slot,
                                   exc.existing))
        else:
            out.append(Outcome(REPLACED if replace_pk is not None else SAVED,
                               "Образ замінено." if replace_pk is not None else "Збережено.", day, slot, plan))
    return out
