"""Формування одного образу для кількох подій дня в межах календарного планування (без запису в БД).

Використовуються алгоритми recommendation.run з такими особливостями:
- обмеження всіх подій поєднуються через multi_context.combine. Образ генерується допустимим для кожної
  події з урахуванням знімних шарів, а не відбирається серед результатів окремих подій;
- ключі ранжування, що залежать від умов (погода, опади, відкрите взуття, теплий шар на теплій основі,
  стиль події), обчислюються для кожної події окремо та додаються поелементно;
- ключі уподобань та історії використання одягу обчислюються один раз, оскільки не залежать від умов подій;
- побажання щодо конкретної речі або типу основи застосовується як додаткове обмеження;
- для однієї події використовуються ті самі ключі ранжування, що й на сторінці «Образи».

Статуси порожнього результату:
- impossible - неможливість формування образу встановлено діагностикою ролей або повним перебором;
- not_found - серед перевіреної вибірки кандидатів образ не знайдено, але його існування не виключене.

Зворотний зв'язок з оцінок регулюється параметром rating_feedback.calendar у ranking.json.
Параметр use_feedback дозволяє примусово увімкнути або вимкнути його для порівняння результатів.

Категорія зворотного зв'язку визначається для кожної події окремо з урахуванням її умов та складу образу
на цій події (mc.event_view). Елемент зворотного зв'язку розташовується після погодних ключів:
- одна подія: використовуються C_KEY та P_KEY, як на сторінці «Образи»;
- кілька подій, базова стратегія: 1, якщо хоча б одна подія має категорію NEGATIVE, інакше 0;
- кілька подій, персоналізована стратегія: 2, якщо хоча б одна подія має категорію NEGATIVE або MIXED,
  інакше 1.

Негативний сигнал не посилюється зі збільшенням кількості подій, а позитивний не підвищує пріоритет
спільного образу для кількох подій.

За відсутності оцінок профілю або вимкненого зворотного зв'язку відповідний елемент у ключах відсутній.
Оцінки лише читаються та впливають на ранжування, не змінюючи генерацію кандидатів і жорсткі правила.
"""
from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass, field

import numpy as np

from .recommendation import (MAX_CANDIDATES, ROLE_LABELS, ROLE_ORDER, SEED, TOP_N, OutfitItem, OutfitView,
                             RecommendationRequest, _ranking_inputs, context_for, venue_key_of)

STATUS_OK = "ok"
STATUS_IMPOSSIBLE = "impossible"        # доведено: немає речей для ролі або повний перебір не дав жодного образу
STATUS_NOT_FOUND = "not_found"          # вибірка не знайшла образ серед перевірених кандидатів
STATUS_ERROR = "error"

BASE_DRESS = "dress"                    # лише суцільний одяг (сукня, комбінезон)
BASE_SEPARATES = "separates"            # лише верх + низ


@dataclass
class GroupEvent:
    """Подія групи: запит, назва для пояснень і тривалість (лише для порядку показу)."""
    request: RecommendationRequest
    label: str                           # назва для пояснень («Робота, офіс 09:00–18:00»)
    minutes: int = 0                     # тривалість - лише для порядку показу


@dataclass
class Preference:
    """Побажання до образу: конкретна річ або тип основи."""
    item_pk: int | None = None           # конкретна річ профілю
    base: str | None = None              # BASE_DRESS або BASE_SEPARATES


@dataclass
class EventInfo:
    """Відомості про подію для показу: умови, примітки й чи вдягають на ній знімні речі."""
    label: str
    event: str
    venue_key: str
    formality: int | None
    context_lines: list = field(default_factory=list)
    weather_lines: list = field(default_factory=list)
    wears_removable: bool = True


@dataclass
class GroupResult:
    """Результат денного підбору: статус, образи, події, пояснення, конфлікти й діагностика."""
    status: str = STATUS_OK
    outfits: list = field(default_factory=list)          # OutfitView, як у recommendation.run
    events: list = field(default_factory=list)           # EventInfo у порядку показу
    reasons: list = field(default_factory=list)          # пояснення для користувача
    conflicts: list = field(default_factory=list)        # [(роль, подія_i, подія_j)]
    technical: list = field(default_factory=list)
    generation_mode: str = ""                            # exhaustive / sampled / empty
    n_candidates: int = 0
    excluded: dict = field(default_factory=dict)
    preference_note: str = ""
    error: str = ""
    seconds: float = 0.0
    feedback: str = ""                                   # "" - без відгуку; single / multi - яке правило діяло
    feedback_seconds: float = 0.0                        # діагностика: читання оцінок
    rank_seconds: float = 0.0                            # діагностика: ранжування (ключі, короткий список, стратегії)


# ---------------------------------------------------------------- ключі ранжування для кількох подій
def _plus(a, b):
    """Поелементна сума ключів (кортежів або чисел)."""
    if isinstance(a, tuple):
        return tuple(x + y for x, y in zip(a, b))
    return a + b


def group_rankers(views, base_inp, feedbacks=None):
    """Групові ключі базової й персоналізованої стратегій для кількох подій.

    views - [(inp події, функція вигляду образу)]. feedbacks - None (без зворотного зв'язку: ключі без цього
    елемента) або [feedback.Feedback для кожної події в тому самому порядку]. Повертає
    (model_key_fn, sort_key_fn, describe_fn). Порядок елементів ключів той самий, що на сторінці «Образи».
    """
    from . import ranking as rk
    from ..feedback import C_KEY, MIXED, NEGATIVE, NEUTRAL, P_KEY

    single = len(views) == 1
    fb_cache = {}

    def ctx_keys(c):
        total = None
        for inp, view in views:
            v = view(c)
            keys = (rk.weather_key(v, inp), rk.precipitation_key(v, inp), rk.open_shoes_key(v, inp),
                    rk.warm_on_warm_key(v, inp), rk.event_key(v, inp))
            total = keys if total is None else tuple(_plus(a, b) for a, b in zip(total, keys))
        return total

    def fb(c):
        """(категорія, ключ базової стратегії, ключ персоналізованої) або None без зворотного зв'язку."""
        if feedbacks is None:
            return None
        hit = fb_cache.get(id(c))
        if hit is not None and hit[0] is c:
            return hit[1]
        if single:                                   # одна подія - рівно чинний механізм «Образів» (кандидат як є;
            cat = feedbacks[0].category_of(c)        # у групі з однієї події вигляд і так збігається з кандидатом)
            out = (cat, C_KEY[cat], P_KEY[cat])
        else:                                        # кілька подій - прапорець, без лічильника й без позитиву;
            cats = [f.category_of(view(c)) for (_, view), f in zip(views, feedbacks)]   # вигляд на кожній події
            negative = NEGATIVE in cats
            lower_p = negative or MIXED in cats
            cat = NEGATIVE if negative else (MIXED if lower_p else NEUTRAL)
            out = (cat, 1 if negative else 0, 2 if lower_p else 1)
        fb_cache[id(c)] = (c, out)
        return out

    def ids(c):
        """Відсортовані id речей - останній елемент ключа для детермінованого порядку."""
        return tuple(sorted(i.id for i in c.items))

    def model_key_fn(outfit, _inp=None):
        """Ключ базової стратегії: умовні ключі, [відгук], логіт моделі C."""
        c = outfit.candidate
        w, p, os_, ww, _e = ctx_keys(c)
        f = fb(c)
        return (w, p, os_, ww, *(() if f is None else (f[1],)), -outfit.logit, ids(c))

    def sort_key_fn(outfit, _inp=None):
        """Ключ персоналізованої стратегії: умовні ключі, [відгук], уподобання, стиль події, використання, логіт."""
        c = outfit.candidate
        w, p, os_, ww, e = ctx_keys(c)
        f = fb(c)
        return (w, p, os_, ww, *(() if f is None else (f[2],)), rk.preference_key(c, base_inp), e,
                rk.wear_key(c, base_inp), -outfit.logit, ids(c))

    def describe(outfit):
        """Значення ключів образу для діагностики (як ranking.describe_keys)."""
        c = outfit.candidate
        w, p, os_, ww, e = ctx_keys(c)
        keys = {"weather": w, "precipitation": p, "open_shoes": os_, "warm_on_warm": ww,
                "preferences": rk.preference_key(c, base_inp), "event": e,
                "wear_mean": round(rk.wear_key(c, base_inp), 3), "logit": float(outfit.logit)}
        f = fb(c)
        if f is not None:                            # лише коли зворотний зв'язок діє (як ranking.describe_keys)
            keys["feedback"] = f[0]
        return keys

    return model_key_fn, sort_key_fn, describe


def rated_context(request: RecommendationRequest, ctx):
    """Умови події в поданні збереженої оцінки.

    Ті самі правила, що й у recommendation._rating_feedback і views._attach_ratings: подія, формальність і місце -
    з умов правил; T_min/T_max - з запиту (одне значення - для обох); опади - лише якщо прогноз має відповідні дані
    (інакше None, як на «Образах»).
    """
    from .. import feedback as fb
    lo, hi = request.t_min, request.t_max
    if lo is not None and hi is None:
        hi = lo
    if hi is not None and lo is None:
        lo = hi
    rain = snow = None
    if request.precipitation is not None:
        rain = ctx.rain if request.precipitation.rain_mm is not None else None
        snow = ctx.snow if request.precipitation.snowfall_cm is not None else None
    return fb.context_of(event=request.event, formality=ctx.formality, venue_key=venue_key_of(ctx),
                         t_min=lo, t_max=hi, rain=rain, snow=snow)


def feedback_enabled(rank_cfg: dict) -> bool:
    """Чи увімкнено зворотний зв'язок з оцінок для календаря (rating_feedback.calendar)."""
    return bool((rank_cfg.get("rating_feedback") or {}).get("calendar", False))


# ---------------------------------------------------------------- побажання
SINGLE_SLOT_ROLES = ("top", "bottom", "full_body", "shoes", "mid", "outer")   # аксесуарів у образі може бути кілька


@dataclass
class PreferenceVariant:
    """Одна з постановок побажання: role_filter / candidate_filter додаються до правил через «і»."""
    role: str | None
    role_filter: object
    candidate_filter: object


def _preference_variants(pref: Preference, wardrobe, mc, parts, combined, cfg):
    """(варіанти, повідомлення про неможливість або "", підпис побажання).

    Тип основи - один варіант (фільтр ролей). Конкретна річ може стояти в будь-якій своїй ролі, яку допускають
    поєднані правила подій (наприклад, светр - верх або середній шар): для кожної такої ролі - окремий варіант, де
    річ закріплено саме в цій ролі (інші речі цю роль не займають, сама річ інших ролей не займає, для верху й низу
    вимкнено суцільний одяг і навпаки). Результати варіантів об'єднуються, тож умова однозначна: бажана річ є в
    кожному образі в одній зі своїх дозволених ролей, а правила не обходяться.
    """
    if pref.base not in (None, BASE_DRESS, BASE_SEPARATES):
        raise ValueError("Невідомий тип основи.")
    if pref.item_pk is None:
        if pref.base == BASE_DRESS:
            return [PreferenceVariant(None, lambda item, role: role not in ("top", "bottom"), None)], "", \
                "лише суцільний одяг (сукня, комбінезон)"
        if pref.base == BASE_SEPARATES:
            return [PreferenceVariant(None, lambda item, role: role != "full_body", None)], "", "лише верх і низ"
        return [], "", ""
    key = next((k for k, it in wardrobe.by_id.items() if it.pk == pref.item_pk), None)
    target = next((i for i in wardrobe.items if i.id == key), None) if key is not None else None
    if target is None:
        return [], ("Бажана річ недоступна для підбору: її немає у гардеробі, її підкатегорію виключено "
                    "або фото ще не оброблено."), ""
    item_obj = wardrobe.by_id[key]
    name = item_obj.subcategory.name + (f" ({item_obj.color.name.lower()})" if item_obj.color else "")
    rejecting = mc.rejection_details(parts, target, target.roles, cfg)
    if rejecting:
        return [], f"Річ «{name}» не підходить " + _rejection_text(rejecting) + ".", name
    allowed = [r for r in target.roles if combined.role_filter is None or combined.role_filter(target, r)]
    if not allowed:
        worn = any(mc.accepted_by(p, target, r, cfg) for p in parts for r in target.roles)
        if not worn:
            return [], f"Річ «{name}» знімається на всіх вибраних подіях, тож до образу не входить.", name
        return [], (f"Річ «{name}» не підходить одночасно для всіх вибраних подій: кожна подія допускає її лише в "
                    "іншій ролі. " + _role_conflict_text(parts, target, cfg)), name

    def variant(role):
        banned = {"full_body"} if role in ("top", "bottom") else ({"top", "bottom"} if role == "full_body" else set())

        def role_filter(item, r):
            if r in banned:
                return False
            if item.id == key:
                return r == role
            return not (r == role and role in SINGLE_SLOT_ROLES)

        def candidate_filter(c):
            return any(i.id == key and rr == role for i, rr in zip(c.items, c.roles))

        return PreferenceVariant(role, role_filter, candidate_filter)

    return [variant(role) for role in allowed], "", name


def _reason_list(reasons) -> str:
    """Причини через крапку з комою або загальне пояснення, якщо їх немає."""
    return "; ".join(reasons) if reasons else "правила події її не допускають"


def _rejection_text(rejecting) -> str:
    """Причини з серверної перевірки правил (multi_context.rejection_details) для кожної події, яка річ не приймає."""
    return "; ".join(f"для «{label}»: {_reason_list(reasons)}" for label, reasons in rejecting)


def _role_conflict_text(parts, target, cfg) -> str:
    """Для кожної ролі речі - які події її в цій ролі не приймають і чому (рішення - accepted_by, як у фільтрі)."""
    from ..engine import multi_context as mc
    lines = []
    for role in target.roles:
        refused = [p for p in parts if mc.accepted_by(p, target, role, cfg) is False]
        if not refused:
            continue
        detail = "; ".join(f"«{p.label}»: {_reason_list(mc.role_reasons(p, target, role))}" for p in refused)
        lines.append(f"Як {ROLE_LABELS.get(role, role).lower()}: {detail}.")
    return " ".join(lines)


def _and_constraints(base, role_filter, candidate_filter):
    """Обмеження base з додатковими фільтрами побажання, поєднаними через «і»."""
    if role_filter is None and candidate_filter is None:
        return base
    rf0, cf0 = base.role_filter, base.candidate_filter
    rf = (lambda item, role: (rf0 is None or rf0(item, role)) and (role_filter is None or role_filter(item, role)))
    cf = (lambda c: (cf0 is None or cf0(c)) and (candidate_filter is None or candidate_filter(c)))
    return dataclasses.replace(base, role_filter=rf, candidate_filter=cf)


# ---------------------------------------------------------------- головна функція
def run_group(profile, events: list[GroupEvent], *, preference: Preference | None = None,
              max_candidates: int = MAX_CANDIDATES, top_n: int = TOP_N, use_feedback: bool | None = None,
              capture: list | None = None) -> GroupResult:
    """Один спільний образ для подій одного дня.

    Послідовність: умови кожної події -> гардероб і вхідні дані ранжування -> поєднані обмеження подій ->
    побажання (окремий запуск для кожної дозволеної ролі бажаної речі) -> генерація й оцінка моделлю C ->
    зворотний зв'язок з оцінок (за перемикачем) -> групові ключі й відбір двох стратегій.
    use_feedback: None - за перемикачем rating_feedback.calendar; True/False - примусово (контрольне порівняння).
    capture - необов'язковий список: сюди додаються підписи всіх оцінених кандидатів (перевірка однакових кандидатів).
    """
    from wardrobe.digitization import config as digit_config

    from ..engine import context_rules as cr
    from ..engine import multi_context as mc
    from ..engine import recommend as rc
    from .engine import EngineUnavailable, get_engine
    from .items import build_wardrobe
    from .precipitation import assess
    from .ranking import select_recommendations

    started = time.perf_counter()
    result = GroupResult()
    if not events:
        raise ValueError("Потрібна хоча б одна подія.")
    days = {ev.request.day for ev in events}
    if len(days) != 1:
        raise ValueError("Події групи мають бути одного календарного дня: "
                         + ", ".join(sorted(d.isoformat() for d in days)) + ".")
    try:
        engine = get_engine()
    except EngineUnavailable as exc:
        result.status, result.error = STATUS_ERROR, exc.user_message
        return result
    from .weather_settings import rules_for
    rules = rules_for(profile, engine.rules)        # погодні параметри профілю (запропоновані або власні)
    cfg = rules.cfg

    # Умови кожної події - тими самими функціями, що й recommendation.run.
    ctxs = []
    for ev in events:
        ctx = context_for(ev.request, rules)
        weather_lines = []
        if ev.request.precipitation is not None:
            pa = assess(ev.request.precipitation, cfg, venue_key_of(ctx))
            ctx = dataclasses.replace(ctx, rain=pa.rain, snow=pa.snow)
            weather_lines = pa.notes
        ctxs.append(ctx)
        result.events.append(EventInfo(ev.label, ev.request.event, venue_key_of(ctx), ctx.formality, list(ctx.notes),
                                       weather_lines, mc.wears_removable(ctx, cfg)))

    wardrobe = build_wardrobe(profile, digit_config.fashionclip_revision())
    # Уподобання й історія використання від умов не залежать, тож вхідні дані будуються один раз (умови першої
    # події тут лише заповнюють поля; для кожної події вони підставляються нижче).
    base_inp, excluded_subcats = _ranking_inputs(profile, wardrobe, ctxs[0], venue_key_of(ctxs[0]), rules)
    if excluded_subcats:
        kept = [i for i in wardrobe.items if wardrobe.by_id[i.id].subcategory_id not in excluded_subcats]
        dropped = len(wardrobe.items) - len(kept)
        if dropped:
            wardrobe.excluded["виключена підкатегорія в персональних параметрах"] = dropped
        wardrobe.items = kept
    result.excluded = wardrobe.excluded

    parts = [mc.Part(ctx, cr.build_constraints(wardrobe.items, ctx, rules.reference, cfg, wardrobe.confirmed_warmth,
                                               wardrobe.overrides), ev.label) for ev, ctx in zip(events, ctxs)]
    combined = mc.combine(parts, cfg)
    variants = [None]
    if preference is not None:
        found, problem, name = _preference_variants(preference, wardrobe, mc, parts, combined, cfg)
        result.preference_note = name
        if problem:
            result.status, result.reasons = STATUS_IMPOSSIBLE, [problem]
            result.seconds = time.perf_counter() - started
            return result
        variants = found or [None]

    scorer = engine.scorer

    def score_fn(candidates):
        """Логіти моделі C для пакета кандидатів."""
        batch = [(np.stack([wardrobe.vectors[i.id] for i in c.items]), [i.polyvore_type for i in c.items])
                 for c in candidates]
        return scorer.logit_many(batch)

    # Без побажання - один запуск, як у recommendation.run. Для бажаної речі з кількома дозволеними ролями -
    # запуск на кожну роль, результати об'єднуються (образ - множина пар (річ, роль), тож дублів між ролями немає).
    scored, seen, modes, sampled, technical, n_candidates = [], set(), [], False, [], 0
    for v in variants:
        constraints = combined if v is None else _and_constraints(combined, v.role_filter, v.candidate_filter)
        try:
            rec = rc.recommend(wardrobe.items, rules.structure, score_fn, constraints, top_n=max_candidates,
                               max_candidates=max_candidates, seed=SEED, max_item_repeats=None)
        except rc.ScoringError as exc:
            result.status = STATUS_ERROR
            result.error = "Підбір образів зараз неможливий: не вдалося оцінити сумісність речей."
            result.technical = [str(exc)]
            return result
        modes.append(rec.mode)
        n_candidates += rec.n_candidates
        technical += list(rec.empty_reason)
        if not rec.outfits and (rec.stats or {}).get("enumeration_abandoned"):
            sampled = True
        for o in rec.outfits:
            sig = frozenset(zip((i.id for i in o.candidate.items), o.candidate.roles))
            if sig not in seen:
                seen.add(sig)
                scored.append(o)
    result.generation_mode = ("sampled" if "sampled" in modes else "exhaustive" if "exhaustive" in modes
                              else modes[0])
    result.n_candidates, result.technical = n_candidates, technical

    if not scored:
        if sampled:
            result.status = STATUS_NOT_FOUND
            result.reasons.append(
                f"Серед перевірених комбінацій спільного образу для цих подій не знайдено. Це не означає, що його "
                f"немає: перевірено не всі комбінації. Позначте одну з подій як окремий образ або змініть умови.")
        else:
            result.status = STATUS_IMPOSSIBLE
            pools = rc.role_pools(wardrobe.items, combined)
            # Основа (верх + низ або суцільний одяг) неможлива лише якщо неможливі обидві структури; обов'язкові
            # шари й взуття - якщо для них немає жодної речі.
            base_empty = [r for r in ("top", "bottom") if pools.get(r) == 0] if pools.get("full_body") == 0 else []
            if base_empty:
                base_empty.append("full_body")
            empty_roles = base_empty + [r for r in ("shoes",) if pools.get(r) == 0] + \
                [r for r in sorted(combined.require_slots) if pools.get(r) == 0]
            result.conflicts = mc.conflicts(wardrobe.items, parts, cfg, empty_roles)
            required = combined.require_slots
            for role, a, b in result.conflicts:
                name = ROLE_LABELS.get(role, role).capitalize()
                if b and role in required:
                    result.reasons.append(f"{name}: потрібен для «{a}», але для «{b}» не підходить жодна річ.")
                elif b:
                    result.reasons.append(f"{name}: немає речей, допустимих одночасно для «{a}» і «{b}».")
                else:
                    result.reasons.append(f"{name}: немає придатних речей для «{a}».")
            if not result.reasons and result.preference_note:
                result.reasons.append(f"З річчю «{result.preference_note}» жоден образ не відповідає вимогам усіх "
                                      "вибраних подій одночасно. Приберіть побажання або позначте одну з подій як "
                                      "окремий образ.")
            if not result.reasons:
                result.reasons.append("Жоден образ із ваших речей не відповідає вимогам усіх вибраних подій одночасно. "
                                      "Позначте одну з подій як окремий образ або змініть умови.")
        result.seconds = time.perf_counter() - started
        return result

    if capture is not None:
        capture.extend(frozenset(zip((i.id for i in o.candidate.items), o.candidate.roles)) for o in scored)

    feedbacks = None
    if use_feedback if use_feedback is not None else feedback_enabled(base_inp.rank_cfg):
        from .. import feedback as fb
        t0 = time.perf_counter()
        pk_of = {k: i.pk for k, i in wardrobe.by_id.items()}
        built = [fb.build(profile, rated_context(ev.request, ctx), cfg["class_cuts"], pk_of)
                 for ev, ctx in zip(events, ctxs)]
        if built and built[0].ratings:           # без оцінок профілю - елемента в ключах немає (як на «Образах»)
            feedbacks = built
            result.feedback = "single" if len(built) == 1 else "multi"
        result.feedback_seconds = time.perf_counter() - t0

    # Групові ключі: для кожної події - її умови й вигляд образу (без знімних речей там, де їх не вдягають).
    t0 = time.perf_counter()
    views = []
    strip = mc.group_strips(parts, cfg)
    for part in parts:
        inp = dataclasses.replace(base_inp, ctx=part.ctx, venue_key=venue_key_of(part.ctx))
        views.append((inp, (lambda c, ctx=part.ctx: mc.event_view(c, ctx, cfg, strip))))
    model_key_fn, sort_key_fn, describe = group_rankers(views, base_inp, feedbacks)
    repeats = cfg.get("diversity_max_item_repeats")
    # Бажана річ за умовою є в кожному образі, тож обмеження повторів на неї не діє (на решту речей - як завжди).
    exempt = {k for k, it in wardrobe.by_id.items() if preference is not None and preference.item_pk is not None
              and it.pk == preference.item_pk}
    selected, streams, _ = select_recommendations(scored, base_inp, top_n, repeats,
                                                  start=base_inp.rank_cfg.get("shortlist_size", 50),
                                                  model_key_fn=model_key_fn, sort_key_fn=sort_key_fn,
                                                  exempt_ids=exempt)
    result.rank_seconds = time.perf_counter() - t0
    for rank, outfit in enumerate(selected, start=1):
        c = outfit.candidate
        _, removable = cr.split_outfit(c, cfg)
        removable_ids = {i.id for i, _ in removable}
        items = [OutfitItem(wardrobe.by_id[i.id], role, ROLE_LABELS.get(role, role), i.id in removable_ids)
                 for i, role in zip(c.items, c.roles)]
        items.sort(key=lambda p: ROLE_ORDER.get(p.role, 9))
        keys = describe(outfit)
        keys["stream"] = streams[rank - 1]
        result.outfits.append(OutfitView(rank, outfit.q_vis, items, combined.user_notes(c), keys, float(outfit.logit)))
    result.seconds = time.perf_counter() - started
    return result
