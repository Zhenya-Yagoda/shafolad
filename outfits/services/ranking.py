"""Лексикографічне ранжування рекомендацій за двома стратегіями:
базовою (C) та персоналізованою (P).

Послідовність формування рекомендацій:
1. Генерація кандидатів із дотриманням жорстких правил.
   Речі виключених підкатегорій вилучаються до генерації.
2. Оцінювання кандидатів моделлю C та впорядкування
   за спаданням логіта.
3. Формування короткого списку з K найкращих кандидатів
   (shortlist_size з ranking.json, типово 50).
4. Ранжування короткого списку за двома стратегіями.
5. Почерговий відбір образів з обох стратегій
   із дотриманням обмежень повторів.
6. Якщо сформовано менше top_n образів, короткий список
   подвоюється, а ранжування та відбір повторюються.
   Повторне оцінювання моделлю C не проводиться.

Лексикографічні ключі:

Базова стратегія C (model_key):
    (погода, опади, відкрите взуття, тепле на теплому,
     [відгук C], -логіт)

Персоналізована стратегія P (sort_key):
    (погода, опади, відкрите взуття, тепле на теплому,
     [відгук P], уподобання, подія, використання, -логіт)

Ключі порівнюються поелементно. Наступний елемент
враховується лише за рівності попередніх.
Менше значення відповідає вищому пріоритету.
За повної рівності використовуються відсортовані
ідентифікатори речей.

Зміст ключів:
- погода (weather_key): пріоритет відповідних температурі
  шарів одягу з урахуванням місця використання;
- опади (precipitation_key): пріоритет закритого взуття,
  плаща за дощу та теплого верхнього одягу за снігу;
- відкрите взуття (open_shoes_key): зниження пріоритету
  предметів із визначеного переліку за прохолодної погоди;
- тепле на теплому (warm_on_warm_key): зниження пріоритету
  поєднання теплого верху з теплим середнім шаром
  у визначеному температурному інтервалі;
- відгук: у базовій стратегії знижує негативно оцінені образи,
  у персоналізованій підвищує позитивно оцінені та знижує
  негативно й неоднозначно оцінені образи. Враховується
  лише за увімкненого зворотного зв'язку та точного збігу
  складу основних речей і їхніх ролей;
- уподобання: кількість речей небажаного кольору та
  від'ємна кількість речей бажаного кольору або підкатегорії.
  Небажаний колір має вищий пріоритет;
- подія: наявність пріоритетної для події ролі;
- використання: середня кількість підтверджених використань
  основних речей. Перевага надається рідше використаним речам.
  Давність останнього використання не враховується.

Основні речі - предмети всіх ролей, крім accessory.

Температурні пороги визначаються конфігураціями
context_rules.json та ranking.json. Частина порогів
ранжування залежить від персональних налаштувань погоди
через weather_settings.RANKING_LINKS.

Погодні ключі нейтральні в приміщенні без дороги
та за невідомого місця використання.
Ключі впорядковують допустимі образи, не змінюючи
жорстких правил формування.

Відбір здійснюється почергово: C, P, C, P, ...
Однакові набори речей не повторюються.
Обмеження повторів спільні для обох стратегій:
max_repeats для речей та max(max_repeats, shoes_max_repeats)
для взуття, з урахуванням передбачених винятків.
Якщо одну стратегію вичерпано, відбір продовжується з іншої.

Для підбору образів на кілька подій календар передає
власні функції ключів ранжування.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from ..feedback import C_KEY, NEUTRAL, P_KEY
from .engine import CONFIG_DIR   # services/engine.py ; CONFIG_DIR - папка конфігурацій ядра

MAIN_EXCLUDED_ROLES = {"accessory"}     # «основні речі» - усі ролі, крім цих
LAYER_ROLES = ("mid", "outer")
BASE_ROLES = ("top", "full_body")


def load_ranking_config():
    """Системна конфігурація ранжування (ranking.json)."""
    with open(CONFIG_DIR / "ranking.json", encoding="utf-8") as f:
        return json.load(f)


def temperature_class(t, cuts):
    """Клас температури за межами class_cuts (H, W, M, C, F) або None без температури."""
    if t is None:
        return None
    for name in ("H", "W", "M", "C"):
        if t >= cuts[name]:
            return name
    return "F"


@dataclass
class RankingInputs:
    """Вхідні дані ключів ранжування: умови використання, конфігурація й персональні дані профілю."""
    ctx: object
    venue_key: str
    reference: dict
    rank_cfg: dict
    class_cuts: dict
    confirmed_warmth: dict = field(default_factory=dict)      # id -> 1..3
    color_of: dict = field(default_factory=dict)              # id -> color_id | None
    subcategory_of: dict = field(default_factory=dict)        # id -> subcategory_id
    preferred_colors: set = field(default_factory=set)
    unpreferred_colors: set = field(default_factory=set)
    preferred_subcategories: set = field(default_factory=set)
    wear_count: dict = field(default_factory=dict)            # id -> кількість підтверджених використань
    precip_cfg: dict = field(default_factory=dict)            # блок "precipitation" з context_rules.json
    feedback: object = None                                   # feedback.Feedback або None (без зворотного зв'язку)


def _warmth(item, inp):
    """Утеплення речі: підтверджене користувачем, інакше типове для підкатегорії (w_typ), або None."""
    if item.id in inp.confirmed_warmth:
        return inp.confirmed_warmth[item.id]
    ref = inp.reference.get(item.code)
    return ref.w_typ if ref is not None else None


def weather_mode(ctx, cuts, cool_cfg=None):
    """None, "W" (тепло), "H" (спека), "COOL" (прохолодно) або "FRESH" (свіжо) для м'якого погодного пріоритету.

    COOL / FRESH (лише якщо задано cool_cfg з ranking.json): T_max нижче cool_cfg["t_max_below"] (18 °C);
    FRESH - коли ще й T_min нижче cool_cfg["fresh_t_min_below"] (12 °C). Без T_min береться T_max.
    """
    t_low, t_high = ctx.t_low, ctx.t_high
    if t_high is None:
        return None
    if t_low is None:
        t_low = t_high
    if t_low >= cuts["W"] and t_high >= cuts["H"]:
        return "H"
    if t_high >= cuts["W"]:
        return "W"
    if cool_cfg and t_high < cool_cfg.get("t_max_below", cuts["W"]):
        return "FRESH" if t_low < cool_cfg.get("fresh_t_min_below", 12) else "COOL"
    return None


def weather_key(candidate, inp):
    """Погодний ключ (пара чисел, менше - краще); правила для кожного режиму - в описі модуля."""
    hot_class = weather_mode(inp.ctx, inp.class_cuts, inp.rank_cfg.get("cool_outer_priority"))
    if hot_class is None or inp.venue_key in ("indoor", "unknown"):
        return (0, 0)
    if hot_class in ("COOL", "FRESH"):
        # Прохолодно (T_max < 18 °C): вище образи з верхнім шаром для вулиці; свіжо (ще й T_min < 12 °C) -
        # серед них вище outer з утепленням від 2. Лише ранжування: жорсткі правила не змінюються.
        outers = [item for item, role in zip(candidate.items, candidate.roles) if role == "outer"]
        no_outer = 0 if outers else 1
        if hot_class == "COOL" or not outers:
            return (no_outer, 0)
        w = _warmth(outers[0], inp)
        return (0, 1 if (w is not None and w < 2) else 0)
    exposed = LAYER_ROLES if inp.venue_key == "outdoor" else ("outer",)
    heavy_codes = set(inp.rank_cfg.get("heat_heavy_layer_codes", []))
    heavy = light = 0
    for item, role in zip(candidate.items, candidate.roles):
        if role in exposed:
            w = _warmth(item, inp)
            if item.code in heavy_codes or (w is not None and w >= 2):
                heavy += 1
            else:
                light += 1
        elif role in BASE_ROLES and inp.venue_key == "outdoor" and item.code in heavy_codes:
            heavy += 1
    return (heavy, light) if hot_class == "H" else (heavy, 0)


def preference_key(candidate, inp):
    """Ключ уподобань: (речі небажаного кольору, -речі бажаного кольору чи підкатегорії); аксесуари не рахуються."""
    unpref = pref = 0
    for item, role in zip(candidate.items, candidate.roles):
        if role in MAIN_EXCLUDED_ROLES:
            continue
        color = inp.color_of.get(item.id)
        if color is not None and color in inp.unpreferred_colors:
            unpref += 1
        if (color is not None and color in inp.preferred_colors) or inp.subcategory_of.get(item.id) in inp.preferred_subcategories:
            pref += 1
    return (unpref, -pref)


def event_key(candidate, inp):
    """0 - образ має роль, бажану для події (prefer_roles), або для події пріоритету немає; інакше 1."""
    rule = inp.rank_cfg.get("event_style_priority", {}).get(inp.ctx.event or "")
    if not rule:
        return 0
    return 0 if any(role in rule.get("prefer_roles", []) for role in candidate.roles) else 1


def wear_key(candidate, inp):
    """Середня кількість підтверджених використань основних речей образу (менше - вище в персоналізованій)."""
    counts = [inp.wear_count.get(item.id, 0) for item, role in zip(candidate.items, candidate.roles)
              if role not in MAIN_EXCLUDED_ROLES]
    return sum(counts) / len(counts) if counts else 0.0


def open_shoes_key(candidate, inp):
    """1 - якщо в образі є річ із кодами open_shoes_priority.codes (типово босоніжки, сандалі й шорти, у будь-якій
    ролі), T_min нижче t_min_below, T_max нижче t_max_below і образ використовується надворі або в приміщенні з
    дорогою; інакше 0.

    Пороги беруться з ефективної конфігурації ранжування inp.rank_cfg: типово 18 і 25 °C, у власному режимі
    погодних налаштувань - межі «тепло» і «спека» профілю (weather_settings.RANKING_LINKS). Якщо немає однієї з
    температур, замість неї береться інша. Нейтрально (0): без температури, у приміщенні без дороги, за невідомого
    місця або без блоку open_shoes_priority. В обох стратегіях критерій іде після погодного ключа й ключа опадів.
    """
    cfg = inp.rank_cfg.get("open_shoes_priority")
    if not cfg or inp.venue_key in ("indoor", "unknown"):
        return 0
    t_low = inp.ctx.t_low if inp.ctx.t_low is not None else inp.ctx.t_high
    t_high = inp.ctx.t_high if inp.ctx.t_high is not None else t_low
    if t_low is None or t_low >= cfg.get("t_min_below", 18):
        return 0
    if t_high is not None and t_high >= cfg.get("t_max_below", 1e9):    # спекотний день: літні речі доречні
        return 0
    codes = set(cfg.get("codes", []))
    return 1 if any(item.code in codes for item in candidate.items) else 0


def warm_on_warm_key(candidate, inp):
    """1 - якщо при t_min_from <= T_min < t_min_below на верху з кодів base_codes є середній шар із mid_codes; інакше 0.

    Визначається підкатегоріями, без рівня утеплення. Без T_min береться T_max.
    """
    cfg = inp.rank_cfg.get("warm_on_warm_priority")
    if not cfg:
        return 0
    t_low = inp.ctx.t_low if inp.ctx.t_low is not None else inp.ctx.t_high
    if t_low is None or not (cfg.get("t_min_from", 12) <= t_low < cfg.get("t_min_below", 18)):
        return 0
    base = [i for i, r in zip(candidate.items, candidate.roles) if r == "top"]
    mid = [i for i, r in zip(candidate.items, candidate.roles) if r == "mid"]
    if base and mid and base[0].code in set(cfg.get("base_codes", [])) and mid[0].code in set(cfg.get("mid_codes", [])):
        return 1
    return 0


def precipitation_key(candidate, inp):
    """М'який пріоритет опадів (менше - краще); в обох стратегіях іде одразу після погодного ключа.

    Повертає (відкрите взуття за дощу чи снігу, немає плаща за дощу, немає теплого верхнього одягу за снігу),
    кожен елемент 0 або 1. Без дощу й снігу (зокрема без даних прогнозу), у приміщенні без дороги чи за невідомого
    місця - (0, 0, 0), тож порядок не змінюється.
    Відкрите взуття - взуття з кодами open_shoe_codes; плащ - outer з кодами rain_outer_codes; теплий верхній одяг -
    outer з утепленням не менше snow_outer_min_warmth (підтверджене утеплення речі, інакше типове за
    підкатегорією). Параметри - блок "precipitation" з context_rules.json (inp.precip_cfg). Жорсткі правила не
    змінюються.
    """
    rain, snow = bool(getattr(inp.ctx, "rain", False)), bool(getattr(inp.ctx, "snow", False))
    if not (rain or snow) or inp.venue_key in ("indoor", "unknown"):
        return (0, 0, 0)
    cfg = inp.precip_cfg or {}
    open_codes = set(cfg.get("open_shoe_codes", ["sandals", "flat_sandals"]))
    open_shoes = 1 if any(r == "shoes" and i.code in open_codes for i, r in zip(candidate.items, candidate.roles)) else 0
    outers = [i for i, r in zip(candidate.items, candidate.roles) if r == "outer"]
    no_raincoat = 0
    if rain:
        rain_codes = set(cfg.get("rain_outer_codes", ["raincoat"]))
        no_raincoat = 0 if any(i.code in rain_codes for i in outers) else 1
    no_warm = 0
    if snow:
        w_min = cfg.get("snow_outer_min_warmth", 2)
        no_warm = 0 if any((_warmth(i, inp) or 0) >= w_min for i in outers) else 1
    return (open_shoes, no_raincoat, no_warm)


def feedback_category(candidate, inp):
    """Категорія зворотного зв'язку (feedback.py); без нього - нейтрально."""
    fb = getattr(inp, "feedback", None)
    if fb is None:
        return NEUTRAL
    return fb.category_of(candidate)


def feedback_model_key(candidate, inp):
    """Базова стратегія: 1 - негативний відгук у відповідних умовах, інакше 0 (позитив і змішаний не змінюють)."""
    return C_KEY[feedback_category(candidate, inp)]


def feedback_personal_key(candidate, inp):
    """Персоналізована стратегія: 0 - позитивний, 1 - нейтрально, 2 - негативний або змішаний відгук."""
    return P_KEY[feedback_category(candidate, inp)]


def sort_key(outfit, inp):
    """Лексикографічний ключ персоналізованої стратегії (P).

    Елемент зворотного зв'язку додається лише за наявності відгуку (inp.feedback): без нього елемента в кортежі
    немає (порівнюють, зокрема, ключі календаря в tests_day_outfits).
    """
    c = outfit.candidate
    fb = (feedback_personal_key(c, inp),) if getattr(inp, "feedback", None) is not None else ()
    return (weather_key(c, inp), precipitation_key(c, inp), open_shoes_key(c, inp), warm_on_warm_key(c, inp),
            *fb, preference_key(c, inp),
            event_key(c, inp), wear_key(c, inp), -outfit.logit, tuple(sorted(i.id for i in c.items)))


def model_key(outfit, inp):
    """Лексикографічний ключ базової стратегії (C): погодна доречність, відгук (лише негатив), логіт моделі C."""
    c = outfit.candidate
    fb = (feedback_model_key(c, inp),) if getattr(inp, "feedback", None) is not None else ()
    return (weather_key(c, inp), precipitation_key(c, inp), open_shoes_key(c, inp), warm_on_warm_key(c, inp),
            *fb, -outfit.logit,
            tuple(sorted(i.id for i in c.items)))


STREAM_MODEL = "C"          # базова стратегія
STREAM_PERSONAL = "P"       # персоналізована стратегія


def _interleave(shortlist, inp, top_n, max_repeats, model_key_fn=None, sort_key_fn=None, exempt_ids=()):
    """Почергово бере образи з базової й персоналізованої стратегій; повертає (образи, мітки стратегій).

    Обмеження повторів спільне для обох стратегій; без max_repeats повтори не обмежуються.
    """
    model_key_fn = model_key_fn or model_key
    sort_key_fn = sort_key_fn or sort_key
    shoes_limit = max(max_repeats or 0, inp.rank_cfg.get("shoes_max_repeats", max_repeats or 0)) if max_repeats else None
    streams = {STREAM_MODEL: sorted(shortlist, key=lambda o: model_key_fn(o, inp)),
               STREAM_PERSONAL: sorted(shortlist, key=lambda o: sort_key_fn(o, inp))}
    pos = {STREAM_MODEL: 0, STREAM_PERSONAL: 0}
    chosen, tags, seen, counts = [], [], set(), {}

    def take(name):
        order = streams[name]
        while pos[name] < len(order):
            outfit = order[pos[name]]
            pos[name] += 1
            key = frozenset(i.id for i in outfit.candidate.items)
            if key in seen:
                continue
            if max_repeats and any(i.id not in exempt_ids and
                                   counts.get(i.id, 0) >= (shoes_limit if r == "shoes" else max_repeats)
                                   for i, r in zip(outfit.candidate.items, outfit.candidate.roles)):
                continue
            seen.add(key)
            for i in outfit.candidate.items:
                counts[i.id] = counts.get(i.id, 0) + 1
            chosen.append(outfit)
            tags.append(name)
            return True
        return False

    turn = [STREAM_MODEL, STREAM_PERSONAL]
    step = 0
    while len(chosen) < top_n:
        first, second = turn[step % 2], turn[(step + 1) % 2]
        if not take(first) and not take(second):
            break
        step += 1
    return chosen, tags


def select_recommendations(scored, inp, top_n, max_repeats, start=50, model_key_fn=None, sort_key_fn=None,
                           exempt_ids=()):
    """Відбір рекомендацій з усіх оцінених кандидатів.

    scored - усі оцінені кандидати (з логітами). Повертає (образи, мітки стратегій, використаний розмір K).
    Необов'язкові параметри (без них поведінка не змінюється; використовує денний підбір для кількох подій):
    model_key_fn / sort_key_fn (сигнатура (outfit, inp)) - ключі стратегій C і P замість model_key і sort_key;
    exempt_ids - речі, на які не діє обмеження повторів (бажана річ, що за умовою є в кожному образі).
    """
    ranked = sorted(scored, key=lambda o: (-o.logit, tuple(sorted(i.id for i in o.candidate.items))))
    k = max(1, start)
    while True:
        chosen, tags = _interleave(ranked[:k], inp, top_n, max_repeats, model_key_fn, sort_key_fn, exempt_ids)
        if len(chosen) >= top_n or k >= len(ranked):
            return chosen, tags, min(k, len(ranked))
        k *= 2


def describe_keys(outfit, inp):
    """Значення всіх ключів образу для діагностики й порівняння режимів."""
    c = outfit.candidate
    keys = {"weather": weather_key(c, inp), "precipitation": precipitation_key(c, inp),
            "open_shoes": open_shoes_key(c, inp), "warm_on_warm": warm_on_warm_key(c, inp),
            "preferences": preference_key(c, inp), "event": event_key(c, inp),
            "wear_mean": round(wear_key(c, inp), 3), "logit": float(outfit.logit)}
    if getattr(inp, "feedback", None) is not None:          # лише коли зворотний зв'язок увімкнено
        keys["feedback"] = feedback_category(c, inp)
    return keys
