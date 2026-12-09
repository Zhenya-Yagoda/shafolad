"""Жорсткі правила за умовами використання одягу: сезон, погода, формальність і місце події.

Модуль перевіряє, чи можна вдягти річ у певній ролі та чи підходить образ загалом. Він не залежить від Django,
PyTorch і файлової системи (читання довідників винесено в окремі функції). Результат - параметри для генератора
образів (role_filter, require_slots, candidate_filter) і функції, які пояснюють, чому образ пройшов правила
або чому річ не підходить.

Модель образу. Основний комплект - верх і низ або сукня, взуття, середній шар, сумка, ремінь, прикраси. Знімні
шари для вулиці - верхній одяг, шарф, рукавички, головний убір, окуляри; у приміщенні їх знімають. Знімні шари
не знижують формальність комплекту; верхній одяг може лише підняти її (піджак як верхній шар), але не для події
в приміщенні з дорогою, де його знімають.

Основні принципи:
1. Температура. У вікні використання одягу визначаються T_low (мінімум) і T_high (максимум). T_low задає вимоги
   до тепла: чи потрібен верхній шар, чи не надто легке взуття, чи не надто холодно для речі. T_high перевіряє,
   чи не буде надто тепло в речах, які зняти не можна. Вікно - інтервал події із запасом, а без часу події -
   запасний інтервал 08:00-20:00.
2. Місце. Надворі (outdoor) погодні правила діють на всі речі. У приміщенні з дорогою надворі (indoor + commute)
   вони діють лише на взуття та знімні шари, а основний комплект оцінюється за формальністю. У приміщенні без
   дороги знімні шари не входять до образу. Якщо місце невідоме, погодні правила не застосовуються.
   Формальність перевіряється за будь-якого місця.
3. Невизначеність. Для неоднорідних підкатегорій утеплення задано діапазоном [w_min, w_max]. Річ виключається
   лише тоді, коли вона не підходить за жодного значення з діапазону. Якщо вимога виконується хоча б за одного
   значення, вона вважається можливо виконаною, а образ отримує примітку. Підтверджене користувачем утеплення
   звужує діапазон до одного значення.
4. Сезон. Предмет може мати кілька позначок сезонів. Сезон дати визначається за метеорологічним поділом NOAA,
   у перехідні місяці додається сусідній сезон. Якщо T_low нижча за поріг холоду, речі для осені й зими
   допускаються незалежно від сезону дати.

Пороги правил є інженерними припущеннями системи і задаються конфігурацією context_rules.json.
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable, Sequence

from .outfit_generator import Candidate, Item

# Основні ролі образу (без середнього шару, верхнього одягу й аксесуарів).
MAIN_ROLES = ("top", "bottom", "full_body", "shoes")
# Класи температури від найхолоднішого до найтеплішого; межі класів задано в конфігурації (class_cuts).
CLASS_NAMES = {"F": "мороз", "C": "холодно", "M": "прохолодно", "W": "тепло", "H": "спека"}
# Назви для повідомлень користувачу (як в інтерфейсі гардероба), без числових рівнів.
WARMTH_NAMES = {1: "легкий", 2: "середній", 3: "теплий"}
FORMALITY_NAMES = {1: "повсякденний", 2: "напівформальний", 3: "формальний"}
ACCESSORY_GROUP_NAMES = {"bag": "сумка", "scarf": "шарф", "gloves": "рукавички", "headwear": "головний убір",
                         "eyewear": "окуляри", "belt": "ремінь"}
VENUES = (None, "indoor", "outdoor")                 # None - місце невідоме
SEASONS = ("winter", "spring", "summer", "autumn")
SEASON_NAMES = {"winter": "зима", "spring": "весна", "summer": "літо", "autumn": "осінь"}
FORMALITY_NAMES = {1: "повсякденний", 2: "напівформальний", 3: "формальний"}   # для пояснень
_MONTH_SEASON = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
                 6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}


# ---------------------------------------------------------------- довідники

@dataclass(frozen=True)
class Reference:
    """Типові характеристики підкатегорії з довідника (не поля, які заповнює користувач).

    w_min, w_typ, w_max - найменше, типове й найбільше утеплення (1-3); f_max - найвищий рівень формальності;
    liftable - верх, формальність якого може підняти структурний шар; heterogeneous - підкатегорія, речі якої
    можуть мати різне утеплення.
    """
    code: str
    name: str
    w_min: int
    w_typ: int
    w_max: int
    f_max: int
    liftable: bool
    heterogeneous: bool
    seasons: frozenset = frozenset()
    cold_limit: float | None = None        # предмет допустимий, якщо T_low >= cold_limit
    hot_limit: float | None = None         # предмет допустимий, якщо температура відліку <= hot_limit
    hot_ref: str = "high"                  # "low" для знімних речей (T_low), "high" для речей, які зняти не можна (T_high)


def _number(text: str | None) -> float | None:
    """Число з комірки CSV або None для порожньої комірки."""
    text = (text or "").strip()
    return float(text) if text else None


def load_reference(path: Path) -> dict[str, Reference]:
    """Довідник підкатегорій із CSV-файлу (роздільник «;»), ключ - код підкатегорії."""
    table: dict[str, Reference] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            seasons = frozenset(s for s in (row.get("seasons") or "").split("|") if s)
            table[row["code"]] = Reference(
                row["code"], row["name"], int(row["warmth_min"]), int(row["warmth_typ"]), int(row["warmth_max"]),
                int(row["f_max"]), row["liftable"] == "1", row["heterogeneous"] == "1", seasons,
                _number(row.get("cold_limit")), _number(row.get("hot_limit")), (row.get("hot_ref") or "high").strip() or "high")
    return table


def load_config(path: Path) -> dict:
    """Конфігурація правил; каталог подій (event_catalog.json поруч із файлом) додається й перевіряється.

    cfg["rule_profiles"] містить профілі правил, cfg["event_catalog"] містить типи подій, у яких параметри профілю вже підставлено
    (formality, formality_options, default_venue, default_commute) разом із кодом профілю "profile".
    """
    path = Path(path)
    cfg = json.loads(path.read_text(encoding="utf-8"))
    catalog_path = path.with_name("event_catalog.json")
    if catalog_path.exists():
        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        errors = validate_catalog(raw)
        if errors:
            raise ValueError("Каталог подій недійсний: " + "; ".join(errors))
        cfg["rule_profiles"] = raw["profiles"]
        cfg["event_catalog"] = {
            code: {**{k: raw["profiles"][e["profile"]][k] for k in ("formality", "formality_options", "default_venue", "default_commute")},
                   "profile": e["profile"], "label": e["label"], "examples": e["examples"], "rationale": e["rationale"]}
            for code, e in raw["events"].items()}
    return cfg


# ---------------------------------------------------------------- каталог подій: три шари

@dataclass(frozen=True)
class RuleProfile:
    """Профіль правил: типові формальність, місце й дорога. Кілька типів подій можуть мати один профіль."""
    code: str
    label: str
    formality: int
    formality_options: tuple[int, ...]
    default_venue: str | None               # "indoor", "outdoor" або None (невідомо)
    default_commute: bool
    description: str


@dataclass(frozen=True)
class EventType:
    """Тип події, який вибирає користувач. Правила визначає профіль."""
    code: str
    label: str
    profile: str
    formality: int
    formality_options: tuple[int, ...]
    default_venue: str | None
    default_commute: bool
    examples: tuple[str, ...]
    rationale: str


def _valid_code(code: str) -> bool:
    """Чи є код коректним: латинські малі літери, цифри й підкреслення."""
    return code.isascii() and code.replace("_", "").isalnum() and code.islower()


def validate_catalog(raw: dict) -> list[str]:
    """Перелік помилок каталогу (порожній, якщо каталог коректний).

    Кілька типів подій МОЖУТЬ використовувати один профіль правил (це не помилка). Помилкою є два профілі з однаковими
    параметрами, профіль без жодної події, подія з невідомим профілем, параметри правил у самій події та час у каталозі.
    """
    errors: list[str] = []
    profiles, events = raw.get("profiles"), raw.get("events")
    if not isinstance(profiles, dict) or not profiles:
        errors.append("немає розділу profiles")
    if not isinstance(events, dict) or not events:
        errors.append("немає розділу events")
    if errors:
        return errors
    seen: dict[tuple, str] = {}
    for code, p in profiles.items():
        if not _valid_code(code):
            errors.append(f"профіль {code}: код має бути латиницею малими літерами")
        if not str(p.get("label", "")).strip():
            errors.append(f"профіль {code}: немає назви")
        if not str(p.get("description", "")).strip():
            errors.append(f"профіль {code}: немає опису")
        options = p.get("formality_options")
        if not options or not set(options) <= {1, 2, 3}:
            errors.append(f"профіль {code}: formality_options має бути підмножиною {{1, 2, 3}}")
        elif p.get("formality") not in options:
            errors.append(f"профіль {code}: formality поза formality_options")
        venue, commute = p.get("default_venue"), p.get("default_commute")
        if venue not in (None, "indoor", "outdoor"):
            errors.append(f"профіль {code}: default_venue має бути null, indoor або outdoor")
        if not isinstance(commute, bool) or (commute and venue != "indoor"):
            errors.append(f"профіль {code}: default_commute має бути true лише для indoor")
        if "default_time" in p:
            errors.append(f"профіль {code}: час не задається каталогом (час дає користувач або календар)")
        key = (p.get("formality"), tuple(options or ()), venue, commute)
        if key in seen:
            errors.append(f"профілі {code} і {seen[key]} мають однакові параметри: об'єднайте їх в один профіль")
        seen[key] = code
    used: set[str] = set()
    labels: dict[str, str] = {}
    for code, e in events.items():
        if not _valid_code(code):
            errors.append(f"подія {code}: код має бути латиницею малими літерами")
        label = str(e.get("label", "")).strip()
        if not label:
            errors.append(f"подія {code}: немає назви")
        elif label in labels:
            errors.append(f"події {code} і {labels[label]} мають однакову назву")
        labels[label] = code
        if not e.get("examples"):
            errors.append(f"подія {code}: немає прикладів")
        if not str(e.get("rationale", "")).strip():
            errors.append(f"подія {code}: немає обґрунтування")
        if e.get("profile") not in profiles:
            errors.append(f"подія {code}: невідомий профіль «{e.get('profile')}»")
        else:
            used.add(e["profile"])
        for forbidden in ("formality", "formality_options", "default_venue", "default_commute", "default_time"):
            if forbidden in e:
                errors.append(f"подія {code}: параметр {forbidden} задається профілем, а не подією")
    for code in profiles:
        if code not in used:
            errors.append(f"профіль {code} не використовується жодною подією")
    return errors


def load_rule_profiles(cfg: dict) -> dict[str, RuleProfile]:
    """Профілі правил із конфігурації (cfg["rule_profiles"], додається load_config)."""
    raw = cfg.get("rule_profiles")
    if not raw:
        raise ValueError("Каталог подій не завантажено: використовуйте load_config або додайте event_catalog.json")
    return {code: RuleProfile(code, p["label"], int(p["formality"]), tuple(p["formality_options"]), p.get("default_venue"),
                              bool(p.get("default_commute", False)), p.get("description", "")) for code, p in raw.items()}


def load_event_catalog(cfg: dict) -> dict[str, EventType]:
    """Типи подій із конфігурації (cfg["event_catalog"], додається load_config)."""
    raw = cfg.get("event_catalog")
    if not raw:
        raise ValueError("Каталог подій не завантажено: використовуйте load_config або додайте event_catalog.json")
    return {code: EventType(code, e["label"], e["profile"], int(e["formality"]), tuple(e["formality_options"]), e.get("default_venue"),
                            bool(e.get("default_commute", False)), tuple(e.get("examples", ())), e.get("rationale", ""))
            for code, e in raw.items()}


def event_type(cfg: dict, code: str) -> EventType:
    """Тип події за кодом; для невідомого коду - ValueError із переліком допустимих кодів."""
    catalog = load_event_catalog(cfg)
    if code not in catalog:
        raise ValueError(f"Невідомий тип події «{code}». Допустимі: {', '.join(catalog)}")
    return catalog[code]


def events_by_profile(cfg: dict) -> dict[str, list[str]]:
    """Коди подій, згруповані за профілем правил (події з одним профілем дають однакові правила)."""
    groups: dict[str, list[str]] = {}
    for code, e in load_event_catalog(cfg).items():
        groups.setdefault(e.profile, []).append(code)
    return groups


@dataclass(frozen=True)
class Attrs:
    """Характеристики конкретного предмета, які використовують правила.

    Утеплення задано діапазоном [w_min, w_max]; для підтвердженого користувачем значення межі збігаються.
    """
    name: str
    w_min: int
    w_max: int
    w_typ: int
    f_max: int
    liftable: bool
    heterogeneous: bool
    confirmed: bool
    seasons: frozenset = frozenset()
    cold_limit: float | None = None
    hot_limit: float | None = None
    hot_ref: str = "high"

    def uncertain(self) -> bool:
        """Чи утеплення предмета невизначене (діапазон містить кілька значень)."""
        return self.w_min != self.w_max


def build_attrs(items: Sequence[Item], reference: dict[str, Reference], cfg: dict,
                confirmed_warmth: dict[str, int] | None = None,
                item_overrides: dict[str, dict] | None = None) -> dict[str, Attrs]:
    """Характеристики предметів. Підтверджене користувачем утеплення звужує діапазон до одного значення.

    Політика uncertainty = «typical» також звужує діапазон до типового значення; за замовчуванням діє діапазон.
    Предмети, яких немає в довіднику (аксесуари), не мають характеристик; їхні вікна задано групами аксесуарів у конфігурації.
    """
    confirmed_warmth = confirmed_warmth or {}
    typical_only = cfg.get("uncertainty", "benefit_of_doubt") == "typical"
    result: dict[str, Attrs] = {}
    for item in items:
        ref = reference.get(item.code)
        if ref is None:
            continue
        extra = (ref.seasons, ref.cold_limit, ref.hot_limit, ref.hot_ref)
        if item.id in confirmed_warmth:
            w = int(confirmed_warmth[item.id])
            result[item.id] = Attrs(ref.name, w, w, w, ref.f_max, ref.liftable, ref.heterogeneous, True, *extra)
        elif typical_only:
            result[item.id] = Attrs(ref.name, ref.w_typ, ref.w_typ, ref.w_typ, ref.f_max, ref.liftable, ref.heterogeneous, False, *extra)
        else:
            result[item.id] = Attrs(ref.name, ref.w_min, ref.w_max, ref.w_typ, ref.f_max, ref.liftable, ref.heterogeneous, False, *extra)
    # Підтверджені характеристики конкретного предмета мають пріоритет над типовими значеннями
    # підкатегорії: сезони (seasons) і верхня межа формальності (f_max). Без item_overrides поведінка не змінюється.
    for item_id, override in (item_overrides or {}).items():
        if item_id not in result:
            continue
        changes = {}
        if override.get("seasons"):
            changes["seasons"] = frozenset(override["seasons"])
        if override.get("f_max") is not None:
            changes["f_max"] = int(override["f_max"])
        if changes:
            result[item_id] = replace(result[item_id], **changes)
    return result


# ---------------------------------------------------------------- сезон

def seasons_of(day: date, cfg: dict) -> frozenset[str]:
    """Сезон дати (метеорологічний поділ NOAA) і, у перехідні місяці, сусідній сезон (власне правило з конфігурації)."""
    result = {_MONTH_SEASON[day.month]}
    extra = cfg.get("season", {}).get("transition_months", {}).get(str(day.month))
    if extra:
        result.add(extra)
    return frozenset(result)


# ---------------------------------------------------------------- погода: клас і вікно

def deg(value) -> str:
    """Температура в поясненнях для користувача: до 0,1 °C, без зайвого нуля, з десятковою комою (14,5; 10; -2,5).

    Функція лише форматує текст: обчислення використовують значення без змін.
    """
    text = f"{float(value):.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    if text == "-0":
        text = "0"
    return text.replace(".", ",")


def weather_class(temperature: float, cuts: dict[str, float]) -> str:
    """Клас температури: H (спека), W (тепло), M (прохолодно), C (холодно), F (мороз).

    Межі класів задано в конфігурації (class_cuts). Температура належить до найтеплішого класу, нижньої межі
    якого вона досягає; нижче межі класу C - мороз.
    """
    if temperature >= cuts["H"]:
        return "H"
    if temperature >= cuts["W"]:
        return "W"
    if temperature >= cuts["M"]:
        return "M"
    if temperature >= cuts["C"]:
        return "C"
    return "F"


@dataclass(frozen=True)
class Window:
    """Температурне вікно: T_low, T_high, межі інтервалу, джерело інтервалу й кількість погодинних точок."""
    t_low: float | None
    t_high: float | None
    start: datetime | None
    end: datetime | None
    source: str            # "event", "default" або "unavailable"
    n_points: int


def _hhmm(text: str) -> time:
    """Час із рядка «ГГ:ХХ»."""
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def diurnal_curve(day: date, tmin: float, tmax: float, days: int = 2) -> list[tuple[datetime, float]]:
    """МОДЕЛЬНА добова крива (мінімум о 05:00, максимум о 15:00) для тестів і сценаріїв. Це не дані прогнозу."""
    def value(h: float) -> float:
        h = h % 24
        if 5 <= h <= 15:
            return tmin + (tmax - tmin) * (1 - math.cos(math.pi * (h - 5) / 10)) / 2
        hh = h if h >= 15 else h + 24
        return tmin + (tmax - tmin) * (1 + math.cos(math.pi * (hh - 15) / 14)) / 2
    base = datetime.combine(day, time(0, 0))
    return [(base + timedelta(hours=h), value(h)) for h in range(24 * days)]


def temperature_window(hourly: Sequence[tuple[datetime, float]], day: date, cfg: dict,
                       start: datetime | None = None, end: datetime | None = None) -> Window:
    """T_low і T_high за вікном використання одягу.

    Якщо час події відомий, береться інтервал події з запасом (event_margin_hours) з обох боків; якщо відомий лише початок,
    тривалість береться з event_default_duration_hours. Без часу події діє запасний інтервал default_window дати.
    Якщо в інтервалі немає жодної погодинної точки (дуже коротка подія), беруться найближчі точки до і після інтервалу.
    """
    if not hourly:
        return Window(None, None, None, None, "unavailable", 0)
    margin = timedelta(hours=cfg.get("event_margin_hours", 1))
    if start is not None:
        if end is None:
            end = start + timedelta(hours=cfg.get("event_default_duration_hours", 2))
        if end <= start:
            end = end + timedelta(days=1)
        lo, hi, source = start - margin, end + margin, "event"
    else:
        window = cfg.get("default_window", {"start": "08:00", "end": "20:00"})
        lo = datetime.combine(day, _hhmm(window["start"]))
        hi = datetime.combine(day, _hhmm(window["end"]))
        source = "default"
    points = [(t, v) for t, v in hourly if lo <= t <= hi]
    if not points:
        before = [(t, v) for t, v in hourly if t < lo]
        after = [(t, v) for t, v in hourly if t > hi]
        points = ([before[-1]] if before else []) + ([after[0]] if after else [])
    if not points:
        return Window(None, None, lo, hi, "unavailable", 0)
    values = [v for _, v in points]
    return Window(min(values), max(values), lo, hi, source, len(points))


# ---------------------------------------------------------------- умови використання одягу

@dataclass(frozen=True)
class ContextInput:
    """Умови використання одягу: формальність, місце, температури вікна, дата та супровідні примітки."""
    formality: int | None = None
    venue: str | None = None                 # "indoor", "outdoor" або None (невідомо)
    t_low: float | None = None
    t_high: float | None = None
    rain: bool = False                       # очікується дощ (лише м'який пріоритет ранжування, не фільтр)
    notes: tuple[str, ...] = ()
    day: date | None = None                  # дата: потрібна для сезонного фільтра
    commute: bool = False                    # чи є дорога надворі до приміщення
    event: str | None = None                 # код типу події з каталогу
    defaults_used: tuple[str, ...] = ()      # що взято зі значень за замовчуванням профілю: "venue", "commute", "formality"
    profile: str | None = None               # код профілю правил події
    snow: bool = False                       # очікується сніг (лише м'який пріоритет ранжування, не фільтр)

    @property
    def weather_active(self) -> bool:
        """Погодні жорсткі правила на всі речі діють лише надворі й за відомих температур."""
        return self.venue == "outdoor" and self.t_low is not None and self.t_high is not None

    @property
    def travel_active(self) -> bool:
        """Подія в приміщенні з дорогою надворі: погода діє на взуття й знімні шари."""
        return self.venue == "indoor" and self.commute and self.t_low is not None and self.t_high is not None


def formality_of_event(event: str, cfg: dict) -> int:
    """Типовий рівень формальності події за каталогом."""
    return event_type(cfg, event).formality


def resolve_context(cfg: dict, day: date, *, hourly: Sequence[tuple[datetime, float]] | None = None,
                    t_low: float | None = None, t_high: float | None = None, event: str | None = None,
                    formality: int | None = None, venue: str | None = None, start: datetime | None = None,
                    end: datetime | None = None, max_precipitation_mm: float | None = None,
                    commute: bool = False) -> ContextInput:
    """Визначає умови використання одягу з події, місця й погоди та формує супровідні примітки.

    Якщо T_low і T_high не задано, вони обчислюються за погодинним прогнозом (hourly) у вікні події. Примітки
    інформують користувача й дають поради (великий перепад температур, опади), але не фільтрують образи.
    """
    if venue not in VENUES:
        raise ValueError("venue має бути None, 'indoor' або 'outdoor'")
    if formality is None and event is not None:
        formality = formality_of_event(event, cfg)
    if formality is not None and formality not in (1, 2, 3):
        raise ValueError("Рівень формальності має бути 1, 2 або 3")
    notes: list[str] = []
    window: Window | None = None
    if t_low is None or t_high is None:
        if hourly:
            window = temperature_window(hourly, day, cfg, start, end)
            t_low, t_high = window.t_low, window.t_high
        else:
            t_low = t_high = None
    if t_low is not None and t_high is not None:
        if window is not None:
            kind = "інтервал події з запасом" if window.source == "event" else "запасний інтервал 08:00-20:00"
            notes.append(f"Температурне вікно: {kind} ({window.start:%H:%M}-{window.end:%H:%M}), "
                         f"мінімальна температура {deg(t_low)} °C, максимальна {deg(t_high)} °C.")
        else:
            notes.append(f"Температури задано: мінімальна {deg(t_low)} °C, максимальна {deg(t_high)} °C.")
        if t_high - t_low >= cfg.get("swing_advisory_c", 15):
            notes.append("Великий добовий перепад: візьміть шар, який можна зняти.")
    notes.append("Сезон дати: " + ", ".join(SEASON_NAMES[s] for s in SEASONS if s in seasons_of(day, cfg)) + ".")
    if venue == "indoor" and not commute:
        notes.append("Подія в приміщенні: погодні обмеження не застосовано, знімні шари (верхній одяг, шарф, рукавички, шапка, окуляри) "
                     "не входять до образу.")
    elif venue == "indoor":
        notes.append("Подія в приміщенні з дорогою надворі: погодні правила застосовано до взуття та знімних шарів, "
                     "основний комплект оцінюється за формальністю.")
    elif venue is None:
        notes.append("Місце не вказано: погодні обмеження не застосовано (надворі чи в приміщенні, невідомо).")
    if t_low is None and (venue == "outdoor" or commute):
        notes.append("Немає даних про температуру: погодні обмеження не застосовано.")
    rain = bool(max_precipitation_mm is not None and max_precipitation_mm >= cfg.get("rain_advisory_mm", 0.5))
    if rain:
        notes.append("Очікуються опади: візьміть парасолю (порада, не фільтр).")
    return ContextInput(formality=formality, venue=venue, t_low=t_low, t_high=t_high, rain=rain, notes=tuple(notes), day=day,
                        commute=commute, event=event)


class _Default:
    """Позначка «параметр не задано користувачем: взяти значення за замовчуванням події»."""
    def __repr__(self) -> str:
        return "DEFAULT"


DEFAULT = _Default()
VENUE_TEXT = {"indoor": "у приміщенні", "outdoor": "надворі", None: "не припускається"}


def resolve_event_context(cfg: dict, day: date, event: str, *, formality: int | None = None, venue=DEFAULT,
                          commute: bool | None = None, start: datetime | None = None, end: datetime | None = None,
                          hourly: Sequence[tuple[datetime, float]] | None = None, t_low: float | None = None,
                          t_high: float | None = None, max_precipitation_mm: float | None = None) -> ContextInput:
    """Фактичні умови використання одягу за типом події.

    Три шари: тип події (вибір користувача), профіль правил (типові формальність, місце й дорога) і фактичні
    значення користувача або календаря, які мають пріоритет. Параметри, яких користувач не задав, беруться
    з профілю й позначаються в примітці. Час не має типового значення: без start і end діє запасний інтервал
    08:00-20:00. Невідоме місце (null у профілі) не вважається «надворі»: погодні правила діють лише після
    вибору місця.
    """
    et = event_type(cfg, event)
    profile_label = load_rule_profiles(cfg)[et.profile].label
    defaults: list[str] = []
    if formality is None:
        formality_value = et.formality
        if len(et.formality_options) > 1:
            defaults.append("formality")
    else:
        if formality not in et.formality_options:
            raise ValueError(f"Для події «{et.label}» допустимі рівні формальності {list(et.formality_options)}")
        formality_value = formality
    if venue is DEFAULT:
        venue_value = et.default_venue
        if venue_value is not None:
            defaults.append("venue")
    else:
        if venue not in VENUES:
            raise ValueError("venue має бути None, 'indoor' або 'outdoor'")
        venue_value = venue
    if venue_value == "indoor":
        if commute is None:
            commute_value = et.default_commute
            defaults.append("commute")
        else:
            commute_value = commute
    else:
        commute_value = False
    ctx = resolve_context(cfg, day, hourly=hourly, t_low=t_low, t_high=t_high, formality=formality_value, venue=venue_value,
                          start=start, end=end, max_precipitation_mm=max_precipitation_mm, commute=commute_value)
    notes = list(ctx.notes)
    if defaults:
        parts = []
        if "venue" in defaults:
            parts.append("місце: " + VENUE_TEXT[venue_value] + (" з дорогою надворі" if commute_value and venue_value == "indoor" else ""))
        elif "commute" in defaults:
            parts.append("дорога надворі: " + ("є" if commute_value else "немає"))
        if "formality" in defaults:
            parts.append(f"формальність {formality_value}")
        notes.append(f"Для події «{et.label}» (профіль «{profile_label}») взято значення за замовчуванням ({'; '.join(parts)}). "
                     f"Змініть, якщо інакше.")
    if venue_value is None and venue is DEFAULT:
        notes.append(f"Для події «{et.label}» місце наперед невідоме і не припускається: вкажіть його для застосування погодних правил.")
    return replace(ctx, event=event, defaults_used=tuple(defaults), notes=tuple(notes), profile=et.profile)


# ---------------------------------------------------------------- склад образу

def _by_role(candidate: Candidate) -> dict[str, Item]:
    """Предмети образу за ролями, крім аксесуарів (їх в образі може бути кілька)."""
    return {role: item for item, role in zip(candidate.items, candidate.roles) if role != "accessory"}


def is_removable(item: Item, role: str, cfg: dict) -> bool:
    """Знімна річ для вулиці: верхній шар або аксесуар зі списку removable_accessory_groups."""
    return role == "outer" or (role == "accessory" and item.accessory_group in set(cfg.get("removable_accessory_groups", [])))


def event_excluded_groups(ctx: "ContextInput", cfg: dict) -> frozenset:
    """Групи аксесуарів, яких не носять на ситуації ctx.event (незалежно від місця)."""
    groups = {k: v for k, v in cfg.get("event_excluded_accessory_groups", {}).items() if not k.startswith("_")}
    return frozenset(groups.get(ctx.event or "", []))


def event_excluded(item: Item, role: str, ctx: "ContextInput", cfg: dict) -> bool:
    """Аксесуар, якого не носять на цій ситуації (наприклад, сумка вдома)."""
    return role == "accessory" and item.accessory_group in event_excluded_groups(ctx, cfg)


def split_outfit(candidate: Candidate, cfg: dict) -> tuple[list[tuple[Item, str]], list[tuple[Item, str]]]:
    """Основний комплект і знімні шари для вулиці (предмет, роль)."""
    main, removable = [], []
    for item, role in zip(candidate.items, candidate.roles):
        (removable if is_removable(item, role, cfg) else main).append((item, role))
    return main, removable


def formality_capacity(candidate: Candidate, attrs: dict[str, Attrs], cfg: dict,
                       lift_roles: tuple[str, ...] = ("mid", "outer")) -> tuple[int, dict]:
    """Межа формальності комплекту f* і відомості про те, який шар її підняв або знизив.

    Правила застосовуються в такому порядку:
    1. c = f_max верху або сукні.
    2. Підйом. Якщо верх придатний до підйому (футболка, топ, лонгслів), c < 2 і в одній із ролей lift_roles є
       структурний шар (піджак, жилет) з f_max >= 2, то c = 2. Вище рівня 2 структурний шар верх не піднімає.
    3. Зниження. Середній шар знижує межу: c = min(c, f_max середнього шару). Верхній одяг межу не знижує.
    4. f* = min(c, f_max низу, f_max взуття).
    Рівень підйому (2) задано в конфігурації (formality_lift). Предмети без характеристик у довіднику межу
    не обмежують; без верху чи сукні з характеристиками початкове c = 3.
    """
    by = _by_role(candidate)
    top = by.get("top") or by.get("full_body")
    info: dict = {"lifted_by": None, "lowered_by": None}
    cap = attrs[top.id].f_max if top is not None and top.id in attrs else 3
    lift = cfg.get("formality_lift", {"enabled": True, "max_level": 2})
    if lift.get("enabled", True) and top is not None and top.id in attrs and attrs[top.id].liftable and cap < lift["max_level"]:
        # lift_roles: у приміщенні з дорогою знімний outer формальність не підвищує.
        for role in lift_roles:
            layer = by.get(role)
            if layer is not None and layer.layer_group == "structured" and layer.id in attrs \
                    and attrs[layer.id].f_max >= lift["max_level"]:
                cap = lift["max_level"]
                info["lifted_by"] = layer
                break
    mid = by.get("mid")
    if mid is not None and mid.id in attrs and attrs[mid.id].f_max < cap:
        cap = attrs[mid.id].f_max
        info["lowered_by"] = mid
    for role in ("bottom", "shoes"):
        item = by.get(role)
        if item is not None and item.id in attrs:
            cap = min(cap, attrs[item.id].f_max)
    return cap, info


# ---------------------------------------------------------------- побудова обмежень для генератора

@dataclass
class Constraints:
    """Параметри генератора, побудовані з умов використання одягу, і функції для перевірки та пояснення образів."""
    context: ContextInput
    role_filter: Callable[[Item, str], bool] | None
    require_slots: frozenset[str]
    candidate_filter: Callable[[Candidate], bool] | None
    explain: Callable[[Candidate], list[str]]
    violations: Callable[[Candidate], list[str]]
    active: list[str] = field(default_factory=list)
    classes: tuple[str, str] | None = None   # класи T_low і T_high, якщо діють погодні правила
    weather_mode: str | None = None          # "outdoor", "travel" або None
    passed: Callable[[Candidate], list[str]] | None = None     # перелік контекстних правил, які образ пройшов
    explain_user: Callable[[Candidate], list[str]] | None = None  # примітки для користувача
    role_reasons: Callable[[Item, str], list[str]] | None = None  # причини відмови ролі речі

    def user_notes(self, c: Candidate) -> list[str]:
        """«Чому цей образ?»: користувацьке подання приміток (або технічне, якщо його немає)."""
        return (self.explain_user or self.explain)(c)

    def generator_kwargs(self) -> dict:
        """Аргументи обмежень для генератора образів."""
        return {"role_filter": self.role_filter, "require_slots": self.require_slots,
                "candidate_filter": self.candidate_filter}

    def accepts(self, candidate: Candidate) -> bool:
        """Чи проходить образ усі контекстні обмеження (ролі предметів, обов'язкові шари, фільтр образу)."""
        if self.role_filter is not None and any(not self.role_filter(i, r) for i, r in zip(candidate.items, candidate.roles)):
            return False
        if not set(self.require_slots) <= set(candidate.roles):
            return False
        return self.candidate_filter is None or self.candidate_filter(candidate)


def build_constraints(items: Sequence[Item], ctx: ContextInput, reference: dict[str, Reference], cfg: dict,
                      confirmed_warmth: dict[str, int] | None = None,
                      item_overrides: dict[str, dict] | None = None) -> Constraints:
    """Будує обмеження генератора (role_filter, require_slots, candidate_filter) для заданих умов використання.

    Перевірки мають два рівні. role_filter відкидає річ у певній ролі ще до складання образу (місце й тип події,
    ролі жилета, формальність, сезон, температурні межі речі). candidate_filter перевіряє поєднання речей
    у готовому образі (межа формальності f*, мороз, піджак і жилет над теплими шарами, відкрите взуття
    з верхнім одягом, аксесуари, яким потрібен верхній шар). violations() перевіряє ті самі правила окремою
    реалізацією; її використовують для повторної перевірки образів і в тестах для контролю узгодженості.

    item_overrides: {id предмета: {"seasons": [...], "f_max": n}} - підтверджені характеристики
    конкретного предмета. Для аксесуарів (їх немає в довіднику) з цих полів використовуються лише сезони.
    """
    item_overrides = item_overrides or {}
    attrs = build_attrs(items, reference, cfg, confirmed_warmth, item_overrides)
    feat = {k: bool(v) for k, v in cfg.get("features", {}).items()}
    f = ctx.formality
    # Область дії погодних правил: outdoor_active - надворі (усі речі), travel - у приміщенні з дорогою
    # (лише взуття й знімні шари), weather - хоча б один із цих випадків.
    outdoor_active = ctx.weather_active
    venue_rules = bool(feat.get("removable_by_venue"))
    travel = venue_rules and ctx.travel_active
    weather = outdoor_active or travel
    indoor_no_commute = venue_rules and ctx.venue == "indoor" and not ctx.commute
    # Клас за T_low (cl) задає вимоги до тепла, клас за T_high (ch) - правило спеки.
    cuts = cfg["class_cuts"]
    cl = weather_class(ctx.t_low, cuts) if weather else None
    ch = weather_class(ctx.t_high, cuts) if weather else None
    type_bans = set(cfg.get("type_bans_when_warm", []))
    removable_groups = set(cfg.get("removable_accessory_groups", [])) if venue_rules else set()
    event_groups = event_excluded_groups(ctx, cfg)       # аксесуари, яких не носять на ситуації
    group_cfg = cfg.get("accessory_groups", {})
    use_windows = bool(feat.get("temperature_windows"))
    use_seasons = bool(feat.get("seasons")) and ctx.day is not None
    allowed_seasons = seasons_of(ctx.day, cfg) if use_seasons else frozenset()
    # У холодний день (T_low нижча за поріг) речі для осені й зими допускаються поза сезоном дати.
    override_below = cfg.get("season", {}).get("cold_override_t_low", 6)
    cold_override = use_seasons and weather and ctx.t_low < override_below
    name = lambda item: attrs[item.id].name if item.id in attrs else item.code

    def removable(item: Item, role: str) -> bool:
        """Чи є річ знімною; без правил знімних шарів (removable_by_venue) знімним є лише верхній одяг."""
        return role == "outer" or (role == "accessory" and item.accessory_group in removable_groups)

    def in_scope(item: Item, role: str) -> bool:
        """Чи діють на цю річ погодні правила: надворі на всі, у дорозі лише на взуття й знімні шари."""
        if outdoor_active:
            return True
        return travel and (role == "shoes" or removable(item, role))

    def seasons_of_item(item: Item) -> frozenset:
        """Сезони речі: підтверджені користувачем, інакше з довідника, для аксесуарів - з групи в конфігурації."""
        confirmed_seasons = item_overrides.get(item.id, {}).get("seasons")
        if confirmed_seasons:
            return frozenset(confirmed_seasons)
        a = attrs.get(item.id)
        if a is not None and a.seasons:
            return a.seasons
        group = group_cfg.get(item.accessory_group or "", {})
        return frozenset(group.get("seasons", []))

    def window_of(item: Item) -> tuple[float | None, float | None, str]:
        """Температурні межі речі (cold_limit, hot_limit, hot_ref): з довідника, для аксесуарів - з групи."""
        a = attrs.get(item.id)
        if a is not None:
            return a.cold_limit, a.hot_limit, a.hot_ref
        group = group_cfg.get(item.accessory_group or "", {})
        return None, group.get("hot_limit"), group.get("hot_ref", "low")

    # Правила за підтвердженим утепленням аксесуарів і взуття та правило піджака над теплим шаром.
    acc_rules = cfg.get("accessory_warmth_rules", {})
    shoe_rules = {k: v for k, v in cfg.get("shoes_warmth_rules", {}).items() if not k.startswith("_")}
    blazer_cfg = cfg.get("blazer_inner_warmth_max", {})
    # Знімний зовнішній шар у приміщенні з дорогою формальність не підвищує. Ознака залежить лише від місця
    # перебування й дороги, а не від наявності температур (погодні правила дороги - окремо, через travel).
    indoor_commute = venue_rules and ctx.venue == "indoor" and ctx.commute
    lift_roles = ("mid",) if indoor_commute else ("mid", "outer")

    def acc_rule(item: Item, role: str):
        """Правило за підтвердженим утепленням аксесуара або None (тоді діють групові правила).

        Правило може задавати найвищу допустиму T_low (t_low_max) і вимогу верхнього шару (requires_outer).
        """
        if role != "accessory" or item.accessory_group not in acc_rules:
            return None
        w = (confirmed_warmth or {}).get(item.id)
        if w is None:
            return None
        return acc_rules[item.accessory_group].get(str(int(w)), {})

    def shoe_rule(item: Item, role: str):
        """Правило за підтвердженим утепленням взуття або None (тоді діють лише межі підкатегорії)."""
        if role != "shoes" or not shoe_rules:
            return None
        w = (confirmed_warmth or {}).get(item.id)
        return None if w is None else shoe_rules.get(str(int(w)))

    def blazer_conflict(c: Candidate):
        """Назва внутрішнього шару з утепленням напевно 3 під піджаком або None.

        Перевіряється піджак як середній шар (над верхом чи сукнею) і як верхній одяг (над середнім шаром, верхом
        чи сукнею). Для діапазону утеплення діє перевага сумніву: конфлікт є лише тоді, коли w_min досягає межі.
        """
        codes = set(blazer_cfg.get("codes", []))
        limit = blazer_cfg.get("inner_w_min_forbidden")
        if not codes or limit is None:
            return None
        by = _by_role(c)
        for layer_role, inner_roles in (("mid", ("top", "full_body")), ("outer", ("mid", "top", "full_body"))):
            layer = by.get(layer_role)
            if layer is None or layer.code not in codes:
                continue
            for r in inner_roles:
                inner = by.get(r)
                if inner is not None and inner.id in attrs and attrs[inner.id].w_min >= limit:
                    return name(inner)
        return None

    vest_cfg = cfg.get("vest_mid_warmth_rule", {})

    def vest_conflict(c: Candidate):
        """Назва теплого жилета в ролі середнього шару під верхнім одягом групи heavy або None.

        Жилет вважається теплим, якщо його утеплення напевно досягає межі (w_min). Як верхній шар теплий жилет
        цим правилом не обмежується.
        """
        codes = set(vest_cfg.get("codes", []))
        limit = vest_cfg.get("mid_w_min_forbidden")
        groups = set(vest_cfg.get("outer_groups", []))
        if not codes or limit is None:
            return None
        by = _by_role(c)
        mid, outer = by.get("mid"), by.get("outer")
        if mid is None or outer is None or mid.code not in codes or outer.layer_group not in groups:
            return None
        if mid.id in attrs and attrs[mid.id].w_min >= limit:
            return name(mid)
        return None

    shoes_outer_cfg = cfg.get("open_shoes_outer_rule", {})

    def open_shoes_outer_conflict(c: Candidate):
        """Назва верхнього одягу, несумісного з відкритим взуттям образу, або None.

        Коди задано в конфігурації: з одними видами верхнього одягу (пальто, плащ) відкрите взуття несумісне
        завжди, з курткою - лише якщо її утеплення напевно досягає межі (warm_w_min). Правило не залежить від погоди.
        """
        shoe_codes = set(shoes_outer_cfg.get("shoe_codes", []))
        if not shoe_codes:
            return None
        by = _by_role(c)
        shoes, outer = by.get("shoes"), by.get("outer")
        if shoes is None or outer is None or shoes.code not in shoe_codes:
            return None
        if outer.code in set(shoes_outer_cfg.get("always_codes", [])):
            return name(outer)
        limit = shoes_outer_cfg.get("warm_w_min")
        if outer.code in set(shoes_outer_cfg.get("warm_codes", [])) and limit is not None \
                and outer.id in attrs and attrs[outer.id].w_min >= limit:
            return name(outer)
        return None

    def missing_outer_for(c: Candidate):
        """Аксесуар, який за своїм утепленням потребує верхнього шару, коли верхнього одягу в образі немає.

        Діє лише за активних погодних правил.
        """
        if not weather or "outer" in c.roles:
            return None
        for item, role in zip(c.items, c.roles):
            rule = acc_rule(item, role)
            if rule and rule.get("requires_outer") and in_scope(item, role):
                return item
        return None

    vest_roles_cfg = cfg.get("vest_roles_by_warmth", {})
    cold_vest_cfg = cfg.get("cold_vest_outer_rule", {})

    def vest_role_conflict(item: Item, role: str):
        """Причина, з якої жилет не можна вдягти в цій ролі, або None.

        Діє лише для підтвердженого утеплення: жилет з утепленням 3 - лише верхній шар, з утепленням 1 - лише
        середній. Довідникове утеплення жилета не враховується, бо воно однакове для всіх жилетів.
        """
        a = attrs.get(item.id)
        if a is None or not a.confirmed or item.code not in set(vest_roles_cfg.get("codes", [])):
            return None
        if role == "mid" and a.w_min >= vest_roles_cfg.get("outer_only_w", 99):
            return f"утеплений жилет «{a.name}» (утеплення «{WARMTH_NAMES.get(a.w_min, a.w_min)}») носять лише як верхній шар"
        if role == "outer" and a.w_max <= vest_roles_cfg.get("mid_only_w", -1):
            return f"легкий жилет «{a.name}» (утеплення «{WARMTH_NAMES.get(a.w_max, a.w_max)}») носять лише як середній шар"
        return None

    def cold_vest_conflict(c: Candidate):
        """Назва безрукавного верхнього шару без теплого шару з рукавами під ним або None.

        Діє в класах холоду з конфігурації (холодно й мороз за T_low). Річ із рукавами під жилетом підходить,
        якщо її утеплення можливо досягає межі (w_max >= inner_w_min); речі без характеристик теж підходять.
        """
        if not (weather and cl in set(cold_vest_cfg.get("classes", []))):
            return None
        outer = _by_role(c).get("outer")
        if outer is None or outer.code not in set(cold_vest_cfg.get("outer_codes", [])) or not in_scope(outer, "outer"):
            return None
        need, sleeveless = cold_vest_cfg.get("inner_w_min", 2), set(cold_vest_cfg.get("sleeveless_codes", []))
        roles = set(cold_vest_cfg.get("inner_roles", []))
        for item, role in zip(c.items, c.roles):
            if role in roles and item.code not in sleeveless:
                a = attrs.get(item.id)
                if a is None or a.w_max >= need:          # перевага сумніву для невизначеного утеплення
                    return None
        return name(outer)

    def role_check(item: Item, role: str, explain: bool) -> list[str]:
        """Перевіряє річ у ролі за правилами, які не залежать від інших речей образу.

        explain=False - зупинка на першому порушенні без побудови тексту (для role_ok); explain=True - усі
        порушення зрозумілою мовою (щоб пояснити, чому бажана річ не підходить). Обидва режими виконують ті самі
        перевірки в одному порядку.
        """
        out: list[str] = []
        a = attrs.get(item.id)

        def fail(text) -> bool:
            out.append(text() if explain else "")
            return not explain

        if indoor_no_commute and removable(item, role):
            if fail(lambda: "місце – у приміщенні без дороги верхній одяг і знімні аксесуари не вдягають"):
                return out
        if role == "accessory" and item.accessory_group in event_groups:     # сумка вдома
            if fail(lambda: "тип ситуації – такий аксесуар на цій ситуації не носять"):
                return out
        vest = vest_role_conflict(item, role)
        if vest is not None:                                      # ролі жилета
            if fail(lambda: "роль речі – " + vest):
                return out
        # Формальність перевіряється за будь-якого місця. Межу всього комплекту f* перевіряє candidate_ok.
        if f is not None and a is not None:
            if role in ("bottom", "shoes") and a.f_max < f:
                if fail(lambda: f"формальність – річ підходить до рівня «{FORMALITY_NAMES.get(a.f_max, a.f_max)}», "
                                f"а для події потрібен рівень «{FORMALITY_NAMES.get(f, f)}»"):
                    return out
            if role in ("top", "full_body") and f >= 3 and a.f_max < 3:   # піджак не робить верх офіційним
                if fail(lambda: "формальність – для формальної події потрібен формальний верх або сукня "
                                f"(річ - до рівня «{FORMALITY_NAMES.get(a.f_max, a.f_max)}»)"):
                    return out
        # Річ без позначок сезонів підходить для будь-якої дати.
        if use_seasons:
            flags = seasons_of_item(item)
            if flags and not (allowed_seasons & flags) and not (cold_override and flags & {"autumn", "winter"}):
                if fail(lambda: "сезон – річ позначено для сезонів «"
                                + ", ".join(SEASON_NAMES[x] for x in SEASONS if x in flags) + "», а дата припадає на «"
                                + ", ".join(SEASON_NAMES[x] for x in SEASONS if x in allowed_seasons) + "»"):
                    return out
        # Погодні правила діють лише на речі в області дії. Річ виключається, лише якщо вона не підходить
        # за всього діапазону утеплення: для холоду перевіряється w_max, для спеки - w_min.
        if weather and in_scope(item, role):
            if a is not None:
                if role == "outer":
                    if cl in ("C", "F") and a.w_max < 2:                      # напевно надто легкий
                        if fail(lambda: f"погодні правила – надто легкий верхній одяг для холоду "
                                        f"(мінімальна температура {deg(ctx.t_low)} °C)"):
                            return out
                    if cl in ("W", "H") and item.code in type_bans:           # правило за типом речі
                        if fail(lambda: "погодні правила – такий тип верхнього одягу не вдягають у теплу погоду "
                                        f"(мінімальна температура {deg(ctx.t_low)} °C)"):
                            return out
                if role in MAIN_ROLES:
                    if ch == "H" and a.w_min >= 3:                            # напевно надто теплий
                        if fail(lambda: f"погодні правила – надто тепла річ для спеки (максимальна температура {deg(ctx.t_high)} °C)"):
                            return out
                    if role == "shoes" and cl in ("C", "F") and a.w_max <= 1: # напевно відкрите
                        if fail(lambda: "правила взуття – відкрите або легке взуття не вдягають у холод "
                                        f"(мінімальна температура {deg(ctx.t_low)} °C)"):
                            return out
            rule = acc_rule(item, role)
            if rule is not None:                                    # замість групового вікна
                if rule.get("t_low_max") is not None and ctx.t_low > rule["t_low_max"]:
                    if fail(lambda: "температура – аксесуар із таким утепленням носять, коли мінімальна температура "
                                    f"не вища за {deg(rule['t_low_max'])} °C, а очікується {deg(ctx.t_low)} °C"):
                        return out
            elif use_windows:
                # cold_limit порівнюється з T_low; hot_limit - з T_low для знімних речей або з T_high для інших.
                cold, hot, ref = window_of(item)
                if cold is not None and ctx.t_low < cold:
                    if fail(lambda: f"температура – річ розрахована на температуру від {deg(cold)} °C, а очікується "
                                    f"мінімальна температура {deg(ctx.t_low)} °C (надто легка)"):
                        return out
                if hot is not None and (ctx.t_low if ref == "low" else ctx.t_high) > hot:
                    if fail(lambda: f"температура – річ розрахована на температуру до {deg(hot)} °C, а очікується "
                                    f"{'мінімальна' if ref == 'low' else 'максимальна'} температура "
                                    f"{deg((ctx.t_low if ref == 'low' else ctx.t_high))} °C (надто тепла)"):
                        return out
            srule = shoe_rule(item, role)                          # теплі черевики
            if srule and srule.get("t_low_max") is not None and ctx.t_low > srule["t_low_max"]:
                if fail(lambda: "правила взуття – взуття з таким утепленням вдягають, коли мінімальна температура "
                                f"не вища за {deg(srule['t_low_max'])} °C, а очікується {deg(ctx.t_low)} °C"):
                    return out
        return out

    def role_ok(item: Item, role: str) -> bool:
        """Чи допускають правила річ у цій ролі (role_filter генератора)."""
        return not role_check(item, role, False)

    def role_reasons(item: Item, role: str) -> list[str]:
        """Усі причини, з яких правила не допускають річ у цій ролі (порожньо - допускають)."""
        return role_check(item, role, True)

    def frost_status(by: dict[str, Item]) -> str:
        """Стан правила морозу для образу: certain, possible або fail.

        Умова: верхній одяг з утепленням 3 або верхній одяг з утепленням 2 разом із теплим (3) внутрішнім шаром
        (середнім шаром, верхом чи сукнею). certain - умова виконується за будь-яких значень із діапазонів
        утеплення, possible - лише за деяких, fail - за жодних. Якщо верхнього одягу немає або він без
        характеристик, результат possible: наявність верхнього шару перевіряється окремо.
        """
        outer, top, mid = by.get("outer"), by.get("top") or by.get("full_body"), by.get("mid")
        if outer is None or outer.id not in attrs:
            return "possible"
        ao = attrs[outer.id]
        at = attrs.get(top.id) if top is not None else None
        # Середній шар теплий за своїм утепленням (3), а не лише за групою «knit».
        # Група враховується лише для середнього шару без характеристик у довіднику.
        am = attrs.get(mid.id) if mid is not None else None
        knit_unknown = mid is not None and am is None and mid.layer_group == "knit"
        # Узгодженість із правилом піджака: шар під піджаком не може мати утеплення 3, тож це значення
        # з діапазону не враховується як «можливо теплий внутрішній шар».
        codes = set(blazer_cfg.get("codes", []))
        limit = blazer_cfg.get("inner_w_min_forbidden")
        blazer_outer = limit is not None and outer.code in codes
        blazer_mid = limit is not None and mid is not None and mid.code in codes
        mid_wmax = (min(am.w_max, limit - 1) if blazer_outer else am.w_max) if am is not None else None
        top_wmax = (min(at.w_max, limit - 1) if (blazer_outer or blazer_mid) else at.w_max) if at is not None else None
        mid_certain = knit_unknown or (am is not None and am.w_min >= 3)
        mid_possible = knit_unknown or (mid_wmax is not None and mid_wmax >= 3)
        inner_certain = mid_certain or (at is not None and at.w_min >= 3)
        inner_possible = mid_possible or (at is None) or (top_wmax is not None and top_wmax >= 3)
        if ao.w_min >= 3 or (ao.w_min >= 2 and inner_certain):
            return "certain"
        if ao.w_max >= 3 or (ao.w_max >= 2 and inner_possible):
            return "possible"
        return "fail"

    def candidate_ok(c: Candidate) -> bool:
        """Чи проходить образ правила поєднання речей (candidate_filter генератора).

        Перевіряються мороз, межа формальності f*, піджак і жилет над теплими шарами, відкрите взуття з верхнім
        одягом, жилет у холод і аксесуари, яким потрібен верхній шар.
        """
        if weather and cl == "F" and frost_status(_by_role(c)) == "fail":
            return False
        if f is not None and formality_capacity(c, attrs, cfg, lift_roles)[0] < f:
            return False
        if blazer_conflict(c) is not None:
            return False
        if vest_conflict(c) is not None:
            return False
        if open_shoes_outer_conflict(c) is not None:               # відкрите взуття + теплий outer
            return False
        if cold_vest_conflict(c) is not None:                      # жилет у холод
            return False
        if missing_outer_for(c) is not None:
            return False
        return True

    def violations(c: Candidate) -> list[str]:
        """Повний перелік порушень правил (незалежна від role_ok перевірка за окремою реалізацією)."""
        out: list[str] = []
        by = _by_role(c)
        if f is not None:
            cap, _ = formality_capacity(c, attrs, cfg, lift_roles)
            if cap < f:
                out.append(f"формальність: межа комплекту {cap} нижча за рівень події {f}")
        inner = blazer_conflict(c)
        if inner is not None:
            out.append(f"під піджаком надто теплий шар «{inner}»")
        acc = missing_outer_for(c)
        if acc is not None:
            out.append(f"«{name(acc)}» за своїм утепленням потребує верхнього шару")
        vest = vest_conflict(c)
        if vest is not None:
            out.append(f"теплий жилет «{vest}» не носять під утепленим верхнім одягом")
        coat = open_shoes_outer_conflict(c)
        if coat is not None:
            out.append(f"відкрите взуття не поєднується з «{coat}»")
        for item, role in zip(c.items, c.roles):
            a = attrs.get(item.id)
            is_rem = role == "outer" or (role == "accessory" and item.accessory_group in removable_groups)
            if indoor_no_commute and is_rem:
                out.append(f"знімна річ «{name(item)}» не входить до образу в приміщенні")
            if role == "accessory" and item.accessory_group in event_groups:
                out.append(f"«{name(item)}» не входить до образу для цієї ситуації")
            if use_seasons:
                flags = seasons_of_item(item)
                if flags and not (allowed_seasons & flags) and not (cold_override and (flags & {"autumn", "winter"})):
                    out.append(f"«{name(item)}» не для сезону дати")
            scoped = outdoor_active or (travel and (role == "shoes" or is_rem))
            rule = acc_rule(item, role)
            if weather and scoped and rule is not None:
                if rule.get("t_low_max") is not None and ctx.t_low > rule["t_low_max"]:
                    out.append(f"«{name(item)}»: мінімальна температура {deg(ctx.t_low)} °C вища за межу {deg(rule['t_low_max'])} °C для його утеплення")
            elif weather and scoped and use_windows:
                if a is not None:
                    cold, hot, ref = a.cold_limit, a.hot_limit, a.hot_ref
                else:
                    cold = None
                    hot = group_cfg.get(item.accessory_group or "", {}).get("hot_limit")
                    ref = group_cfg.get(item.accessory_group or "", {}).get("hot_ref", "low")
                if cold is not None and ctx.t_low < cold:
                    out.append(f"«{name(item)}»: мінімальна температура {deg(ctx.t_low)} °C нижча за межу {deg(cold)} °C")
                if hot is not None:
                    reference_t = ctx.t_low if ref == "low" else ctx.t_high
                    if reference_t > hot:
                        which = "мінімальна" if ref == "low" else "максимальна"
                        out.append(f"«{name(item)}»: {which} температура {deg(reference_t)} °C вища за межу {deg(hot)} °C")
            srule = shoe_rule(item, role)
            if weather and scoped and srule and srule.get("t_low_max") is not None and ctx.t_low > srule["t_low_max"]:
                out.append(f"«{name(item)}»: мінімальна температура {deg(ctx.t_low)} °C вища за межу {deg(srule['t_low_max'])} °C для його утеплення")
        # Верхній шар обов'язковий у холод і мороз; у фільтрах генератора цю вимогу задає require_slots.
        if weather:
            outer = by.get("outer")
            if cl in ("C", "F"):
                if outer is None:
                    out.append(f"немає верхнього шару за мінімальної температури {deg(ctx.t_low)} °C")
                elif outer.id in attrs and attrs[outer.id].w_max < 2:
                    out.append(f"верхній шар «{name(outer)}» напевно надто легкий")
            if cl == "F" and outer is not None and frost_status(by) == "fail":
                out.append("мороз: потрібен верхній одяг з утепленням «теплий» або «середній» разом із теплим шаром під ним")
            if cl in ("W", "H") and outer is not None and outer.code in type_bans:
                out.append(f"«{name(outer)}» не вдягають у теплу погоду (мінімальна температура {deg(ctx.t_low)} °C)")
            for role in MAIN_ROLES:
                item = by.get(role)
                if item is None or item.id not in attrs or not (outdoor_active or (travel and role == "shoes")):
                    continue
                a = attrs[item.id]
                if ch == "H" and a.w_min >= 3:
                    out.append(f"«{a.name}» напевно надто тепле за максимальної температури {deg(ctx.t_high)} °C")
                if role == "shoes" and cl in ("C", "F") and a.w_max <= 1:
                    out.append(f"відкрите взуття «{a.name}» за мінімальної температури {deg(ctx.t_low)} °C")
        for role in ("bottom", "shoes"):
            item = by.get(role)
            if f is not None and item is not None and item.id in attrs and attrs[item.id].f_max < f:
                out.append(f"«{attrs[item.id].name}» не сягає рівня формальності {f}")
        for item, role in zip(c.items, c.roles):                    # ролі жилета
            msg = vest_role_conflict(item, role)
            if msg:
                out.append(msg)
        vest = cold_vest_conflict(c)
        if vest is not None:
            out.append(f"у холод під жилетом «{vest}» потрібен теплий шар із рукавами (утеплення від "
                       f"{cold_vest_cfg.get('inner_w_min', 2)})")
        return out

    def _explain_facts(c: Candidate) -> list[tuple]:
        """Факти для приміток до образу (спільні для технічного й користувацького подання)."""
        facts: list[tuple] = []
        by = _by_role(c)
        if f is not None:
            cap, info = formality_capacity(c, attrs, cfg, lift_roles)
            top = by.get("top") or by.get("full_body")
            if info["lifted_by"] is not None and top is not None:
                facts.append(("lifted", top, info["lifted_by"], cap))
            if info["lowered_by"] is not None:
                facts.append(("lowered", info["lowered_by"], cap))
        if weather:
            outer = by.get("outer")
            if cl in ("C", "F") and outer is not None and outer.id in attrs and attrs[outer.id].uncertain() \
                    and attrs[outer.id].w_min < 2:
                facts.append(("outer_uncertain", attrs[outer.id]))
            if cl == "F" and outer is not None and frost_status(by) == "possible":
                parts = [attrs[i.id] for i in (outer, by.get("top") or by.get("full_body"))
                         if i is not None and i.id in attrs and attrs[i.id].uncertain()]
                if parts:
                    facts.append(("frost_possible", parts))
            if ch == "H":
                for role in MAIN_ROLES:
                    item = by.get(role)
                    if item is not None and item.id in attrs and (outdoor_active or role == "shoes") \
                            and attrs[item.id].w_min < 3 <= attrs[item.id].w_max:
                        facts.append(("heat_maybe_warm", attrs[item.id]))
        return facts

    def explain(c: Candidate) -> list[str]:
        """Технічні примітки до образу для експериментів і журналів.

        Описують підйом і зниження формальності, рішення за невизначеним утепленням і можливо надто теплі речі
        в спеку.
        """
        notes: list[str] = []
        for fact in _explain_facts(c):
            kind = fact[0]
            if kind == "lifted":
                _, top, layer, cap = fact
                notes.append(f"«{name(top)}» піднято до рівня 2 шаром «{name(layer)}»; рівень комплекту {cap}.")
            elif kind == "lowered":
                _, layer, cap = fact
                notes.append(f"«{name(layer)}» знижує формальність комплекту до рівня {cap}.")
            elif kind == "outer_uncertain":
                a = fact[1]
                notes.append(f"«{a.name}»: утеплення {a.w_min}-{a.w_max}, умова верхнього шару виконується лише можливо.")
            elif kind == "frost_possible":
                parts = [f"«{a.name}» ({a.w_min}-{a.w_max})" for a in fact[1]]
                notes.append("Мороз: умова виконується лише за вищого утеплення з діапазону: " + ", ".join(parts) + ".")
            elif kind == "heat_maybe_warm":
                a = fact[1]
                notes.append(f"«{a.name}»: утеплення {a.w_min}-{a.w_max}, за T_high {deg(ctx.t_high)} °C може бути надто теплим.")
        return notes

    def explain_user(c: Candidate) -> list[str]:
        """Примітки для блоку «Чому цей образ?» - без числових рівнів і назв правил.
        """
        notes: list[str] = []
        for fact in _explain_facts(c):
            kind = fact[0]
            if kind == "lifted":
                _, top, layer, _cap = fact
                notes.append(f"«{name(layer)}» робить комплект офіційнішим, тож разом із ним «{name(top)}» підходить "
                             "для цієї події.")
            elif kind == "outer_uncertain":
                a = fact[1]
                # Діапазон утеплення речі відомий, але не дозволяє впевнено сказати, що її досить для холоду.
                # «Річ» - щоб прикметник узгоджувався з будь-якою назвою (куртка, плащ, пальто).
                notes.append(f"Річ «{a.name}» може бути недостатньо теплою за цієї температури. Перевірте її "
                             "утеплення в картці речі.")
            elif kind == "frost_possible":
                quoted = [f"«{a.name}»" for a in fact[1]]
                names = quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " і " + quoted[-1]
                notes.append(f"Для морозу цей образ підходить, лише якщо {names} достатньо теплі. Рівень утеплення "
                             "можна уточнити в картці речі.")
            elif kind == "heat_maybe_warm":
                a = fact[1]
                notes.append(f"Річ «{a.name}» може бути надто теплою для спеки (до {deg(ctx.t_high)} °C).")
        return notes

    def passed(c: Candidate) -> list[str]:
        """Коротке пояснення, які правила за умовами використання пройшов образ.

        Призначене для образів, які вже пройшли фільтри: порушень функція не шукає.
        """
        lines = [f"Структурні правила генератора: структура {c.structure}, предметів {c.size}."]
        by = _by_role(c)
        if use_seasons:
            lines.append("Сезон: усі речі допустимі для сезону дати (" + ", ".join(SEASON_NAMES[x] for x in SEASONS if x in allowed_seasons) + ").")
        if f is not None:
            cap, info = formality_capacity(c, attrs, cfg, lift_roles)     # як у candidate_ok
            text = f"Формальність: межа комплекту f* = {cap}, рівень події {f}."
            if info["lifted_by"] is not None:
                text += " Піджак чи жилет підняв верх до рівня 2."
            lines.append(text)
        if outdoor_active:
            lines.append(f"Погода надворі: T_low {deg(ctx.t_low)} °C (клас {cl}), T_high {deg(ctx.t_high)} °C (клас {ch}); температурні вікна речей і правила шарів пройдено.")
        if travel:
            lines.append(f"Погода в дорозі: T_low {deg(ctx.t_low)} °C (клас {cl}); взуття й знімні шари пройшли температурні вікна; основний комплект оцінюється за формальністю.")
        if weather and cl in ("C", "F"):
            outer = by.get("outer")
            if outer is not None:
                lines.append(f"Верхній шар обов'язковий і є: «{name(outer)}».")
        if indoor_no_commute:
            lines.append("Приміщення без дороги: знімні шари (верхній одяг, шарф, рукавички, шапка, окуляри) до образу не входять.")
        if not weather and not indoor_no_commute and ctx.venue is None:
            lines.append("Місце не вказано: погодні правила не застосовувалися (надворі чи в приміщенні, невідомо).")
        return lines

    # Перелік активних правил для показу користувачу.
    active: list[str] = []
    if use_seasons:
        active.append("сезон дати: " + ", ".join(SEASON_NAMES[s] for s in SEASONS if s in allowed_seasons))
    if f is not None:
        active.append(f"формальність: образ не менш ніж «{FORMALITY_NAMES.get(f, f)}»")
    if outdoor_active:
        active.append(f"погода надворі: мінімальна температура {deg(ctx.t_low)} °C ({CLASS_NAMES[cl]}), "
                      f"максимальна {deg(ctx.t_high)} °C ({CLASS_NAMES[ch]})")
    if travel:
        active.append(f"погода в дорозі: мінімальна температура {deg(ctx.t_low)} °C ({CLASS_NAMES[cl]}), "
                      "правила лише для взуття й знімних речей")
    if indoor_no_commute:
        active.append("приміщення без дороги: знімні шари не входять до образу")
    if event_groups:
        active.append("ситуація: " + ", ".join(ACCESSORY_GROUP_NAMES.get(g, g) for g in sorted(event_groups))
                      + " не входить до образу")
    # У холод і мороз образ без верхнього шару не формується. Якщо жодне правило не діє, генератор отримує
    # None замість фільтрів.
    require = frozenset({"outer"}) if (weather and cl in ("C", "F")) else frozenset()
    constrained = f is not None or weather or use_seasons or indoor_no_commute or bool(event_groups)
    return Constraints(ctx, role_ok if constrained else None, require, candidate_ok if constrained else None,
                       explain, violations, active, (cl, ch) if weather else None,
                       "outdoor" if outdoor_active else ("travel" if travel else None), passed, explain_user,
                       role_reasons if constrained else None)
