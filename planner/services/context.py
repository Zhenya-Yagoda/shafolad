"""Перетворення події календаря на GroupEvent для outfits.services.day_outfits.run_group.

Місце: використовується місце події або типове місце ситуації з каталогу. Якщо обидва відсутні,
підбір не виконується (стан unavailable). Невідоме місце не прирівнюється до приміщення без дороги.

Температура: ручна має пріоритет незалежно від місця події. За її відсутності прогноз Open-Meteo
запитується для міста події або профілю на години події (для всього дня - з 08:00 до 20:00).
Погодні правила застосовуються:
- надворі - до всіх речей;
- у приміщенні з дорогою - до взуття та знімних шарів;
- у приміщенні без дороги - не застосовуються, прогноз не запитується.

Якщо необхідну температуру визначити неможливо, підбір не виконується (стан unavailable).

Опади визначаються за тим самим прогнозом. За ручної температури або відсутності даних про дощ
і сніг опади вважаються невідомими. М'який ключ опадів не надає переваги жодному образу,
а користувачу відображається відповідне пояснення.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from outfits.services.day_outfits import GroupEvent
from outfits.services.recommendation import VENUE_CHOICES, RecommendationRequest

# Стан погоди події.
WEATHER_OK = "forecast"
WEATHER_MANUAL = "manual"
WEATHER_NOT_NEEDED = "not_needed"
WEATHER_UNAVAILABLE = "unavailable"


@dataclass
class EventContext:
    """Умови однієї події для підбору: group_event (None - подію не можна планувати, причина в problem), стан погоди
    й рядки пояснення для сторінки."""
    event: object                              # PlannerEvent
    group_event: GroupEvent | None
    weather: str
    weather_lines: list = field(default_factory=list)
    problem: str = ""                          # причина unavailable
    venue_key: str = ""
    place_label: str = ""


def _venue_key(event, events_by_code) -> str:
    if event.venue:
        return event.venue
    return events_by_code.get(event.event_type, {}).get("venue", "unknown")


VENUE_REQUIRED_MESSAGE = ("Місце події не вказано, а для цієї ситуації типового місця немає. Відкрийте подію й "
                          "оберіть місце: у приміщенні без дороги, з дорогою надворі або надворі.")


def venue_missing(event, events_by_code) -> bool:
    return _venue_key(event, events_by_code) not in ("indoor", "indoor_commute", "outdoor")


def needs_weather(venue_key: str) -> bool:
    return venue_key in ("outdoor", "indoor_commute")


def label_of(event, events_by_code) -> str:
    kind = events_by_code.get(event.event_type, {}).get("label", event.event_type)
    return f"{event.title} ({kind.lower()}, {event.time_label})"


def build(event, profile, events_by_code, *, forecast=None) -> EventContext:
    """Умови події: місце, ручна температура, потреба в погоді, прогноз.
    forecast - функція outfits.weather.forecast."""
    from outfits.services.precipitation import PrecipitationInfo
    from outfits.weather import WeatherError
    if forecast is None:
        from outfits.weather import forecast
    venue_key = _venue_key(event, events_by_code)
    venue = event.venue if event.venue in VENUE_CHOICES else None
    label = label_of(event, events_by_code)
    if event.place_lat is not None and event.place_lon is not None:
        lat, lon, place = float(event.place_lat), float(event.place_lon), event.place_name
    elif profile.base_lat is not None and profile.base_lon is not None:
        lat, lon, place = float(profile.base_lat), float(profile.base_lon), profile.base_location_name
    else:
        lat = lon = None
        place = ""

    def request(t_min=None, t_max=None, precipitation=None):
        return RecommendationRequest(event.event_type, event.day, t_min, t_max, event.formality, venue, precipitation)

    out = EventContext(event, None, WEATHER_UNAVAILABLE, venue_key=venue_key, place_label=place)
    if venue_missing(event, events_by_code):
        out.problem = VENUE_REQUIRED_MESSAGE
        return out
    if event.t_min is not None and event.t_max is not None:
        out.weather = WEATHER_MANUAL
        lo, hi = float(event.t_min), float(event.t_max)
        out.weather_lines = [f"Температура вручну: {lo:g}…{hi:g} °C.",
                             "Опади не враховано: для ручної температури вони невідомі."]
        out.group_event = GroupEvent(request(lo, hi, None), label)
        return out
    if not needs_weather(venue_key):
        out.weather = WEATHER_NOT_NEEDED
        out.weather_lines = ["Погода не впливає на підбір: подія в приміщенні без дороги."]
        out.group_event = GroupEvent(request(), label)
        return out
    if lat is None:
        out.problem = ("Немає міста: укажіть місто події або базову локацію в параметрах профілю, "
                       "або введіть температуру вручну.")
        return out
    try:
        fc = forecast(lat, lon, event.day, event.start_time, event.end_time)
    except WeatherError as exc:
        out.problem = exc.user_message
        return out
    precipitation = PrecipitationInfo(fc.rain_mm, fc.snowfall_cm, fc.precipitation_probability_max)
    out.weather = WEATHER_OK
    out.weather_lines = [f"Прогноз{(' для ' + place) if place else ''}, {fc.interval_start:%H:%M}–"
                         f"{fc.interval_end:%H:%M}: {fc.t_min:g}…{fc.t_max:g} °C."]
    if fc.rain_mm is None and fc.snowfall_cm is None:
        out.weather_lines.append("Опади не враховано: дані про опади зараз недоступні.")
    out.group_event = GroupEvent(request(fc.t_min, fc.t_max, precipitation), label)
    return out
