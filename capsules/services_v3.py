"""Підготовка даних для формування капсули, подання результату та збереження.

Послідовність form_universal:
- conditions_from_form: визначення погодних умов за вибраним режимом;
- spec_from_form: формування вимог щодо ситуацій, особливих подій та аксесуарів;
- UniversalProblem: побудова задачі на гардеробі профілю без вилучених користувачем речей;
- solve_universal: формування капсульного набору;
- _build та make_draft: підготовка подання результату й чернетки для збереження.

Для кожної основи відображаються повні комплекти за умовами, у яких вони допустимі.
За відсутності допустимого комплекту відповідна умова не вважається покритою цією основою.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace

from .engine.model import BASE_ROLES
from .engine.requirements import forecast_conditions, manual_condition, season_condition
from .forms_v3 import ACCESSORY_LABELS, KIND_LABELS, VARIANT_LABELS, form_params, occasions_of


class CapsuleInputError(Exception):
    """Помилка вхідних даних, яку треба показати користувачеві (наприклад, недоступний прогноз)."""


@dataclass
class DayOutfit:
    """Речі одного комплекту в поданні рекомендацій (для шаблонів і «Дошки образу»)."""
    rank: int
    items: list                                   # outfits.services.recommendation.OutfitItem (як у рекомендаціях)


SEASON_NOTE = "Підбір за сезоном речей без урахування конкретної температури."
DAYS_WARNING = "Ви вибрали більше образів, ніж днів. За потреби зменште кількість образів."
SUMMARY_MAX_CONDITIONS = 3      # більше погодних умов у підписі не перелічуються: подробиці - в «Умови докладно»


@dataclass
class RequirementView:
    """Вимога для показу: підпис, вид групи, потрібно й досягнуто."""
    label: str
    kind: str
    required: int
    achieved: int

    @property
    def ok(self):
        """Чи виконано вимогу."""
        return self.achieved >= self.required


@dataclass
class VariantView:
    """Комплект основи для показу: речі, умови, для яких він допустимий, і підписи."""
    rank: int                                        # унікальний номер на сторінці (для «Дошки образу»)
    contexts: list                                   # підписи «ситуація · умова», для яких комплект допустимий
    outfit: DayOutfit                                # речі комплекту (OutfitItem з ролями й знімністю)
    result: object                                   # venue_key для «Дошки образу»
    complete: bool = True
    missing: list = field(default_factory=list)      # назви груп аксесуарів, яких бракує
    summary: list = field(default_factory=list)      # стисло: «Ситуація – умови» (капсули, збережені раніше)
    lines: list = field(default_factory=list)        # [{"who": ситуації, "weather": погода}] - підписи комплекту
    details: bool = True                             # чи додає «Умови докладно» щось до підписів


@dataclass
class OutfitView:
    """Основний образ (основа) з його комплектами за умовами."""
    number: int
    base: list                                       # речі основи (Item)
    groups: list                                     # підписи вимог, у покриття яких входить основа
    variants: list
    missing_conditions: list = field(default_factory=list)   # погодні умови без допустимого комплекту
    summary: list = field(default_factory=list)      # стисло: для яких ситуацій і умов основа має повний комплект


def shown_participation(items, outfits) -> list:
    """[(Item, {"bases": x, "outfits": y})] для блоку «Що взяти» - лише за показаними образами й комплектами:
    bases - у скількох показаних образах річ входить в основу (верх, низ або суцільний одяг); outfits - у скількох
    показаних комплектах вона є в будь-якій ролі. Комплект, придатний для кількох погодних умов, показується одним
    блоком і рахується один раз; річ, що є основою одного образу й шаром в інших, рахується без дублювання.
    Потенціал усіх допустимих поєднань (engine participation, рядок «Загалом можна скласти…») - окремий показник.
    """
    bases, kits = {}, {}
    for o in outfits:
        for pk in {it.pk for it in o.base}:
            bases[pk] = bases.get(pk, 0) + 1
        for v in o.variants:
            for pk in {p.item.pk for p in v.outfit.items}:
                kits[pk] = kits.get(pk, 0) + 1
    return [(it, {"bases": bases.get(it.pk, 0), "outfits": kits.get(it.pk, 0)}) for it in items]


@dataclass
class UniversalView:
    """Подання результату капсули для шаблону: речі, образи, вимоги, примітки й час формування."""
    items: list                                      # [(Item, {"bases": x, "outfits": y})]
    accessories: list                                # [Item]
    outfits: list
    requirements: list
    coverage: int
    target: int
    fully_covered: bool
    universality: dict
    notes: list
    weather_note: str
    limit_reached: bool = False
    seconds: float = 0.0
    kind_label: str = ""
    warnings: list = field(default_factory=list)     # м'які попередження щодо параметрів (не помилки)
    timing: dict = field(default_factory=dict)       # секунди за етапами: прогноз, підготовка, підбір, сторінка
    journal_seconds: float | None = None             # неокруглено t1..t4 (без прогнозу) - лише для журналу подій

    @property
    def shared(self):
        """Речі поза основою, що входять у кожен показаний комплект (куртка, взуття, аксесуар) - показуються один раз."""
        variants = [v for o in self.outfits for v in o.variants]
        if len(variants) < 2:
            return []
        common = None
        for v in variants:
            ids = {p.item.pk for p in v.outfit.items if p.role not in BASE_ROLES}
            common = ids if common is None else common & ids
        order = [p.item for p in variants[0].outfit.items if p.item.pk in common]
        return order

    @property
    def total_items(self):
        """Кількість речей капсули разом з аксесуарами."""
        return len(self.items) + len(self.accessories)

    @property
    def selected(self):
        """Кількість показаних основних образів."""
        return len(self.outfits)

    @property
    def sections(self):
        """Вимоги, згруповані для показу: N, погода, ситуації, особливі події, аксесуари."""
        titles = (("total", "Кількість"), ("weather", "Погодні умови"), ("occasion", "Ситуації"),
                  ("dressy", "Особливі події"), ("accessories", "Аксесуари"))
        return [(title, [r for r in self.requirements if r.kind == kind]) for kind, title in titles
                if any(r.kind == kind for r in self.requirements)]


def plural(n, one, few, many):
    """Українські форми іменника після числа: 1 основа, 2 основи, 5 основ."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _num(x):
    """Число без зайвих нулів."""
    return f"{x:g}"


def short_condition(cond):
    """Короткий підпис погодної умови для карток образів: «21.11: 1.8…6.5 °C», «4…10 °C» або сезон."""
    temps = f"{_num(cond.t_min)}…{_num(cond.t_max)} °C" if cond.t_min is not None else ""
    if cond.days:
        days = ", ".join(f"{d:%d.%m}" for d in cond.days) if len(cond.days) <= 3 else \
            f"{cond.days[0]:%d.%m}–{cond.days[-1]:%d.%m} ({len(cond.days)} дн.)"
        return f"{days}: {temps}" if temps else days
    return temps or cond.label


def _deg(x):
    """Температура для підписів - цілими градусами (на підбір не впливає)."""
    return str(int(round(x)) or 0)


def _days_text(days):
    """«18, 20, 21.11» (один місяць) або «30.11, 01.12»."""
    days = sorted(days)
    if len({(d.year, d.month) for d in days}) == 1:
        return ", ".join(str(d.day) for d in days[:-1]) + (", " if len(days) > 1 else "") + f"{days[-1]:%d.%m}"
    return ", ".join(f"{d:%d.%m}" for d in days)


def _span_text(days):
    """Проміжок дат: «18–22.11» або «30.11–02.12»."""
    days = sorted(days)
    if len(days) == 1:
        return f"{days[0]:%d.%m}"
    if (days[0].year, days[0].month) == (days[-1].year, days[-1].month):
        return f"{days[0].day}–{days[-1]:%d.%m}"
    return f"{days[0]:%d.%m}–{days[-1]:%d.%m}"


def weather_text(conds, ws):
    """Погода комплекту одним рядком: «усі дні (18–22.11) · від 0 до 12 °C», «18, 20.11 · від 2 до 10 °C»,
    «8…14 °C, 14…20 °C» або сезон.
    """
    sel = [conds[w] for w in sorted(set(ws))]
    if not sel:
        return ""
    if any(c.t_min is None for c in sel):
        return ", ".join(c.label for c in sel)
    lo, hi = _deg(min(c.t_min for c in sel)), _deg(max(c.t_max for c in sel))
    every = len(sel) == len(conds)
    if any(c.days for c in sel):
        days = [d for c in sel for d in c.days]
        part = f"усі дні ({_span_text([d for c in conds for d in c.days])})" if every else _days_text(days)
        return f"{part} · від {lo} до {hi} °C"
    if len(sel) <= SUMMARY_MAX_CONDITIONS:
        return ", ".join(f"{_deg(c.t_min)}…{_deg(c.t_max)} °C" for c in sel)
    n = len(sel)
    what = "усі діапазони" if every else f"{n} {plural(n, 'діапазон', 'діапазони', 'діапазонів')} з {len(conds)}"
    return f"{what} · від {lo} до {hi} °C"


def condition_text(cond):
    """Одна погодна умова: «19.11 · від 8 до 12 °C», «8…14 °C» або сезон."""
    if cond.t_min is None:
        return cond.label
    if cond.days:
        return f"{_days_text(cond.days)} · від {_deg(cond.t_min)} до {_deg(cond.t_max)} °C"
    return f"{_deg(cond.t_min)}…{_deg(cond.t_max)} °C"


# ---------------------------------------------------------------------- вхід
def fetch_conditions(data, profile=None):
    """Прогноз на кожен день періоду, згрупований у погодні умови за межами класів температури профілю.

    Межі ті самі, що використовують правила за умовами використання одягу (з персональними погодними
    параметрами). Недоступний чи некоректний прогноз - CapsuleInputError з текстом для користувача.
    """
    from outfits import weather
    from outfits.services.engine import get_rules
    start, count = data["start"], data["days"]
    daily = []
    for index in range(count):
        day = start + timedelta(days=index)
        try:
            value = weather.forecast(data["city_lat"], data["city_lon"], day)
        except weather.WeatherError as exc:
            raise CapsuleInputError(f"Прогноз на {day:%d.%m.%Y} недоступний: {exc} "
                                    "Оберіть температуру вручну або режим за сезоном.") from exc
        if value.t_min is None or value.t_max is None or value.t_min > value.t_max:
            raise CapsuleInputError("Прогноз містить неповні або некоректні температури. "
                                    "Оберіть температуру вручну або режим за сезоном.")
        daily.append((day, value.t_min, value.t_max))
    from outfits.services.weather_settings import rules_for
    cfg = rules_for(profile, get_rules()).cfg       # межі класів профілю (ті самі, що в правилах)
    grouped = forecast_conditions(daily, cfg["class_cuts"], cfg=cfg)
    if not grouped:
        raise CapsuleInputError("Для вибраного періоду немає погодних умов. Спробуйте ручний режим.")
    return grouped


def conditions_from_form(data, profile=None):
    """Погодні умови й пояснення за режимом форми: сезон (без температури), температура вручну або прогноз
    (групи за класами температури й сезоном, requirements.forecast_conditions).
    """
    mode = data["weather_mode"]
    if mode == "season":
        return (season_condition(data["season"]),), SEASON_NOTE
    if mode == "manual":
        conds = tuple(manual_condition(c["t_min"], c["t_max"], data["season"]) for c in data["manual_conditions"])
        return conds, "Температуру задано вручну."
    if mode == "forecast":
        grouped = fetch_conditions(data, profile)
        return tuple(c for c, _ in grouped), (
            f"Погода за прогнозом для «{data.get('city_label') or data.get('city')}» на вибрані дні.")
    raise CapsuleInputError("Невідомий погодний режим.")


def spec_from_form(data, conditions):
    """Постановка алгоритму з даних форми: N, погодні умови, ситуації (occasions_of), особливі події й аксесуари.

    Особливі події додаються лише за увімкненого прапорця; некоректна постановка - ValueError.
    """
    from .engine.universal import Occasion, UniversalSpec
    occasions = tuple(Occasion(e, None, f) for e, f in occasions_of(data))
    dressy = Occasion(data["dressy_event"]) if data.get("dressy") else None
    spec = UniversalSpec(data["outfits"], tuple(conditions), occasions, dressy,
                         data.get("dressy_outfits") or 0 if dressy else 0, tuple(data.get("accessories") or ()))
    spec.validate()
    return spec


def _allowed_ids(profile, excluded_pks):
    """Ідентифікатори речей ядра без вилучених користувачем речей; None - вилучень немає."""
    if not excluded_pks:
        return None
    from outfits.services.items import build_wardrobe
    from wardrobe.digitization import config as digit_config
    excluded = set(excluded_pks)
    wardrobe = build_wardrobe(profile, digit_config.fashionclip_revision())
    return [key for key, item in wardrobe.by_id.items() if item.pk not in excluded]


# ---------------------------------------------------------------------- формування
def form_universal(profile, data, excluded_pks=()):
    """Повертає (UniversalView, чернетка для збереження).

    Час показується повний: прогноз, підготовка задачі (гардероб, правила за умовами використання одягу), підбір
    і побудова сторінки, - а не лише робота алгоритму.
    """
    import time
    from .engine.universal import UniversalProblem, solve_universal
    t0 = time.perf_counter()
    conditions, weather_note = conditions_from_form(data, profile)
    t1 = time.perf_counter()
    try:
        spec = spec_from_form(data, conditions)
    except ValueError as exc:
        raise CapsuleInputError(str(exc)) from exc
    problem = UniversalProblem(profile, spec, candidate_ids=_allowed_ids(profile, excluded_pks))
    t2 = time.perf_counter()
    result = solve_universal(problem, max_items=data.get("max_items"))
    t3 = time.perf_counter()
    view, needs = _build(problem, result, data, weather_note)
    if data.get("weather_mode") == "forecast" and data.get("days") and data["outfits"] > data["days"]:
        view.warnings.append(DAYS_WARNING)
    t4 = time.perf_counter()
    view.timing = {"forecast": round(t1 - t0, 2), "prepare": round(t2 - t1, 2), "engine": round(t3 - t2, 2),
                   "page": round(t4 - t3, 2)}
    view.seconds = round(t4 - t0, 2)
    # Для журналу подій (capsule_run): неокруглена тривалість без прогнозу погоди - підготовка задачі,
    # алгоритм і побудова результату (t1..t4). На формування не впливає.
    view.journal_seconds = t4 - t1
    return view, make_draft(data, view, needs, excluded_pks, result)


def _context_label(problem, k, labels):
    """Підпис пари умов k: «ситуація · погодна умова» (з позначкою особливої події)."""
    need = problem.needs[k]
    dressy = problem.spec.dressy is not None and problem.spec.dressy_outfits and \
        k in {problem.ctx_index[(len(problem.spec.occasions), wi)] for wi in range(len(problem.spec.conditions))}
    name = labels.get(need.event, need.event) + (" (особлива подія)" if dressy else "")
    return f"{name} · {need.condition}"


def _occasion_label(problem, oi, labels):
    """Назва ситуації за її номером у постановці (останній номер - особлива подія)."""
    if oi == len(problem.spec.occasions):
        return labels.get(problem.spec.dressy.event, problem.spec.dressy.event) + " (особлива подія)"
    return labels.get(problem.spec.occasions[oi].event, problem.spec.occasions[oi].event)


def _summary(problem, contexts, labels):
    """Пари умов комплекту чи основи стисло: «Прогулянка – 8…14 °C, 14…20 °C». Якщо погодних умов більше за
    SUMMARY_MAX_CONDITIONS, перелік скорочується до кількості, а подробиці показуються в «Умови докладно».
    """
    where = {k: key for key, k in problem.ctx_index.items()}
    by_occ = {}
    for k in sorted(contexts):
        oi, wi = where[k]
        by_occ.setdefault(oi, []).append(wi)
    conds = problem.spec.conditions
    out = []
    for oi in sorted(by_occ):
        ws = sorted(set(by_occ[oi]))
        if len(ws) <= SUMMARY_MAX_CONDITIONS:
            parts = [short_condition(conds[wi]) for wi in ws]
            text = ("; " if any(":" in p for p in parts) else ", ").join(parts)
        else:
            n = len(ws)
            what = f"{n} {plural(n, 'погодна умова', 'погодні умови', 'погодних умов')}"
            text = f"усі {what}" if n == len(conds) else f"{what} з {len(conds)}"
        out.append(f"{_occasion_label(problem, oi, labels)} – {text}")
    return out


def _kit_lines(problem, contexts, labels):
    """Підписи комплекту: ситуації з однаковою погодою об'єднуються в один рядок."""
    where = {k: key for key, k in problem.ctx_index.items()}
    by_occ = {}
    for k in sorted(contexts):
        oi, wi = where[k]
        by_occ.setdefault(oi, set()).add(wi)
    rows = {}
    for oi in sorted(by_occ):
        rows.setdefault(frozenset(by_occ[oi]), []).append(_occasion_label(problem, oi, labels))
    conds = problem.spec.conditions
    return [{"who": "; ".join(who), "weather": weather_text(conds, ws)} for ws, who in rows.items()]


def _needs_details(problem, contexts):
    """«Умови докладно» показується, лише якщо додає щось до підписів: прогноз (класи погоди й точні
    температури) або скорочений перелік діапазонів.
    """
    where = {k: key for key, k in problem.ctx_index.items()}
    ws = {where[k][1] for k in contexts}
    conds = problem.spec.conditions
    return any(conds[w].days for w in ws) or len(ws) > SUMMARY_MAX_CONDITIONS


def _accessory_names(groups):
    """Назви груп аксесуарів для користувача."""
    return [ACCESSORY_LABELS.get(g, g) for g in groups]


def _build(problem, result, data, weather_note):
    """Подання результату й рядки чернетки (один рядок на кожну пару «комплект × пара умов»)."""
    from outfits.engine import context_rules as cr
    from outfits.engine import outfit_generator as og
    from outfits.services.recommendation import ROLE_LABELS, OutfitItem, event_options, venue_key_of

    labels = {e["code"]: e["label"] for e in event_options()}
    by_id = problem.wardrobe.by_id
    rank, outfits, needs = 0, [], []
    for n, o in enumerate(result.outfits):
        variants = []
        for v in o.variants:
            rank += 1
            pairs = list(v.outfit_roles) + [(a, "accessory") for a in v.accessory_ids]
            cand = og.Candidate("capsule", tuple(problem.items[i] for i, _ in pairs), tuple(r for _, r in pairs))
            # Позначка «знімний шар» - лише якщо серед умов комплекту є «у приміщенні з дорогою»: на прогулянці
            # надворі верхній одяг носять увесь час. Правила допустимості комплектів від позначки не залежать.
            commute = any(venue_key_of(problem.ctx[k][0]) == "indoor_commute" for k in v.contexts)
            _, removable = cr.split_outfit(cand, problem.rules.cfg)       # правило знімних речей (context_rules)
            removable_ids = {i.id for i, _ in removable} if commute else set()
            parts = [OutfitItem(by_id[i], r, ROLE_LABELS.get(r, r), i in removable_ids) for i, r in pairs]
            venue_key = venue_key_of(problem.ctx[v.contexts[0]][0])
            missing = _accessory_names(v.missing_accessories)
            variants.append(VariantView(rank, [_context_label(problem, k, labels) for k in v.contexts],
                                        DayOutfit(rank, parts), SimpleNamespace(venue_key=venue_key),
                                        v.complete, missing, _summary(problem, v.contexts, labels),
                                        _kit_lines(problem, v.contexts, labels), _needs_details(problem, v.contexts)))
            for k in v.contexts:
                need = problem.needs[k]
                needs.append({"day": None, "group": n, "season": need.season or "",
                              "condition": need.condition or "", "event": need.event, "venue": need.venue or "",
                              "venue_key": venue_key_of(problem.ctx[k][0]), "formality": need.formality,
                              "t_min": need.t_min, "t_max": need.t_max, "covered": v.complete,
                              "reason": "" if v.complete else "Бракує аксесуарів: " + ", ".join(missing),
                              "logit": v.logit,
                              "parts": [{"pk": p.item.pk, "role": p.role, "removable": bool(p.removable)}
                                        for p in parts]})
        covered_w = {wi for (oi, wi), k in problem.ctx_index.items() if k in o.covered_contexts}
        missing_conditions = [c.label for wi, c in enumerate(problem.spec.conditions) if wi not in covered_w] \
            if len(problem.spec.conditions) > 1 else []
        first = variants[0].outfit.items if variants else []
        base = [p.item for p in first if p.role in BASE_ROLES] or [by_id[i] for i in o.base]
        outfits.append(OutfitView(n + 1, base, [problem.groups[g].label for g in o.groups], variants,
                                  [condition_text(problem.spec.conditions[wi]) for wi, c in
                                   enumerate(problem.spec.conditions) if c.label in missing_conditions],
                                  _summary(problem, o.covered_contexts, labels)))
    # погодні вимоги - тим самим стислим підписом, що й комплекти; самі вимоги не змінюються
    weather_labels = {g.label: f"{_occasion_label(problem, 0, labels)} · {condition_text(problem.spec.conditions[wi])}"
                      for wi, g in enumerate(problem.groups) if g.kind == "weather"}
    # особливі події - тим самим словом, що й у формі (підпис групи в ядрі не змінюється)
    if problem.spec.dressy is not None:
        dressy_name = labels.get(problem.spec.dressy.event, problem.spec.dressy.event)
        weather_labels.update({g.label: f"Особлива подія: {dressy_name}" for g in problem.groups if g.kind == "dressy"})
    for o in outfits:
        o.groups = [weather_labels.get(g, g) for g in o.groups]
    reqs = []
    for r in result.requirements:
        label = weather_labels.get(r.label, r.label) if r.kind in ("weather", "dressy") else r.label
        if r.kind == "total":
            label = "Різних образів"
        if r.kind == "accessories":
            names = ", ".join(_accessory_names(sorted(set(problem.spec.accessories)))).lower()
            label = f"Аксесуари ({names}) у комплектах"
        reqs.append(RequirementView(label, r.kind, r.required, r.achieved))
    items = shown_participation([by_id[i] for i in result.core_items], outfits)
    view = UniversalView(items, [by_id[i] for i in result.accessory_items], outfits, reqs, result.coverage,
                         result.target, result.fully_covered, result.stats.get("universality", {}),
                         user_notes(result, data), weather_note, result.limit_reached,
                         result.stats.get("seconds", 0.0), kind_label(data))
    view.engine_notes = list(result.notes)
    # знімок у params - потенціал усіх допустимих поєднань (engine participation), не показані числа
    part = result.stats.get("participation", {})
    view.potential_participation = {str(by_id[i].pk): part.get(i, {"bases": 0, "outfits": 0})
                                    for i in result.core_items}
    return view, needs


def user_notes(result, data) -> list:
    """Формування приміток для користувача без технічних деталей алгоритму.
    Технічні примітки зберігаються в params["result"]["engine_notes"]
    та виводяться командою capsule_universal.
    """
    notes = []
    bound = result.stats.get("coverage_bound")
    if bound is not None and bound < result.target:
        notes.append("У гардеробі не вистачає речей, щоб виконати всі вимоги: позначки ✗ показують, чого бракує.")
    if any(o.missing_accessories for o in result.outfits):
        notes.append("Для частини комплектів бракує вибраного аксесуара.")
    if result.limit_reached and not result.fully_covered:
        notes.append("Досягнуто обмеження кількості речей: збільште його або зменште кількість образів."
                     if data.get("max_items") else "Капсула вийшла б завеликою: зменште кількість образів чи умов.")
        notes.append("Якщо встановлено обмеження кількості речей, система насамперед враховує погоду та заплановані "
                     "події. Кількість різних образів залежить від того, скільки речей дозволено використати.")
    return notes


def kind_label(data):
    """Вид і варіант капсули: «Подорож: місто»."""
    kind = KIND_LABELS.get(data.get("kind"), "")
    variant = VARIANT_LABELS.get(data.get("travel_variant") or data.get("character") or "", "")
    return f"{kind}: {variant.lower()}" if kind and variant else kind


# ---------------------------------------------------------------------- збереження
def auto_title(data):
    """Автоматична назва: вид і варіант, далі дати прогнозу або сезон."""
    from .engine.requirements import SEASON_LABELS
    name = kind_label(data)
    if data.get("weather_mode") == "forecast" and data.get("start"):
        end = data["start"].fromordinal(data["start"].toordinal() + data["days"] - 1)
        return f"{name}, {data['start']:%d.%m}–{end:%d.%m.%Y}"
    return f"{name}, {SEASON_LABELS.get(data.get('season'), '')}"


def make_draft(data, view, needs, excluded_pks, result):
    """Чернетка у форматі storage.save_draft: речі, рядки (комплект × пара умов) з фактичним комплектом і знімок
    вимог. Під час збереження нічого не перераховується.
    """
    forecast = data.get("weather_mode") == "forecast"
    params = form_params(data)
    params["excluded"] = ",".join(str(x) for x in excluded_pks)
    if not forecast:
        params["start"] = params["days"] = None
    params["result"] = {
        "requirements": [{"label": r.label, "kind": r.kind, "required": r.required, "achieved": r.achieved}
                         for r in view.requirements],
        "fully_covered": view.fully_covered, "target": view.target,
        "universality": view.universality,
        "participation": getattr(view, "potential_participation", None) or {str(it.pk): p for it, p in view.items},
        "outfits": [{"groups": o.groups, "missing_conditions": o.missing_conditions, "summary": o.summary,
                     "contexts": [v.contexts for v in o.variants],
                     "variant_summaries": [v.summary for v in o.variants],
                     "variant_lines": [v.lines for v in o.variants],
                     "variant_details": [v.details for v in o.variants]} for o in view.outfits],
        "kind_label": view.kind_label, "warnings": list(view.warnings),
        "engine_notes": list(getattr(view, "engine_notes", [])),
    }
    end = None
    if forecast:
        end = data["start"].fromordinal(data["start"].toordinal() + data["days"] - 1)
    return {"title": auto_title(data), "scenario": data.get("travel_variant") or data.get("character") or "",
            "purpose": data["kind"], "season": "" if forecast else data.get("season") or "",
            "date_from": data["start"].isoformat() if forecast else None,
            "date_to": end.isoformat() if end else None,
            "location_name": (data.get("city_label") or data.get("city") or "") if forecast else "",
            "weather_mode": data["weather_mode"], "weather_note": view.weather_note[:300],
            "max_items": data.get("max_items"), "params": params, "coverage": view.coverage,
            "total_needs": view.target, "notes": list(view.notes),
            "items": [{"pk": it.pk, "acc": False} for it, _ in view.items] +
                     [{"pk": it.pk, "acc": True} for it in view.accessories],
            "needs": needs}


def is_v3(capsule):
    """Чи збережено капсулу у форматі параметрів version = 3; капсули старіших форматів показуються окремо."""
    return isinstance(capsule.params, dict) and capsule.params.get("version") == 3


def saved_universal_view(capsule):
    """Подання збереженої капсули без перерахунку: комплекти з рядків CapsuleNeed, вимоги зі знімка."""
    lines = list(capsule.lines.select_related("item__subcategory", "item__color"))
    needs = [(need, list(need.parts.all()))
             for need in capsule.needs.prefetch_related("parts__item__subcategory", "parts__item__color")]
    return universal_view_from(capsule, lines, needs)


def universal_view_from(capsule, lines, needs):
    """Подання капсули з її рядків: lines - CapsuleItem за position, needs - [(CapsuleNeed, [CapsuleOutfitItem])]
    за position.

    Ті самі рядки дає і збережена капсула (з БД), і чернетка конструктора (storage.draft_preview, без запису
    в БД), тож подання - а з ним і запит оцінки ШІ - однакові до й після збереження.
    """
    from outfits.services.recommendation import ROLE_LABELS, OutfitItem

    snap = capsule.params.get("result") or {}
    stored = snap.get("outfits") or []
    by_group, parts_of = {}, {}
    for need, parts in needs:
        by_group.setdefault(need.group, []).append(need)
        parts_of[id(need)] = parts          # за id: рядки чернетки не мають pk і не хешуються
    rank, outfits = 0, []
    for g in sorted(k for k in by_group if k is not None):
        info = stored[g] if g < len(stored) else {}
        labels = iter([label for ctx in info.get("contexts", []) for label in ctx])
        summaries = iter(info.get("variant_summaries", []))
        # у капсулах, збережених у попередньому форматі, немає рядкових підписів: показуються стислі підписи,
        # а «Умови докладно» лишається
        kit_lines = iter(info.get("variant_lines") or [])
        kit_details = iter(info.get("variant_details") or [])
        variants, index = [], {}
        for need in by_group[g]:
            parts = [OutfitItem(p.item, p.role, ROLE_LABELS.get(p.role, p.role), p.removable)
                     for p in parts_of[id(need)]]
            key = (tuple((p.item.pk, p.role) for p in parts), need.covered)
            label = next(labels, need.condition_label)
            if key not in index:
                rank += 1
                missing = need.reason.split(": ", 1)[1].split(", ") if not need.covered and ": " in need.reason else []
                summary = next(summaries, [])
                kit = next(kit_lines, None)
                if kit is None:
                    kit = [{"who": line, "weather": ""} for line in summary]
                index[key] = VariantView(rank, [], DayOutfit(rank, parts), SimpleNamespace(venue_key=need.venue_key),
                                         need.covered, missing, summary, kit, next(kit_details, True))
                variants.append(index[key])
            index[key].contexts.append(label)
        base = []
        if variants:
            base = [p.item for p in variants[0].outfit.items if p.role in BASE_ROLES]
        outfits.append(OutfitView(g + 1, base, info.get("groups", []), variants, info.get("missing_conditions", []),
                                  info.get("summary", [])))
    # Участь рахується з показаних образів і комплектів (а не зі знімка participation - потенціалу всіх допустимих
    # поєднань), тож і капсули, збережені раніше, показуються узгоджено без змін у базі.
    items = shown_participation([l.item for l in lines if not l.is_accessory], outfits)
    reqs = [RequirementView(r["label"], r["kind"], r["required"], r["achieved"]) for r in snap.get("requirements", [])]
    return UniversalView(items, [l.item for l in lines if l.is_accessory], outfits, reqs, capsule.coverage,
                         capsule.total_needs, bool(snap.get("fully_covered")), snap.get("universality") or {},
                         # капсули без engine_notes у знімку мали в notes лише технічні примітки алгоритму:
                         # у базі вони лишаються, а на сторінці не показуються
                         list(capsule.notes) if "engine_notes" in snap else [],
                         capsule.weather_note, kind_label=snap.get("kind_label", ""),
                         warnings=list(snap.get("warnings", [])))
