"""Формування аналітичного знімка запуску рекомендацій образів.

Знімок формується після підбору образів і вимірювання тривалості
операції. Дані зберігаються в SystemEvent.details події outfits_run
та використовуються в адміністративній підсистемі.
На результати рекомендацій не впливає.

Структура знімка:

rule - умови застосування жорстких правил:
    wm - режим застосування погодних правил;
    cl, ch - класи мінімальної та максимальної температури;
    outer_req - обов'язковість верхнього одягу;
    cold - дія правил холоду;
    frost - дія правила морозу;
    heat - дія правил спеки;
    seasons - застосування сезонного фільтра;
    cold_override - сезонний виняток для холодної погоди.

precip - відомості про дощ і сніг.

rank - умови застосування м'яких пріоритетів ранжування:
    venue - відповідність місця умовам застосування пріоритетів;
    temp - наявність температурних даних;
    cool - прохолодні або свіжі погодні умови;
    fresh - свіжі погодні умови;
    precip - урахування опадів;
    summer - застосування пріоритету відкритого взуття.

o - характеристики кожного рекомендованого образу:
    s - стратегія ранжування (C - базова, P - персоналізована);
    outer - наявність верхнього одягу;
    outer_ok - достатність утеплення верхнього одягу;
    open_shoes - наявність відкритого взуття;
    summer - наявність предметів із переліку літніх пріоритетів;
    viol - коди порушених жорстких правил;
    f_ok - відповідність заданому рівню формальності.

f - заданий рівень формальності.
VERSION - версія структури знімка.

Ознаки визначаються на основі фактичних правил і параметрів
профілю на момент запуску. Окремі пороги для аналітики не вводяться.
"""

from __future__ import annotations

import dataclasses
import logging

log = logging.getLogger(__name__)

VERSION = 2          # 1 - погодні ознаки; 2 - додатково рівень формальності запуску й f_ok кожного образу
COLD_CLASSES = ("C", "F")          # умова рушія: require outer, заборони легкого взуття й легкого outer
FROST_CLASS = "F"
HEAT_CLASS = "H"
# Нейтральні місця всіх чотирьох м'яких пріоритетів ранжування (weather_key, precipitation_key, open_shoes_key,
# warm_on_warm_key не залежить від місця). Узгодженість із ranking.py перевіряє тест.
NEUTRAL_VENUES = ("indoor", "unknown")
# Коди порушень жорстких правил (порушення можливе лише як помилка програми: рушій такі образи відкидає).
V_OUTER_REQUIRED = "outer_required"    # холод: обов'язковий outer відсутній
V_COLD_SHOES = "cold_shoes"            # холод: взуття з w_max <= 1
V_COLD_OUTER = "cold_outer"            # холод: outer з w_max < 2
V_HEAT_MAIN = "heat_main"              # спека: основна річ у сфері дії погоди з w_min >= 3
PROBE_ID = "__context_probe__"


def _probe(codes_roles):
    """Пробний образ із умовних речей заданих кодів і ролей (лише для обчислення умов ранжування)."""
    from ..engine.outfit_generator import Candidate, Item
    items = tuple(Item(id=f"{PROBE_ID}{n}", code=code, roles=(role,), layer_group=None, accessory_group=None,
                       polyvore_type="") for n, (code, role) in enumerate(codes_roles))
    return Candidate("probe", items, tuple(role for _, role in codes_roles))


def ranking_conditions(inp) -> dict:
    """Умови чотирьох м'яких пріоритетів для цього запуску - результатом функцій ranking.py."""
    from . import ranking as rk
    ctx = inp.ctx
    venue = inp.venue_key not in NEUTRAL_VENUES
    temp = ctx.t_low is not None or ctx.t_high is not None
    cool = rk.weather_key(_probe([]), inp) == (1, 0)
    light = _probe([("__probe_outer__", "outer")])
    probe_inp = dataclasses.replace(inp, confirmed_warmth={**inp.confirmed_warmth, light.items[0].id: 1})
    fresh = cool and rk.weather_key(light, probe_inp) == (0, 1)   # у режимі H легкий шар теж дає (0, 1)
    precip = venue and bool(getattr(ctx, "rain", False) or getattr(ctx, "snow", False))
    codes = list((inp.rank_cfg.get("open_shoes_priority") or {}).get("codes", []))
    summer = bool(codes) and rk.open_shoes_key(_probe([(c, "shoes") for c in codes]), inp) == 1
    return {"venue": venue, "temp": temp, "cool": cool, "fresh": fresh, "precip": precip, "summer": summer}


def _forced_inputs(inp):
    """Пробні входи для ознак образу: надворі; FRESH; дощ; холодний (не спекотний) день."""
    cold = -1e9
    fresh_ctx = dataclasses.replace(inp.ctx, t_low=cold, t_high=cold, rain=True, snow=False)
    forced = dataclasses.replace(inp, ctx=fresh_ctx, venue_key="outdoor")
    from . import ranking as rk
    fresh_ok = rk.weather_mode(fresh_ctx, inp.class_cuts, inp.rank_cfg.get("cool_outer_priority")) == "FRESH"
    return forced, fresh_ok


def outfit_features(candidate, inp, forced, fresh_ok) -> dict:
    """Ознаки показаного образу для м'яких пріоритетів (outer, outer_ok, open_shoes, summer)."""
    from . import ranking as rk
    outers = [i for i, r in zip(candidate.items, candidate.roles) if r == "outer"]
    outer_ok = None
    if outers and fresh_ok and rk._warmth(outers[0], inp) is not None:
        # те саме утеплення (_warmth: підтверджене або типове), той самий поріг weather_key у режимі FRESH
        outer_ok = rk.weather_key(candidate, forced)[1] == 0
    return {
        "outer": bool(outers),
        "outer_ok": outer_ok,
        "open_shoes": rk.precipitation_key(candidate, forced)[0] == 1,
        "summer": rk.open_shoes_key(candidate, forced) == 1,
    }


def hard_violations(candidate, constraints, attrs) -> list:
    """Порушення жорстких погодних правил у показаному образі.

    Ті самі умови й межі, що в role_check рушія (context_rules.build_constraints), зі сферою дії погоди: надворі -
    на всі речі, у дорозі - лише на взуття й знімні шари (outer завжди знімний). Річ без характеристик довідника
    (attrs) рушій за цими правилами не перевіряє - тут так само. Правило морозу сюди не входить: його стан
    certain/possible/fail залежить від внутрішньої логіки рушія (зокрема правила піджака)
    """
    wm = constraints.weather_mode
    if wm is None or constraints.classes is None:
        return []
    from ..engine.context_rules import MAIN_ROLES
    cl, ch = constraints.classes
    out = []
    pairs = list(zip(candidate.items, candidate.roles))
    if "outer" in constraints.require_slots and "outer" not in candidate.roles:
        out.append(V_OUTER_REQUIRED)
    if cl in COLD_CLASSES:
        if any(r == "shoes" and i.id in attrs and attrs[i.id].w_max <= 1 for i, r in pairs):
            out.append(V_COLD_SHOES)
        if any(r == "outer" and i.id in attrs and attrs[i.id].w_max < 2 for i, r in pairs):
            out.append(V_COLD_OUTER)
    if ch == HEAT_CLASS:
        scope = MAIN_ROLES if wm == "outdoor" else ("shoes",)
        if any(r in scope and i.id in attrs and attrs[i.id].w_min >= 3 for i, r in pairs):
            out.append(V_HEAT_MAIN)
    return out


def lift_roles(ctx, cfg) -> tuple:
    """Шари, що можуть підвищити формальність, - той самий вираз, що в context_rules.build_constraints.

    У приміщенні з дорогою (за увімкненого features.removable_by_venue) знімний outer формальність не підвищує.
    Узгодженість із рушієм перевіряє тест (tests_formality_analytics).
    """
    venue_rules = bool(cfg.get("features", {}).get("removable_by_venue"))
    indoor_commute = venue_rules and ctx.venue == "indoor" and ctx.commute
    return ("mid",) if indoor_commute else ("mid", "outer")


def formality_ok(candidate, f, attrs, cfg, ctx) -> bool | None:
    """True / False - межа формальності комплекту (formality_capacity рушія) не нижча / нижча за f; None без f."""
    if f is None:
        return None
    from ..engine.context_rules import formality_capacity
    return formality_capacity(candidate, attrs, cfg, lift_roles(ctx, cfg))[0] >= f


def build(result) -> dict | None:
    """JSON знімка поточної версії (VERSION) для SystemEvent.details або None, якщо джерела немає."""
    src = getattr(result, "analytics_source", None)
    if not src:
        return None
    from ..engine import context_rules as cr
    rules, ctx, inputs, wardrobe = src["rules"], src["ctx"], src["inputs"], src["wardrobe"]
    constraints, selected, streams = src["constraints"], src["selected"], src["streams"]
    cl, ch = constraints.classes if constraints.classes is not None else (None, None)
    weather = constraints.weather_mode is not None
    feat = rules.cfg.get("features", {})
    seasons = bool(feat.get("seasons")) and ctx.day is not None
    override_below = rules.cfg.get("season", {}).get("cold_override_t_low", 6)   # як у build_constraints
    snap = {
        "v": VERSION,
        "kind": "outfits",
        "mode": result.mode,
        "venue": result.venue_key,
        "wm": constraints.weather_mode,
        "cl": cl,
        "ch": ch,
        "rule": {
            "outer_req": "outer" in constraints.require_slots,
            "cold": weather and cl in COLD_CLASSES,
            "frost": weather and cl == FROST_CLASS,
            "heat": weather and ch == HEAT_CLASS,
            "seasons": seasons,
            "cold_override": bool(seasons and weather and ctx.t_low < override_below),
        },
        "precip": {"rain": result.rain, "snow": result.snow},
        "f": constraints.context.formality,
        "rank": ranking_conditions(inputs) if inputs is not None else None,
        "o": [],
    }
    if not selected:
        return snap
    candidates = [o.candidate for o in selected]
    shown = {i.id: i for c in candidates for i in c.items}
    attrs = cr.build_attrs(list(shown.values()), rules.reference, rules.cfg, wardrobe.confirmed_warmth,
                           wardrobe.overrides)
    forced, fresh_ok = _forced_inputs(inputs) if inputs is not None else (None, False)
    for n, c in enumerate(candidates):
        row = {"s": streams[n] if n < len(streams) else None}
        if inputs is not None:
            row.update(outfit_features(c, inputs, forced, fresh_ok))
        row["viol"] = hard_violations(c, constraints, attrs)
        row["f_ok"] = formality_ok(c, constraints.context.formality, attrs, rules.cfg, constraints.context)
        snap["o"].append(row)
    return snap


def safe_build(result) -> dict | None:
    """Знімок лише за активного журналу; будь-яка помилка - None (підбір не переривається)."""
    try:
        from administration import journal
        if not journal.journal_state()[0]:
            return None
        return build(result)
    except Exception as exc:  # noqa: BLE001 - аналітика не має ламати підбір
        log.error("Знімок контексту не побудовано: %s", type(exc).__name__)
        return None
    finally:
        try:
            result.analytics_source = None      # посилання на гардероб і обмеження більше не потрібні
        except Exception:  # noqa: BLE001
            pass
