"""Формування погодних умов капсули.

Погодна умова (Condition) задається одним із трьох режимів:
- forecast: прогноз для заданого періоду. Дні групуються за класами мінімальної та максимальної
  температури, сезонами й активністю сезонного винятку. Для кожної групи визначаються найнижча
  мінімальна, найвища максимальна та найвища мінімальна температура (t_min_max).
  Допустимість комплекту перевіряється у двох точках:
  1) найнижча мінімальна та найвища максимальна температура;
  2) найвища мінімальна та найвища максимальна температура.
  Друга точка необхідна для перевірки верхніх меж за мінімальною температурою для курток,
  теплого взуття, рукавичок, шарфів і головних уборів.
  За однакових температурних класів, сезонів та активності сезонного винятку двоточкова
  перевірка еквівалентна перевірці кожного дня групи, оскільки решта правил задає окремі
  межі мінімальної або максимальної температури (capsules.tests_two_point);
- manual: заданий вручну температурний діапазон та сезон;
- season: лише сезон, без перевірки температурної придатності комплектів.

За відсутності реальних дат для перевірки сезонності використовується технічна дата
середини сезону (15 січня, квітня, липня або жовтня), яка відповідає лише одному сезону.
Ця дата не відображається та не зберігається як дата користувача.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# Місяць технічної дати сезону (15-те число): середина сезону, не перехідний місяць.
SEASON_MONTH = {"winter": 1, "spring": 4, "summer": 7, "autumn": 10}
SEASON_LABELS = {"winter": "зима", "spring": "весна", "summer": "літо", "autumn": "осінь"}
CLASS_LABELS = {"F": "мороз", "C": "холодно", "M": "прохолодно", "W": "тепло", "H": "спека"}


def technical_season_day(season, year=None):
    """Внутрішня дата середини сезону лише для правил сезонності."""
    if season not in SEASON_MONTH:
        raise ValueError(f"Невідомий сезон: {season}")
    return date(year or date.today().year, SEASON_MONTH[season], 15)


@dataclass(frozen=True)
class Condition:
    """Погодна умова капсули (режим, температури, сезон, дні групи прогнозу) і підпис для користувача."""
    kind: str                                       # forecast | manual | season
    t_min: float | None = None
    t_max: float | None = None
    season: str | None = None
    days: tuple[date, ...] = ()                     # реальні дати групи (лише forecast)
    label: str = ""
    t_min_max: float | None = None                  # найвища мінімальна температура днів групи (лише forecast)

    @property
    def rule_day(self):
        """Дата для правил: перший день групи прогнозу (сезони всіх днів групи однакові) або технічна дата сезону."""
        return self.days[0] if self.days else technical_season_day(self.season)


def manual_condition(t_min, t_max, season):
    """Умова з температурою вручну й сезоном; некоректні температури - ValueError."""
    if t_min is None or t_max is None or t_min > t_max:
        raise ValueError("Для ручної умови потрібні мінімальна й максимальна температура (мінімальна не вища).")
    return Condition("manual", float(t_min), float(t_max), season, (),
                     f"{t_min:g}…{t_max:g} °C, {SEASON_LABELS.get(season, season)}")


def season_condition(season):
    """Умова лише за сезоном, без температури (погодні правила не діють)."""
    technical_season_day(season)
    return Condition("season", None, None, season, (), f"{SEASON_LABELS[season]}, без температури")


def forecast_conditions(daily, cuts, *, cfg=None):
    """Групування днів прогнозу в погодні умови за сезонами дати та парою класів температури чинних правил.

    daily - [(дата, мінімальна, максимальна)]; cuts - межі класів (class_cuts); cfg - конфігурація правил
    (типово чинна). Повертає [(Condition, кількість днів)] у порядку першої дати групи. Ключ групи: набір сезонів
    дати, клас мінімальної, клас максимальної температури й активність сезонного винятку.

    У перехідних місяцях seasons_of() може повертати два сезони. Групуються лише
    дні з однаковим набором сезонів, щоб перевірка обгортки була коректною.

    Сезонний виняток (season.cold_override_t_low чинної конфігурації: за мінімальної температури, нижчої за поріг,
    допускаються осінні й зимові речі) - ще одна ознака ключа. Без неї в одній групі опинялися дні з винятком і без
    нього (наприклад, 5…15 і 8…15 °C влітку), і виняток обгортки поширювався на день, для якого він не діє.
    Умова та сама, що в context_rules.build_constraints (строго «нижче»); якщо порогу в конфігурації немає,
    ознака не додається.
    """
    from outfits.engine.context_rules import SEASONS, seasons_of, weather_class
    if cfg is None:
        from outfits.services.engine import get_rules
        cfg = get_rules().cfg
    override_below = (cfg.get("season") or {}).get("cold_override_t_low")
    groups = {}
    for day, lo, hi in sorted(daily):
        season_signature = seasons_of(day, cfg)
        cold_override = override_below is not None and lo < override_below
        key = (season_signature, weather_class(lo, cuts), weather_class(hi, cuts), cold_override)
        groups.setdefault(key, []).append((day, lo, hi))
    out = []
    for (season_signature, c_lo, c_hi, _), rows in groups.items():
        lo, hi = min(r[1] for r in rows), max(r[2] for r in rows)
        warm_morning = max(r[1] for r in rows)
        days = tuple(r[0] for r in rows)
        name = CLASS_LABELS[c_lo] if c_lo == c_hi else f"{CLASS_LABELS[c_lo]} вранці, {CLASS_LABELS[c_hi]} вдень"
        season_label = "/".join(SEASON_LABELS[s] for s in SEASONS if s in season_signature)
        label = f"{name}: {lo:g}…{hi:g} °C, {season_label} ({len(days)} дн.: {', '.join(f'{d:%d.%m}' for d in days)})"
        out.append((Condition("forecast", lo, hi, None, days, label, warm_morning), len(days)))
    out.sort(key=lambda x: x[0].days[0])
    return out
