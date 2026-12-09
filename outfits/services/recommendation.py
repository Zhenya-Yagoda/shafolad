"""Запит рекомендації: умови використання одягу -> структурні правила й правила за умовами -> модель C -> відбір.

Послідовність run():
1. ефективні правила профілю (персональні погодні параметри) і умови використання з події, місця й погоди;
   опади з прогнозу впливають лише на ранжування;
2. гардероб профілю в поданні генератора (build_wardrobe): підтверджені характеристики речей мають пріоритет;
3. у режимі lexicographic - вхідні дані ранжування (уподобання, історія використання одягу, оцінки) і вилучення
   речей виключених підкатегорій;
4. обмеження генератора (build_constraints), генерація кандидатів і оцінка моделлю C;
5. відбір образів, пояснення «Чому цей образ?» і поділ на основний комплект і знімні шари.

Параметри за замовчуванням : top_n = 8, max_candidates = 3000,
seed = 42, обмеження повторів речі - diversity_max_item_repeats з context_rules.json.

Режим відбору (змінна середовища OUTFITS_RANKING):
- lexicographic (типово): модель C оцінює всіх кандидатів, а ranking.select_recommendations будує адаптивний
  короткий список і чергує базову (за моделлю C) і персоналізовану стратегії ранжування з погодними
  пріоритетами, уподобаннями, подією, історією використання одягу й зворотним зв'язком з оцінок;
- legacy: відбір recommend() експериментальної реалізації (спадання q_vis, обмеження повторів).
Модель C і жорсткі правила від режиму не залежать.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import numpy as np

from wardrobe.digitization import config as digit_config

# «.engine» - це outfits/services/engine.py (завантаження ядра й моделі C),
# «..engine» - пакет outfits/engine (перенесений код дослідного модуля).
from .engine import EngineUnavailable, get_engine, get_rules
from .items import build_wardrobe

import os

TOP_N = 8
MAX_CANDIDATES = 3000
SEED = 42
MODE_LEGACY = "legacy"            #  відбір за q_vis моделі C
MODE_LEXICOGRAPHIC = "lexicographic"   # короткий список моделі C + пріоритети (ranking.py)


def default_mode():
    """Режим відбору зі змінної середовища OUTFITS_RANKING; невідоме значення - lexicographic."""
    value = os.environ.get("OUTFITS_RANKING", MODE_LEXICOGRAPHIC).lower()
    return value if value in (MODE_LEGACY, MODE_LEXICOGRAPHIC) else MODE_LEXICOGRAPHIC

# Порядок ролей у картці образу та назви ролей для користувача.
ROLE_ORDER = {"outer": 0, "mid": 1, "top": 2, "full_body": 2, "bottom": 3, "shoes": 4, "accessory": 5}
ROLE_LABELS = {"outer": "верхній одяг", "mid": "середній шар", "top": "верх", "full_body": "суцільний одяг",
               "bottom": "низ", "shoes": "взуття", "accessory": "аксесуар"}
# Ключ місця у формі -> (venue, commute) для правил.
VENUE_CHOICES = {
    "outdoor": ("outdoor", False),
    "indoor_commute": ("indoor", True),
    "indoor": ("indoor", False),
    "unknown": (None, False),
}
VENUE_LABELS = {"outdoor": "надворі", "indoor_commute": "у приміщенні, з дорогою надворі",
                "indoor": "у приміщенні, без дороги надворі", "unknown": "місце невідоме"}


@dataclass
class RecommendationRequest:
    """Параметри запиту з форми «Образи»."""
    event: str
    day: date
    t_min: float | None = None
    t_max: float | None = None
    formality: int | None = None          # None - значення за замовчуванням події
    venue: str | None = None              # ключ VENUE_CHOICES або None - за замовчуванням події
    precipitation: object | None = None   # PrecipitationInfo з прогнозу; None - опади не враховуються (ручна температура)


@dataclass
class OutfitItem:
    """Річ у картці образу: предмет гардероба, роль і чи є вона знімним шаром."""
    item: object
    role: str
    role_label: str
    removable: bool


@dataclass
class OutfitView:
    """Образ для показу: речі, примітки й службові дані ранжування та оцінювання."""
    rank: int
    q_vis: float                           # зберігається, але користувачу не показується
    items: list
    notes: list
    keys: dict = field(default_factory=dict)   # пріоритети нового режиму (для порівняння й діагностики)
    logit: float = 0.0
    position: int | None = None            # номер у блоці стратегії на сторінці (лише подання)
    rating: object | None = None           # наявна оцінка саме цієї картки за ключем ідентичності (лише подання)
    rating_token: str = ""                 # підписані дані картки для оцінювання
    rating_key: str = ""
    has_temperature: bool = False


@dataclass
class RecommendationResult:
    """Результат запиту: образи, примітки про умови, причини порожнього результату й діагностика."""
    outfits: list = field(default_factory=list)
    context_lines: list = field(default_factory=list)
    defaults_text: str = ""
    empty_reasons: list = field(default_factory=list)
    technical: list = field(default_factory=list)
    excluded: dict = field(default_factory=dict)
    candidates: int = 0
    wardrobe_size: int = 0
    venue_key: str | None = None
    formality: int | None = None
    error: str = ""
    mode: str = ""
    seconds: float = 0.0
    shortlist_size: int = 0
    weather_lines: list = field(default_factory=list)   # опади й порада щодо парасольки (лише за прогнозом)
    personal_signals: dict = field(default_factory=dict)  # які персональні дані були доступні персоналізованій стратегії
    rain: bool | None = None               # ознаки опадів, використані в ранжуванні; None - опади не враховувались
    snow: bool | None = None
    # Лише для аналітики правил за умовами використання (context_snapshot.py): посилання на вже обчислені
    # об'єкти запуску; знімок будується після вимірювання тривалості й посилання скидається. На підбір не впливає.
    analytics_source: dict | None = field(default=None, repr=False, compare=False)


def context_for(request: RecommendationRequest, rules):
    """Умови використання одягу для запиту; якщо задано лише одну температуру, вона береться за обидві."""
    from ..engine import context_rules as cr
    kwargs = {}
    if request.formality is not None:
        kwargs["formality"] = int(request.formality)
    if request.venue is not None:
        venue, commute = VENUE_CHOICES[request.venue]
        kwargs["venue"] = venue
        kwargs["commute"] = commute
    t_low, t_high = request.t_min, request.t_max
    if t_low is not None and t_high is None:
        t_high = t_low
    if t_high is not None and t_low is None:
        t_low = t_high
    return cr.resolve_event_context(rules.cfg, request.day, request.event, t_low=t_low, t_high=t_high, **kwargs)


def venue_key_of(ctx) -> str:
    """Ключ місця для форми й ранжування за фактичними умовами (зворотне до VENUE_CHOICES)."""
    if ctx.venue == "outdoor":
        return "outdoor"
    if ctx.venue == "indoor":
        return "indoor_commute" if ctx.commute else "indoor"
    return "unknown"


def _ranking_inputs(profile, wardrobe, ctx, venue_key, rules):
    """Вхідні дані ранжування з профілю й множина виключених підкатегорій.

    Пороги ranking.json, пов'язані з межами температурних класів, беруться з ефективних погодних параметрів
    профілю (ranking_config_for).
    """
    from wardrobe.models import PREF_EXCLUDED, PREF_PREFERRED, PREF_UNPREFERRED, ProfileColor, ProfileSubcategory
    from django.db.models import Count
    from ..models import WearRecordItem
    from .ranking import RankingInputs, load_ranking_config
    from .weather_settings import ranking_config_for
    colors = list(ProfileColor.objects.filter(profile=profile).values_list("color_id", "preference"))
    subcats = list(ProfileSubcategory.objects.filter(profile=profile).values_list("subcategory_id", "preference"))
    wear = dict(WearRecordItem.objects.filter(profile=profile).values("item_id").annotate(n=Count("record"))
                .values_list("item_id", "n"))
    by_pk = {item.pk: key for key, item in wardrobe.by_id.items()}
    return RankingInputs(
        ctx=ctx, venue_key=venue_key, reference=rules.reference, rank_cfg=ranking_config_for(rules, load_ranking_config()),
        class_cuts=rules.cfg["class_cuts"], confirmed_warmth=wardrobe.confirmed_warmth,
        color_of={k: i.color_id for k, i in wardrobe.by_id.items()},
        subcategory_of={k: i.subcategory_id for k, i in wardrobe.by_id.items()},
        preferred_colors={c for c, p in colors if p == PREF_PREFERRED},
        unpreferred_colors={c for c, p in colors if p == PREF_UNPREFERRED},
        preferred_subcategories={s for s, p in subcats if p == PREF_PREFERRED},
        wear_count={by_pk[pk]: n for pk, n in wear.items() if pk in by_pk},
        precip_cfg=rules.cfg.get("precipitation") or {},
    ), {s for s, p in subcats if p == PREF_EXCLUDED}


def _rating_feedback(profile, request: RecommendationRequest, result: RecommendationResult, wardrobe, rules):
    """Зворотний зв'язок з оцінок для цієї рекомендації (feedback.py) або None, якщо оцінок немає.

    Умови запиту подаються так само, як вони зберігаються разом з оцінкою (views._attach_ratings
    і ratings.card_payload).
    """
    from .. import feedback as fb
    lo, hi = request.t_min, request.t_max
    if lo is not None and hi is None:
        hi = lo
    if hi is not None and lo is None:
        lo = hi
    current = fb.context_of(event=request.event, formality=result.formality, venue_key=result.venue_key,
                            t_min=lo, t_max=hi, rain=result.rain, snow=result.snow)
    built = fb.build(profile, current, rules.cfg["class_cuts"], {k: i.pk for k, i in wardrobe.by_id.items()})
    return built if built.ratings else None


def run(profile, request: RecommendationRequest, mode: str | None = None,
        max_candidates: int = MAX_CANDIDATES, apply_exclusions: bool = True,
        capture: list | None = None, use_feedback: bool | None = None) -> RecommendationResult:
    """Формує рекомендації для профілю (послідовність кроків - в описі модуля).

    apply_exclusions=False (лише для порівняння режимів): лексикографічний відбір без вилучення виключених
    підкатегорій, тобто на тих самих кандидатах, що й режим legacy.
    use_feedback: None - за перемикачем rating_feedback.enabled у ranking.json; True/False - примусово (порівняння).
    Зворотний зв'язок з оцінок діє лише тут (сторінка «Образи») і лише в лексикографічному режимі; денний підбір
    календаря (day_outfits) і капсули його не отримують. capture (лише для порівняння) збирає склад і логіт
    кожного оціненого кандидата.
    """
    import time
    from ..engine import context_rules as cr
    from ..engine import outfit_generator as og
    from ..engine import recommend as rc

    started = time.perf_counter()
    mode = mode or default_mode()
    result = RecommendationResult(mode=mode)
    try:
        engine = get_engine()
    except EngineUnavailable as exc:
        result.error = exc.user_message
        return result
    from .weather_settings import rules_for
    rules = rules_for(profile, engine.rules)        # погодні параметри профілю (запропоновані або власні)
    ctx = context_for(request, rules)
    if request.precipitation is not None:
        import dataclasses
        from .precipitation import assess
        pa = assess(request.precipitation, rules.cfg, venue_key_of(ctx))
        ctx = dataclasses.replace(ctx, rain=pa.rain, snow=pa.snow)
        result.weather_lines = pa.notes
        result.rain = pa.rain if request.precipitation.rain_mm is not None else None
        result.snow = pa.snow if request.precipitation.snowfall_cm is not None else None
    result.venue_key = venue_key_of(ctx)
    result.formality = ctx.formality
    result.context_lines = list(ctx.notes)
    result.defaults_text = rc.default_values_text(ctx, rules.cfg)

    wardrobe = build_wardrobe(profile, digit_config.fashionclip_revision())
    inputs = None
    if mode == MODE_LEXICOGRAPHIC:
        inputs, excluded_subcats = _ranking_inputs(profile, wardrobe, ctx, result.venue_key, rules)
        enabled = (inputs.rank_cfg.get("rating_feedback") or {}).get("enabled", False)
        if use_feedback if use_feedback is not None else enabled:
            inputs.feedback = _rating_feedback(profile, request, result, wardrobe, rules)
        result.personal_signals = {
            "preferences": bool(inputs.preferred_colors or inputs.unpreferred_colors or inputs.preferred_subcategories),
            "wear_history": any(n > 0 for n in inputs.wear_count.values()),
            "ratings": inputs.feedback is not None,
        }
        if excluded_subcats and apply_exclusions:
            # Жорстке обмеження лексикографічного режиму: речі виключених підкатегорій не беруть участі в підборі.
            kept = [i for i in wardrobe.items if wardrobe.by_id[i.id].subcategory_id not in excluded_subcats]
            dropped = len(wardrobe.items) - len(kept)
            if dropped:
                wardrobe.excluded["виключена підкатегорія в персональних параметрах"] = dropped
            wardrobe.items = kept
    result.excluded = wardrobe.excluded
    result.wardrobe_size = len(wardrobe.items)

    constraints = cr.build_constraints(wardrobe.items, ctx, rules.reference, rules.cfg,
                                       wardrobe.confirmed_warmth, wardrobe.overrides)
    scorer = engine.scorer

    def score_fn(candidates):
        """Логіти моделі C для пакета кандидатів (вектори речей і їхні типи Polyvore)."""
        batch = [(np.stack([wardrobe.vectors[i.id] for i in c.items]), [i.polyvore_type for i in c.items])
                 for c in candidates]
        logits = scorer.logit_many(batch)
        if capture is not None:   # лише для порівняння режимів: склад кожного оціненого кандидата і його логіт
            capture.extend((tuple(sorted(i.id for i in c.items)), round(float(z), 5)) for c, z in zip(candidates, logits))
        return logits

    repeats = rules.cfg.get("diversity_max_item_repeats")
    try:
        if mode == MODE_LEXICOGRAPHIC:
            # Повертаються всі оцінені кандидати, впорядковані за логітом, без обмеження повторів (модель C
            # запускається один раз). Короткий список (спочатку shortlist_size найкращих, за нестачі образів
            # удвічі більший) і чергування стратегій будує ranking.select_recommendations.
            rec = rc.recommend(wardrobe.items, rules.structure, score_fn, constraints,
                               top_n=max_candidates, max_candidates=max_candidates,
                               seed=SEED, max_item_repeats=None)
        else:
            rec = rc.recommend(wardrobe.items, rules.structure, score_fn, constraints, top_n=TOP_N,
                               max_candidates=max_candidates, seed=SEED, max_item_repeats=repeats)
    except rc.ScoringError as exc:
        result.error = "Підбір образів зараз неможливий: не вдалося оцінити сумісність речей."
        result.technical = [str(exc)]
        return result
    result.candidates = rec.n_candidates
    selected = rec.outfits
    streams = []
    if mode == MODE_LEXICOGRAPHIC and selected:
        from .ranking import describe_keys, select_recommendations
        selected, streams, result.shortlist_size = select_recommendations(
            selected, inputs, TOP_N, repeats, start=inputs.rank_cfg.get("shortlist_size", 50))

    result.analytics_source = {"rules": rules, "ctx": ctx, "inputs": inputs, "wardrobe": wardrobe,
                               "constraints": constraints, "selected": selected, "streams": streams}
    if rec.empty:
        pools = rec.pools or {}
        missing = [ROLE_LABELS[r] for r in ("top", "bottom", "full_body", "shoes") if pools.get(r) == 0]
        if missing:
            result.empty_reasons.append("Після правил для цих умов не лишилось придатних речей: " + ", ".join(missing) + ".")
        if not wardrobe.items:
            result.empty_reasons.append("У гардеробі немає речей, готових до підбору: потрібні речі, підкатегорії яких використовуються в образах, з опрацьованими фото.")
        if constraints.active:
            result.empty_reasons.append("Діяли правила: " + "; ".join(constraints.active) + ".")
        result.technical = list(rec.empty_reason)
        return result

    # Картки образів: речі впорядковано за ROLE_ORDER, знімні шари позначено, примітки - для користувача.
    for rank, outfit in enumerate(selected, start=1):
        c = outfit.candidate
        main, removable = cr.split_outfit(c, rules.cfg)
        removable_ids = {i.id for i, _ in removable}
        parts = [OutfitItem(wardrobe.by_id[i.id], role, ROLE_LABELS.get(role, role), i.id in removable_ids)
                 for i, role in zip(c.items, c.roles)]
        parts.sort(key=lambda p: ROLE_ORDER.get(p.role, 9))
        keys = describe_keys(outfit, inputs) if inputs is not None else {"logit": float(outfit.logit)}
        if streams:
            keys["stream"] = streams[rank - 1]
        result.outfits.append(OutfitView(rank, outfit.q_vis, parts, constraints.user_notes(c), keys, float(outfit.logit)))
    result.seconds = time.perf_counter() - started
    return result


STRATEGY_COLUMNS = (
    # Тексти для користувача: базова (C) і персоналізована (P) стратегії ранжування.
    ("C", "За сумісністю", "Речі в цих образах найкраще поєднуються між собою за оцінкою системи."),
    ("P", "Для вас", "Образи з урахуванням ваших улюблених кольорів і речей, події, речей, які ви вдягали рідше, "
                     "та ваших оцінок образів."),
)
NO_PERSONAL_NOTE = ("Ця добірка стане точнішою, коли ви позначите улюблені кольори й речі в параметрах, почнете "
                    "відмічати, що вдягали, або оцінювати образи.")
PERSONAL_SIGNAL_KEYS = ("preferences", "wear_history", "ratings")    # ті самі джерела, що й personal_signals у run()


# Причина виключення речі з build_wardrobe -> пояснення для користувача.
EXCLUDED_TEXT = {
    "виключена підкатегорія в персональних параметрах": "їхні підкатегорії ви виключили в параметрах профілю",
    "підкатегорія не бере участі в образах": "ці підкатегорії не використовуються в образах",
    "підкатегорія не описана в таблиці ролей модуля": "ці підкатегорії поки не підтримуються підбором",
    "немає вектора FashionCLIP": "фото цих речей ще не оброблено",
    "вектор іншої ревізії FashionCLIP": "фото цих речей потрібно обробити повторно",
}


def excluded_lines(result: RecommendationResult) -> list:
    """Зрозумілі користувачу пояснення, чому частина речей не потрапила в підбір (причини - з побудови гардероба)."""
    return [f"Не враховано речей: {n} – {EXCLUDED_TEXT.get(reason, reason)}."
            for reason, n in (result.excluded or {}).items()]


def strategy_columns(result: RecommendationResult):
    """Подання результату двома блоками: образи базової (C) і персоналізованої (P) стратегій.

    Лише групування вже відібраних образів за позначкою стратегії: почерговий відбір, усунення дублікатів, спільні
    обмеження повторів і порядок усередині кожної стратегії не змінюються. Без позначок стратегій (режим legacy)
    повертає None - сторінка показує один список.
    """
    if not result.outfits or any("stream" not in o.keys for o in result.outfits):
        return None
    columns = []
    for code, title, subtitle in STRATEGY_COLUMNS:
        outfits = [o for o in result.outfits if o.keys["stream"] == code]
        for k, o in enumerate(outfits, start=1):
            o.position = k
        note = ""
        if code == "P" and not any(result.personal_signals.get(k) for k in PERSONAL_SIGNAL_KEYS):
            note = NO_PERSONAL_NOTE
        columns.append({"code": code, "title": title, "subtitle": subtitle, "note": note, "outfits": outfits})
    return columns


def event_options():
    """Типи подій, допустимі рівні формальності й типові значення для форми."""
    rules = get_rules()
    from ..engine import context_rules as cr
    out = []
    for code, ev in rules.events.items():
        if ev.default_venue == "outdoor":
            venue = "outdoor"
        elif ev.default_venue == "indoor":
            venue = "indoor_commute" if ev.default_commute else "indoor"
        else:
            venue = "unknown"
        out.append({"code": code, "label": ev.label, "formality": ev.formality,
                    "formality_options": list(ev.formality_options), "venue": venue})
    return out
