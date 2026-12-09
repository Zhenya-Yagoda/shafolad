"""Опади для «Образів на день»: проста оцінка дощу й снігу за інтервал події та текстові поради.

Дані - суми з прогнозу Open-Meteo (weather.forecast): дощ = rain + showers (мм), сніг = snowfall (см). Пороги -
початкові евристичні значення з context_rules.json (блок "precipitation"), а не фізичні межі. Класифікації
інтенсивності немає: визначається лише наявність дощу, снігу або обох. Вплив на підбір - лише м'який ключ ранжування
precipitation_key (services/ranking.py); жорсткі правила не змінюються. Парасолька - лише текстова порада.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class PrecipitationInfo:
    """Дані про опади за інтервал події з прогнозу."""
    rain_mm: float | None = None             # сума за інтервал; None - даних немає
    snowfall_cm: float | None = None
    probability_max: int | None = None       # максимальна погодинна ймовірність опадів, %


@dataclass
class PrecipitationAssessment:
    """Оцінка опадів: дощ, сніг, порада взяти парасольку й тексти приміток."""
    rain: bool = False
    snow: bool = False
    umbrella: bool = False
    notes: list = field(default_factory=list)


def _fmt(x):
    """Число для тексту: до 0,1, без зайвого нуля, з десятковою комою."""
    return f"{x:.1f}".rstrip("0").rstrip(".").replace(".", ",")


def assess(info: PrecipitationInfo | None, cfg: dict, venue_key: str | None = None) -> PrecipitationAssessment:
    """Оцінює опади за порогами з конфігурації та формує примітки.

    Дощ - якщо rain_mm не менше порога rain_mm, сніг - якщо snowfall_cm не менше порога snow_cm. Порада взяти
    парасольку - лише за дощу й імовірності опадів від umbrella_probability %. Відсутні дані на підбір не
    впливають. У приміщенні й за невідомого місця примітка не згадує перевагу закритого взуття й верхнього одягу.
    """
    out = PrecipitationAssessment()
    if info is None:
        return out
    p = cfg.get("precipitation") or {}
    rain_t, snow_t = p.get("rain_mm", 0.5), p.get("snow_cm", 0.5)
    if info.rain_mm is None and info.snowfall_cm is None:
        out.notes.append("Дані про опади зараз недоступні.")
        return out
    out.rain = info.rain_mm is not None and info.rain_mm >= rain_t
    out.snow = info.snowfall_cm is not None and info.snowfall_cm >= snow_t
    indoor = venue_key in ("indoor", "unknown")
    # Тексти для користувача; правило (м'який пріоритет після температури) описано в ranking.precipitation_key.
    if out.rain:
        out.notes.append(f"Очікується дощ (близько {_fmt(info.rain_mm)} мм)" +
                         ("." if indoor else ": перевагу надано закритому взуттю та плащу."))
    if out.snow:
        out.notes.append(f"Очікується сніг (близько {_fmt(info.snowfall_cm)} см)" +
                         ("." if indoor else ": перевагу надано закритому взуттю та теплому верхньому одягу."))
    if out.rain and info.probability_max is not None and info.probability_max >= p.get("umbrella_probability", 50):
        out.umbrella = True
        out.notes.append(f"Рекомендовано взяти парасольку: імовірність опадів до {info.probability_max} %.")
    if not out.rain and not out.snow and ((info.rain_mm or 0) > 0 or (info.snowfall_cm or 0) > 0):
        out.notes.append("Можливі невеликі опади.")
    if info.rain_mm is None or info.snowfall_cm is None:
        missing = "дощ" if info.rain_mm is None else "сніг"
        out.notes.append(f"Немає даних про {missing}.")
    return out
