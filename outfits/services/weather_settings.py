"""Персональні погодні параметри профілю (Profile.weather_settings) і ефективна конфігурація правил.

Запропоновані системою значення - це поточні context_rules.json і subcategory_context.csv; вони не змінюються з
інтерфейсу. Користувачу доступні 23 параметри (PARAMS). Профіль зберігає лише відмінності від запропонованих:

    {"version": 1, "mode": "system" | "custom", "values": {"<ідентифікатор параметра>": число, ...}}

- Порожній JSON або mode "system": діють запропоновані значення (власні значення в режимі "system" - раніше
  збережені й неактивні; вони не застосовуються і замінюються під час наступного збереження форми).
- mode "custom": діють власні значення, для решти параметрів - запропоновані.
- Під час збереження режим визначається автоматично: є відмінності - "custom", немає - "system".
- Ключі RETIRED_KEYS (параметри, що тепер лише системні) ігноруються під час читання.

rules_for(profile, base) повертає правила для операції користувача: у режимі запропонованих параметрів (або без
власних значень, або за некоректних збережених даних) - сам спільний об'єкт base; інакше - копію з власними
значеннями (змінені розділи cfg копіюються глибоко, змінені записи довідника замінюються). Спільний об'єкт
правил і модель C не змінюються й не перезавантажуються. Кешування немає: конфігурація формується на операцію.

Пороги м'яких пріоритетів ранжування (ranking.json), які мають той самий зміст, що й межі температурних класів,
у власному режимі беруться з ефективних меж класів (RANKING_LINKS); із запропонованими значеннями вони збігаються.
Інші пороги ранжування (зокрема 12 °C переваги теплішого верхнього одягу) - системні.
"""
from __future__ import annotations

import copy
import dataclasses
import logging
import math
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

VERSION = 1
MODE_SYSTEM = "system"
MODE_CUSTOM = "custom"
MODES = (MODE_SYSTEM, MODE_CUSTOM)

GROUP_GENERAL = "Загальні температурні межі"
GROUP_CLOTHING = "Одяг і взуття"
GROUP_WARM = "Аксесуари й тепле взуття"
GROUP_PRECIPITATION = "Опади"
GROUPS = (GROUP_GENERAL, GROUP_CLOTHING, GROUP_WARM, GROUP_PRECIPITATION)
GROUP_HINTS = {
    GROUP_GENERAL: "Вибраний період – подія або день.",
    GROUP_CLOTHING: "Річ пропонується лише в цих межах. У дорозі вони діють для взуття й куртки.",
    GROUP_WARM: "Діють надворі й у дорозі.",
    GROUP_PRECIPITATION: "Впливають лише на порядок образів і поради.",
}
SUB_LOW = "Найнижча температура за вибраний період"
SUB_HIGH = "Найвища температура за вибраний період"
SUB_SUM = "Кількість опадів за вибраний період"

# Параметри, які раніше були доступні користувачу, але тепер діють лише за системною конфігурацією. Якщо вони є в
# раніше збереженому документі, вони ігноруються (не впливають на підбір і не роблять недійсними інші значення).
RETIRED_KEYS = frozenset({"season_cold_override", "warmer_outer", "umbrella_probability", "temperature_swing"})

T_RANGE = (-50.0, 50.0)
_NUMBER = re.compile(r"[+-]?\d+(\.\d+)?")


@dataclass(frozen=True)
class Param:
    """Опис параметра: назва в інтерфейсі, де зберігається значення в конфігурації, допустимий діапазон."""
    key: str            # стабільний ідентифікатор у Profile.weather_settings["values"]
    group: str
    label: str          # коротка назва рядка в інтерфейсі (без технічних позначень)
    unit: str
    kind: str           # "cfg" - значення в context_rules.json; "ref" - межа в довіднику підкатегорій
    path: tuple         # cfg: шлях ключів; ref: (код підкатегорії, "cold_limit" | "hot_limit")
    lo: float
    hi: float
    lo_open: bool = False   # True - нижня межа не входить (для опадів: 0 означав би «опади завжди»)
    integer: bool = False
    subgroup: str = ""      # підзаголовок у таблиці: яка температура (найнижча чи найвища) порівнюється
    bound: str = ""         # слово перед полем: «від», «до», «нижче»

    @property
    def title(self) -> str:
        """Повна назва (для поля без зору й повідомлень про помилки)."""
        sub = f"{self.subgroup.lower()} " if self.subgroup else ""
        return f"{self.label}: {sub}{self.bound}".strip()


def _t(key, group, label, kind, path, subgroup, bound):
    """Температурний параметр (°C) зі спільним допустимим діапазоном T_RANGE."""
    return Param(key, group, label, "°C", kind, path, *T_RANGE, subgroup=subgroup, bound=bound)


PARAMS: tuple[Param, ...] = (
    # Загальні температурні межі (класи). Межа тепла діє і за найнижчою (пальто), і за найвищою температурою
    # (порядок образів), тому для неї підзаголовок не вказується.
    _t("class_frost", GROUP_GENERAL, "Мороз", "cfg", ("class_cuts", "C"), SUB_LOW, "нижче"),
    _t("class_cold", GROUP_GENERAL, "Холодно, потрібен верхній одяг", "cfg", ("class_cuts", "M"), SUB_LOW, "нижче"),
    _t("class_warm", GROUP_GENERAL, "Тепло", "cfg", ("class_cuts", "W"), "", "від"),
    _t("class_heat", GROUP_GENERAL, "Спека", "cfg", ("class_cuts", "H"), SUB_HIGH, "від"),
    # Одяг і взуття (довідник підкатегорій). Куртку можна зняти, тому її межа - за найнижчою температурою.
    _t("jacket_hot", GROUP_CLOTHING, "Куртка", "ref", ("jacket", "hot_limit"), SUB_LOW, "до"),
    _t("shorts_cold", GROUP_CLOTHING, "Шорти", "ref", ("shorts", "cold_limit"), SUB_LOW, "від"),
    _t("sneakers_cold", GROUP_CLOTHING, "Кросівки", "ref", ("sneakers", "cold_limit"), SUB_LOW, "від"),
    _t("canvas_shoes_cold", GROUP_CLOTHING, "Кеди", "ref", ("canvas_shoes", "cold_limit"), SUB_LOW, "від"),
    _t("shoes_cold", GROUP_CLOTHING, "Туфлі", "ref", ("shoes", "cold_limit"), SUB_LOW, "від"),
    _t("sandals_cold", GROUP_CLOTHING, "Босоніжки", "ref", ("sandals", "cold_limit"), SUB_LOW, "від"),
    _t("flat_sandals_cold", GROUP_CLOTHING, "Сандалі", "ref", ("flat_sandals", "cold_limit"), SUB_LOW, "від"),
    _t("sweatshirt_hot", GROUP_CLOTHING, "Світшот", "ref", ("sweatshirt", "hot_limit"), SUB_HIGH, "до"),
    _t("hoodie_hot", GROUP_CLOTHING, "Худі", "ref", ("hoodie", "hot_limit"), SUB_HIGH, "до"),
    _t("tall_boots_hot", GROUP_CLOTHING, "Чоботи", "ref", ("tall_boots", "hot_limit"), SUB_HIGH, "до"),
    # Аксесуари й тепле взуття: усі межі - за найнижчою температурою (назви рівнів утеплення - як у гардеробі)
    _t("warm_shoes", GROUP_WARM, "Взуття з утепленням «теплий»", "cfg", ("shoes_warmth_rules", "3", "t_low_max"),
       SUB_LOW, "до"),
    _t("headwear_medium", GROUP_WARM, "Головний убір з утепленням «середній»", "cfg",
       ("accessory_warmth_rules", "headwear", "2", "t_low_max"), SUB_LOW, "до"),
    _t("headwear_warm", GROUP_WARM, "Головний убір з утепленням «теплий»", "cfg",
       ("accessory_warmth_rules", "headwear", "3", "t_low_max"), SUB_LOW, "до"),
    _t("scarf_medium", GROUP_WARM, "Шарф з утепленням «середній»", "cfg",
       ("accessory_warmth_rules", "scarf", "2", "t_low_max"), SUB_LOW, "до"),
    _t("scarf_warm", GROUP_WARM, "Шарф з утепленням «теплий»", "cfg",
       ("accessory_warmth_rules", "scarf", "3", "t_low_max"), SUB_LOW, "до"),
    _t("scarf_any", GROUP_WARM, "Шарф без вказаного утеплення", "cfg", ("accessory_groups", "scarf", "hot_limit"),
       SUB_LOW, "до"),
    _t("gloves", GROUP_WARM, "Рукавички", "cfg", ("accessory_groups", "gloves", "hot_limit"), SUB_LOW, "до"),
    # Опади
    Param("rain_mm", GROUP_PRECIPITATION, "Дощ", "мм", "cfg", ("precipitation", "rain_mm"), 0.0, 100.0,
          lo_open=True, subgroup=SUB_SUM, bound="від"),
    Param("snow_cm", GROUP_PRECIPITATION, "Сніг", "см", "cfg", ("precipitation", "snow_cm"), 0.0, 100.0,
          lo_open=True, subgroup=SUB_SUM, bound="від"),
)
BY_KEY = {p.key: p for p in PARAMS}

# Короткі пояснення під рядком параметра (лише текст; {ключ} - чинне значення параметра): лише взаємозалежності, які
# не видно з назви. Описують дію чинних правил рушія (context_rules.role_check) і не впливають на неї.
# Ролі - як у системі (recommendation.ROLE_LABELS): «верх», «низ», «суцільний одяг», «взуття».
PARAM_NOTES: dict[str, str] = {
    "class_cold": "Також нижня межа для легкого взуття й легкого верхнього одягу.",
    "class_warm": "Від цієї межі не пропонується пальто.",
    "class_heat": "Від цієї межі не пропонуються верх, низ, суцільний одяг і взуття з утепленням «теплий».",
}


def param_note(key: str, values: dict) -> str:
    """Пояснення під рядком параметра з підставленими чинними значеннями (порожньо - пояснення немає)."""
    text = PARAM_NOTES.get(key, "")
    return text.format(**{k: format_value(v) for k, v in values.items()}) if text else ""

# Пороги ranking.json, які мають той самий зміст, що й межі класів (шлях у ranking.json -> ключ параметра).
# Поріг переваги теплішого верхнього одягу і нижня межа «тепле на тепле» (12 °C) - системні й не пов'язуються.
RANKING_LINKS: tuple[tuple[tuple, str], ...] = (
    (("cool_outer_priority", "t_max_below"), "class_warm"),     # «прохолодно»: найвища нижче межі «тепло»
    (("open_shoes_priority", "t_min_below"), "class_warm"),     # літні речі: день не теплий за найнижчою
    (("open_shoes_priority", "t_max_below"), "class_heat"),     # літні речі: день не спекотний за найвищою
    (("warm_on_warm_priority", "t_min_below"), "class_warm"),   # «тепле на тепле»: найнижча нижче межі «тепло»
)

# Узгодженість повної ефективної конфігурації: (менший, більший, текст помилки).
ORDER_RULES: tuple[tuple[str, str, str], ...] = (
    ("class_frost", "class_cold", "Межа морозу має бути нижчою за межу холоду."),
    ("class_cold", "class_warm", "Межа холоду має бути нижчою за межу тепла."),
    ("class_warm", "class_heat", "Межа тепла має бути нижчою за межу спеки."),
)
ORDER_RULES_NON_STRICT: tuple[tuple[str, str, str], ...] = (
    ("headwear_warm", "headwear_medium",
     "Межа для головного убору з утепленням «теплий» не може бути вищою, ніж для «середнього»."),
    ("scarf_warm", "scarf_medium", "Межа для шарфа з утепленням «теплий» не може бути вищою, ніж для «середнього»."),
)


class WeatherSettingsError(ValueError):
    """Помилки валідації: errors - {ключ параметра або "": текст}."""

    def __init__(self, errors: dict):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


# ---------------------------------------------------------------- запропоновані значення

def _get(d, path):
    """Значення вкладеного словника за шляхом ключів."""
    for k in path:
        d = d[k]
    return d


def _set(d, path, value):
    """Записує значення у вкладений словник за шляхом ключів."""
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value


def system_values(rules=None) -> dict:
    """Запропоновані системою значення всіх параметрів з поточних конфігурацій."""
    from .engine import get_rules
    rules = rules or get_rules()
    out = {}
    for p in PARAMS:
        if p.kind == "cfg":
            out[p.key] = float(_get(rules.cfg, p.path))
        else:
            code, attr = p.path
            out[p.key] = float(getattr(rules.reference[code], attr))
    return out


# ---------------------------------------------------------------- валідація

def format_value(x) -> str:
    """Число для інтерфейсу: без зайвого нуля, з десятковою комою (0,5; 12; -2,5)."""
    text = f"{float(x):.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return ("0" if text == "-0" else text).replace(".", ",")


_num = format_value                     # коротка назва для текстів помилок


def _check_number(p: Param, value):
    """Текст помилки або None.

    Числа не округлюються: дозволено не більше одного знака після коми. Діапазон перевіряється до перевірки
    знаків, тому надзвичайно великі числа не спричиняють переповнення.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "Введіть число."
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or (number <= p.lo if p.lo_open else number < p.lo) or number > p.hi:
        low = f"більше {_num(p.lo)}" if p.lo_open else f"від {_num(p.lo)}"
        return f"Допустимі значення: {low} до {_num(p.hi)} {p.unit}."
    if p.integer and number != int(number):
        return "Введіть ціле число."
    if abs(number * 10 - round(number * 10)) > 1e-6:
        return "Допускається не більше одного знака після коми."
    return None


def check_value(key: str, value):
    """Перевірка одного значення (тип, діапазон, точність) без узгодженості з іншими. Текст помилки або None."""
    return _check_number(BY_KEY[key], value)


def parse_input(text):
    """Значення з поля форми: None - поле порожнє (діє запропоноване значення); число; або ValueError з текстом.

    Десятковим роздільником може бути кома або крапка.
    """
    text = (text or "").strip().replace(" ", "").replace(",", ".").replace("\u2212", "-")
    if not text:
        return None
    if len(text) > 12 or not _NUMBER.fullmatch(text):
        raise ValueError("Введіть число, наприклад 12 або 12,5.")
    return float(text)


def validate_values(values: dict, base: dict | None = None) -> dict:
    """Перевіряє власні значення і повну ефективну конфігурацію (запропоновані + власні).

    Повертає {ключ: число}; помилки, зокрема невідомі ключі, - WeatherSettingsError.
    """
    if not isinstance(values, dict):
        raise WeatherSettingsError({"": "Некоректний формат погодних налаштувань."})
    errors, clean = {}, {}
    for key, value in values.items():
        p = BY_KEY.get(key)
        if p is None:
            errors[str(key)] = "Невідомий параметр."
            continue
        problem = _check_number(p, value)
        if problem:
            errors[key] = problem
        else:
            clean[key] = float(value)
    if errors:
        raise WeatherSettingsError(errors)
    effective = {**(base if base is not None else system_values()), **clean}

    def add(key, text):
        errors[key] = f"{errors[key]} {text}" if key in errors else text
    for lo, hi, text in ORDER_RULES:
        if not effective[lo] < effective[hi]:
            add(hi if hi in clean else lo, text)
    for lo, hi, text in ORDER_RULES_NON_STRICT:
        if not effective[lo] <= effective[hi]:
            add(hi if hi in clean else lo, text)
    if errors:
        raise WeatherSettingsError(errors)
    return clean


def parse_stored(raw) -> tuple[str, dict]:
    """Збережені налаштування профілю -> (режим, власні значення), без перевірки узгодженості.

    Порожній JSON (наявні профілі) - запропоновані параметри. Інакше потрібні version == VERSION, відомий mode
    і словник values; невідома версія формату не застосовується.
    """
    if raw is None or raw == {}:
        return MODE_SYSTEM, {}
    if not isinstance(raw, dict):
        raise WeatherSettingsError({"": "Некоректний формат погодних налаштувань."})
    version = raw.get("version")
    if isinstance(version, bool) or version != VERSION:
        raise WeatherSettingsError({"": f"Невідома версія формату погодних налаштувань: {version!r}."})
    mode, values = raw.get("mode"), raw.get("values", {})
    if mode not in MODES or not isinstance(values, dict):
        raise WeatherSettingsError({"": "Некоректний формат погодних налаштувань."})
    return mode, {k: v for k, v in values.items() if k not in RETIRED_KEYS}   # вилучені параметри не діють


def _resolve(profile, defaults) -> dict:
    """Спільна логіка active_values і rules_for: власні значення, що діють ({} - запропоновані параметри).

    defaults - функція, що повертає запропоновані значення (викликається лише для перевірки власних значень).
    Некоректні збережені дані не застосовуються; попередження записується в журнал.
    """
    raw = getattr(profile, "weather_settings", None) if profile is not None else None
    try:
        mode, values = parse_stored(raw)
        if mode != MODE_CUSTOM or not values:
            return {}
        return validate_values(values, defaults())
    except WeatherSettingsError as exc:
        logger.warning("Погодні налаштування профілю %s некоректні, діють запропоновані значення: %s",
                       getattr(profile, "pk", None), exc)
        return {}


def active_values(profile, base_values: dict | None = None) -> dict:
    """Власні значення, які діють зараз ({} - запропоновані параметри)."""
    return _resolve(profile, lambda: base_values if base_values is not None else system_values())


# ---------------------------------------------------------------- зміна налаштувань профілю

def stored(profile) -> dict:
    """Збережений документ налаштувань профілю в повному форматі (версія, режим, власні значення)."""
    mode, values = parse_stored(profile.weather_settings)
    return {"version": VERSION, "mode": mode, "values": dict(values)}


def differences(values: dict, suggested: dict | None = None) -> dict:
    """Лише значення, що відрізняються від запропонованих системою (рівне значення - не перевизначення)."""
    suggested = suggested if suggested is not None else system_values()
    return {k: v for k, v in values.items() if abs(v - suggested[k]) > 1e-9}


def save_settings(profile, values: dict) -> dict:
    """Збереження з форми; values - значення полів (порожні поля не передаються).

    Повна ефективна конфігурація перевіряється; у БД записуються лише відмінності від запропонованих значень,
    а режим визначається за ними: є відмінності - власні параметри, немає - запропоновані. Раніше збережені
    неактивні значення при цьому замінюються. Запис - одним оновленням поля профілю в транзакції.
    """
    from django.db import transaction
    clean = validate_values(values)
    own = differences(clean)
    with transaction.atomic():
        profile.weather_settings = {"version": VERSION, "mode": MODE_CUSTOM if own else MODE_SYSTEM, "values": own}
        profile.save(update_fields=["weather_settings"])
    return profile.weather_settings


def inactive_count(profile) -> int:
    """Кількість раніше збережених власних значень, відмінних від запропонованих, які зараз не застосовуються.

    Такі значення бувають лише в режимі запропонованих параметрів.
    """
    try:
        mode, values = parse_stored(getattr(profile, "weather_settings", None))
    except WeatherSettingsError:
        return 0
    if mode != MODE_SYSTEM or not values:
        return 0
    try:
        return len(differences(validate_values(values)))
    except WeatherSettingsError:                       # некоректні неактивні значення теж не застосовуються
        return sum(k in BY_KEY for k in values)


def effective_values(profile) -> dict:
    """Значення всіх параметрів, які зараз діють для профілю (запропоновані з урахуванням власних)."""
    suggested = system_values()
    return {**suggested, **_resolve(profile, lambda: suggested)}


def save_custom(profile, values: dict) -> dict:
    """Записує повний набір власних значень і вмикає режим власних параметрів.

    Для ключів, яких немає, діють запропоновані значення. Значення, що збігаються із запропонованими, теж
    зберігаються як власні.
    """
    clean = validate_values(values)
    profile.weather_settings = {"version": VERSION, "mode": MODE_CUSTOM, "values": clean}
    profile.save(update_fields=["weather_settings"])
    return profile.weather_settings


def set_mode(profile, mode: str) -> dict:
    """Перемикання режиму без втрати власних значень."""
    if mode not in MODES:
        raise WeatherSettingsError({"": "Невідомий режим погодних налаштувань."})
    try:
        current = stored(profile)
    except WeatherSettingsError:
        current = {"version": VERSION, "mode": MODE_SYSTEM, "values": {}}
    if mode == MODE_CUSTOM and current["values"]:
        validate_values(current["values"])
    current["mode"] = mode
    profile.weather_settings = current
    profile.save(update_fields=["weather_settings"])
    return profile.weather_settings


def restore_suggested(profile) -> dict:
    """«Відновити запропоновані значення»: власні значення очищаються, діють запропоновані параметри."""
    profile.weather_settings = {"version": VERSION, "mode": MODE_SYSTEM, "values": {}}
    profile.save(update_fields=["weather_settings"])
    return profile.weather_settings


# ---------------------------------------------------------------- ефективна конфігурація

def rules_for(profile, base=None):
    """Правила для операції користувача (див. опис модуля). base - спільні правила (за замовчуванням get_rules())."""
    from .engine import get_rules
    base = base if base is not None else get_rules()
    cache = {}

    def defaults():
        if "v" not in cache:
            cache["v"] = system_values(base)
        return cache["v"]
    values = _resolve(profile, defaults)
    if not values:
        return base                     # запропоновані параметри: спільний об'єкт без жодних змін
    effective = {**defaults(), **values}
    cfg = copy.deepcopy(base.cfg)
    reference = dict(base.reference)
    for key, value in values.items():
        p = BY_KEY[key]
        if p.kind == "cfg":
            _set(cfg, p.path, value)
        elif p.kind == "ref":
            code, attr = p.path
            reference[code] = dataclasses.replace(reference[code], **{attr: value})
    return dataclasses.replace(base, cfg=cfg, reference=reference, weather=effective)


def ranking_config_for(rules, rank_cfg: dict) -> dict:
    """Конфігурація ранжування для правил rules.

    У власному режимі - копія rank_cfg з порогами, пов'язаними з межами класів (RANKING_LINKS); решта порогів
    системні. Інакше - rank_cfg без змін.
    """
    effective = getattr(rules, "weather", None)
    if not effective:
        return rank_cfg
    out = copy.deepcopy(rank_cfg)
    for path, key in RANKING_LINKS:
        _set(out, path, effective[key])
    return out
