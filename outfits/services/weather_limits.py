"""Фактичні температурні межі взуття за утепленням (лише відображення на сторінці «Параметри»).

Таблиця не відтворює правил: для кожної пари (найнижча, найвища температура) з набору контрольних точок вона питає
сам рушій правил за умовами використання одягу (context_rules.build_constraints, той самий role_filter, що
й у рекомендаціях, капсулах і календарі), чи допускається умовна річ кожного виду взуття з кожним рівнем утеплення.

Контрольні точки. Температурні правила взуття порівнюють найнижчу або найвищу температуру з порогами, а всі пороги -
це ефективні значення погодних параметрів профілю. Тому між двома сусідніми порогами відповідь рушія стала: досить
перевірити кожен поріг (для нестрогих і строгих нерівностей) і по одній точці всередині кожного проміжку та за
крайніми порогами. Найнижча й найвища температури перебираються незалежно (повна сітка пар), тож обмеження, які
залежать від обох, не губляться. Якщо допустима множина не є добутком «умова для найнижчої × умова для найвищої»,
клітинка не спрощується, а позначається як залежна від поєднання температур.

Сезон, формальність, опади й правила складу образу не враховуються: контекст - надворі, без дати й події.
Правила й довідник лише читаються, запитів до БД немає; готові таблиці кешуються в пам'яті процесу.
"""
from __future__ import annotations

from dataclasses import dataclass

from outfits.engine import context_rules as cr
from outfits.engine.outfit_generator import Item

SHOE_CODES = ("sneakers", "canvas_shoes", "shoes", "sandals", "flat_sandals", "ankle_boots", "tall_boots")
WARMTH_LEVELS = (None, 1, 2, 3)          # None - утеплення речі не вказано (діє довідник підкатегорії)
MARGIN = 1.0                             # відступ контрольних точок за крайніми порогами, °C
_CACHE: dict = {}                        # готові таблиці; очищається повністю, коли досягнуто _CACHE_MAX
_CACHE_MAX = 32


@dataclass(frozen=True)
class Bound:
    """Межа допустимого діапазону температури."""
    value: float | None                  # None - без обмеження з цього боку
    closed: bool = True                  # True - нестрога нерівність («від», «до»), False - строга («вище», «нижче»)


@dataclass(frozen=True)
class Range:
    """Допустимий діапазон температури: нижня й верхня межі."""
    low: Bound
    high: Bound


@dataclass(frozen=True)
class Cell:
    """Клітинка таблиці для одного виду взуття й одного рівня утеплення."""
    status: str                          # "ok", "empty" (немає допустимого діапазону), "combined" (залежить від поєднання)
    t_low: tuple[Range, ...] = ()        # допустимі значення найнижчої температури
    t_high: tuple[Range, ...] = ()       # допустимі значення найвищої температури


def thresholds(values: dict) -> list[float]:
    """Пороги - ефективні значення температурних параметрів (опади на взуття не впливають, але й не заважають)."""
    return sorted({float(v) for v in values.values()})


def control_points(cuts: list[float]) -> list[tuple[float, bool]]:
    """[(температура, чи є порогом)]: кожен поріг, середина кожного проміжку, по точці за крайніми порогами."""
    if not cuts:
        return [(0.0, False)]
    points = [(cuts[0] - MARGIN, False)]
    for i, v in enumerate(cuts):
        points.append((v, True))
        if i + 1 < len(cuts):
            points.append(((v + cuts[i + 1]) / 2, False))
    points.append((cuts[-1] + MARGIN, False))
    return points


def _items():
    """Умовні речі (кожен вид взуття з кожним рівнем утеплення) і їхнє підтверджене утеплення."""
    out, confirmed = [], {}
    for code in SHOE_CODES:
        for w in WARMTH_LEVELS:
            key = f"{code}:{w or 0}"
            out.append(Item(id=key, code=code, roles=("shoes",), layer_group=None, accessory_group=None,
                            polyvore_type="shoes"))
            if w is not None:
                confirmed[key] = w
    return out, confirmed


def admissibility(rules, points: list[float], venue="outdoor", commute=False) -> dict[str, list[list[bool]]]:
    """{id умовної речі: матриця [i найнижча][j найвища] -> допускається}. Відповідає лише рушій (role_filter)."""
    items, confirmed = _items()
    grid = {it.id: [[False] * len(points) for _ in points] for it in items}
    for i, t_low in enumerate(points):
        for j, t_high in enumerate(points):
            ctx = cr.ContextInput(venue=venue, commute=commute, t_low=t_low, t_high=t_high)
            con = cr.build_constraints(items, ctx, rules.reference, rules.cfg, confirmed)
            for it in items:
                grid[it.id][i][j] = con.role_filter is None or con.role_filter(it, "shoes")
    return grid


def _ranges(flags: list[bool], points: list[tuple[float, bool]]) -> tuple[Range, ...]:
    """Неперервні проміжки допустимих контрольних точок -> межі зі строгістю."""
    out, n, i = [], len(points), 0
    while i < n:
        if not flags[i]:
            i += 1
            continue
        s = i
        while i + 1 < n and flags[i + 1]:
            i += 1
        e = i
        low = Bound(None) if s == 0 else (Bound(points[s][0], True) if points[s][1] else Bound(points[s - 1][0], False))
        high = Bound(None) if e == n - 1 else (Bound(points[e][0], True) if points[e][1] else Bound(points[e + 1][0], False))
        out.append(Range(low, high))
        i += 1
    return tuple(out)


def cell_of(matrix: list[list[bool]], points: list[tuple[float, bool]]) -> Cell:
    """Клітинка таблиці з матриці допустимості.

    combined - допустимі пари не є добутком умов для найнижчої й найвищої температури; empty - немає жодної
    реальної пари (найнижча не вища за найвищу); інакше ok з діапазонами для кожної з двох температур.
    """
    n = len(points)
    rows = [any(matrix[i]) for i in range(n)]                    # найнижча допустима хоча б з якоюсь найвищою
    cols = [any(matrix[i][j] for i in range(n)) for j in range(n)]
    if any(matrix[i][j] != (rows[i] and cols[j]) for i in range(n) for j in range(n)):
        return Cell("combined")
    temps = [p[0] for p in points]
    # реальний період: найнижча не вища за найвищу
    if not any(rows[i] and cols[j] and temps[i] <= temps[j] for i in range(n) for j in range(n)):
        return Cell("empty")
    return Cell("ok", _ranges(rows, points), _ranges(cols, points))


def shoe_table(rules, values: dict, venue="outdoor", commute=False) -> list[tuple[str, str, list[Cell]]]:
    """[(код, назва, [клітинка для кожного рівня WARMTH_LEVELS])]. values - ефективні значення параметрів."""
    # Ключ - базові правила (кешований об'єкт get_rules) і ефективні значення: ефективні правила профілю однозначно
    # визначаються ними (weather_settings.rules_for), тож копія правил не потрібна для повторного показу.
    from outfits.services.engine import get_rules
    key = (id(get_rules()), tuple(sorted(values.items())), venue, commute)
    if key in _CACHE:
        return _CACHE[key]
    points = control_points(thresholds(values))
    temps = [p[0] for p in points]
    grid = admissibility(rules, temps, venue, commute)
    table = []
    for code in SHOE_CODES:
        ref = rules.reference.get(code)
        cells = [cell_of(grid[f"{code}:{w or 0}"], points) for w in WARMTH_LEVELS]
        table.append((code, ref.name if ref is not None else code, cells))
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = table
    return table


# ---------------------------------------------------------------- текст для користувача

def _deg(v):
    """Температура для тексту таблиці."""
    return f"{cr.deg(v)} °C"


def range_text(r: Range) -> str:
    """Текст діапазону: «від/вище …» і «до/нижче …»."""
    parts = []
    if r.low.value is not None:
        parts.append(("від " if r.low.closed else "вище ") + _deg(r.low.value))
    if r.high.value is not None:
        parts.append(("до " if r.high.closed else "нижче ") + _deg(r.high.value))
    return " ".join(parts)


def cell_lines(cell: Cell) -> list[str]:
    """Рядки клітинки: «мін.: …», «макс.: …» або пояснення."""
    if cell.status == "empty":
        return ["немає допустимого температурного діапазону"]
    if cell.status == "combined":
        return ["залежить від поєднання найнижчої й найвищої температури"]
    lines = []
    for label, ranges in (("мін.", cell.t_low), ("макс.", cell.t_high)):
        texts = [range_text(r) for r in ranges]
        if any(texts):
            lines.append(f"{label}: " + " або ".join(t for t in texts if t))
    return lines or ["без температурних обмежень"]
