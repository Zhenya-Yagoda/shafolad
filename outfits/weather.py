"""Погода для підбору образів: пошук міста й прогноз через Open-Meteo (Geocoding API і Forecast API).

Для некомерційного використання API-ключ не потрібен. Сервіс готує T_min і T_max для форми та суми опадів
для м'якого пріоритету ранжування; самі правила за умовами використання одягу він не змінює.
- Пошук міста повертає список варіантів (назва, область, країна, координати); перший варіант не вибирається
  без участі користувача.
- Прогноз містить погодинну температуру, ймовірність опадів і суми опадів. Мітки часу (unixtime) перетворюються
  в місцевий час за часовим поясом міста, тому перехід на літній час обробляється правильно.
- T_min і T_max обчислює context_rules.temperature_window(): без часу події - за запасним інтервалом
  08:00-20:00, з часом - за інтервалом події із запасом (event_margin_hours).
- Якщо прогноз покриває вибраний інтервал не повністю, температури не заповнюються.
- Відповіді кешуються стандартним кешем Django (у поточній конфігурації - у пам'яті процесу сервера).
Дані: Open-Meteo.com, ліцензія CC BY 4.0 (посилання показується в інтерфейсі).
"""
from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from django.core.cache import cache
from django.utils import timezone as dj_timezone

GEOCODING_URL = os.environ.get("OPEN_METEO_GEOCODING_URL", "https://geocoding-api.open-meteo.com/v1/search")
FORECAST_URL = os.environ.get("OPEN_METEO_FORECAST_URL", "https://api.open-meteo.com/v1/forecast")
API_KEY = os.environ.get("OPEN_METEO_API_KEY", "")          # не потрібен для некомерційного API
FORECAST_DAYS_MAX = int(os.environ.get("OPEN_METEO_FORECAST_DAYS", "16"))
# Тайм-аут HTTP-запиту і час зберігання в кеші, с: прогноз - 30 хв, результати пошуку міста - 24 год.
TIMEOUT_SECONDS = 8
FORECAST_TTL = 30 * 60
GEOCODE_TTL = 24 * 60 * 60
ATTRIBUTION = "Дані про погоду: Open-Meteo.com"
ATTRIBUTION_URL = "https://open-meteo.com/"


class WeatherError(Exception):
    """Помилка отримання погоди; user_message - зрозумілий користувачу текст."""

    def __init__(self, message: str):
        super().__init__(message)
        self.user_message = message


def _get_json(url: str, params: dict) -> dict:
    """HTTP GET із тайм-аутом і одним повтором при збої мережі чи помилці сервера (5xx)."""
    if API_KEY:
        params = {**params, "apikey": API_KEY}
    full = url + "?" + urllib.parse.urlencode(params)
    last = None
    for _ in range(2):
        try:
            req = urllib.request.Request(full, headers={"User-Agent": "ShafoLad-prototype/1.0"})
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise WeatherError("Сервіс погоди відхилив запит. Введіть температуру вручну.")
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last = exc
    raise WeatherError("Сервіс погоди зараз недоступний. Введіть температуру вручну.") from last


# ---------------------------------------------------------------- геокодування

# Населені пункти цих країн не пропонуються в пошуку (фільтр на сервері, для «Параметрів» і «Образів»).
EXCLUDED_COUNTRY_CODES = {"RU"}
EXCLUDED_COUNTRY_NAMES = {"росія", "российская федерация", "россия", "russia", "russian federation"}


def _excluded(result: dict) -> bool:
    """Чи належить результат пошуку до країни, виключеної з пошуку."""
    code = (result.get("country_code") or "").upper()
    return code in EXCLUDED_COUNTRY_CODES or (result.get("country") or "").strip().lower() in EXCLUDED_COUNTRY_NAMES


@dataclass
class Place:
    """Варіант пошуку міста: підпис для списку, назва, координати й часовий пояс."""
    label: str
    name: str
    latitude: float
    longitude: float
    timezone: str
    id: int | None = None


def geocode(query: str) -> list[Place]:
    """Варіанти міст за назвою (до 10, назви українською); результати пошуку кешуються.

    Якщо назву не вказано або нічого не знайдено, виникає WeatherError.
    """
    query = (query or "").strip()
    if not query:
        raise WeatherError("Вкажіть місто.")
    key = "om-geo:" + query.lower()
    places = cache.get(key)
    if places is None:
        data = _get_json(GEOCODING_URL, {"name": query, "count": 10, "language": "uk", "format": "json"})
        places = []
        for r in data.get("results") or []:
            if _excluded(r):
                continue
            try:
                parts = [r["name"]] + [p for p in (r.get("admin1"), r.get("country")) if p]
                places.append(Place(", ".join(parts), r["name"], float(r["latitude"]), float(r["longitude"]),
                                    r.get("timezone") or "", r.get("id")))
            except (KeyError, TypeError, ValueError):
                continue
        cache.set(key, places, GEOCODE_TTL)
    if not places:
        raise WeatherError(f"Місто «{query}» не знайдено. Перевірте назву або введіть температуру вручну.")
    return places


# ---------------------------------------------------------------- прогноз

@dataclass
class Forecast:
    """Температури й опади за вікном використання одягу; with_margin - чи взято інтервал події із запасом."""
    t_min: float
    t_max: float
    interval_start: datetime
    interval_end: datetime
    with_margin: bool
    precipitation_probability_max: int | None
    timezone: str
    rain_mm: float | None = None            # дощ (rain + showers), мм за інтервал; None - даних немає
    snowfall_cm: float | None = None        # снігопад, см за інтервал; None - даних немає


# Погодинні поля опадів Open-Meteo: rain і showers - мм, snowfall - см; кожне значення - сума за попередню годину.
PRECIP_FIELDS = {"rain": "mm", "showers": "mm", "snowfall": "cm"}


def precipitation_sums(data: dict, rows, lo: datetime, hi: datetime,
                       tz_name: str = "") -> tuple[float | None, float | None]:
    """Суми дощу (мм) і снігопаду (см) за інтервал [lo, hi].

    Значення з міткою t - сума за годину (t - 1 год, t], тому потрібні мітки, чия година перетинається з інтервалом:
    lo < t і t - 1 год < hi. Дані про тип опадів недоступні (None; опади цього типу не враховуються), якщо:
    поля немає; у hourly_units немає одиниць поля або вони не ті, що очікуються (мм, см); у відповіді бракує хоча б
    однієї потрібної погодинної мітки (години, якої не існує в місцевому часі через перехід на літній час, не
    вимагаються); хоча б одне потрібне значення відсутнє, не число або від'ємне.
    """
    hourly = data.get("hourly") or {}
    units = data.get("hourly_units") or {}
    times = [t for t, _, _ in rows]
    stamps = [k for k, t in enumerate(times) if lo < t and t - timedelta(hours=1) < hi]
    # Повнота міток: кожна ціла година h, для якої lo < h < hi + 1 год, має бути у відповіді.
    present = set(times)
    h = lo.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    complete = True
    while h < hi + timedelta(hours=1):
        if h not in present and _exists_locally(h, tz_name):
            complete = False
            break
        h += timedelta(hours=1)

    def total(name):
        values = hourly.get(name)
        if not complete or values is None or len(values) != len(times) or not stamps:
            return None
        if units.get(name) != PRECIP_FIELDS[name]:       # одиниці мають бути явно вказані й очікувані
            return None
        picked = [values[k] for k in stamps]
        for v in picked:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or v < 0:
                return None
        return round(float(sum(picked)), 2)

    rain = total("rain")
    showers_given = any(v is not None for v in (hourly.get("showers") or []))
    if rain is not None and showers_given:            # зливи - теж рідкі опади; модель може їх не надавати (усі null)
        showers = total("showers")
        rain = None if showers is None else round(rain + showers, 2)
    return rain, total("snowfall")


def _local_hourly(data: dict) -> tuple[list[tuple[datetime, float | None, float | None]], str]:
    """Погодинні значення в місцевому часі (наївні datetime) за часовим поясом міста."""
    hourly = data.get("hourly") or {}
    times, temps = hourly.get("time"), hourly.get("temperature_2m")
    if not times or not temps or len(times) != len(temps):
        raise WeatherError("Сервіс погоди повернув неповні дані. Введіть температуру вручну.")
    probs = hourly.get("precipitation_probability") or [None] * len(times)
    tz_name = data.get("timezone") or ""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
        to_local = lambda ts: datetime.fromtimestamp(ts, tz).replace(tzinfo=None)   # noqa: E731
    except Exception:  # noqa: BLE001  - без бази часових поясів: фіксований зсув із відповіді
        offset = timedelta(seconds=int(data.get("utc_offset_seconds") or 0))
        to_local = lambda ts: datetime.utcfromtimestamp(ts) + offset                 # noqa: E731
    rows = [(to_local(int(t)), v, p) for t, v, p in zip(times, temps, probs)]
    return rows, tz_name


def _exists_locally(moment: datetime, tz_name: str) -> bool:
    """Чи існує місцевий час (у день переходу на літній час година 03:00 у Києві не існує)."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        return True
    aware = moment.replace(tzinfo=tz)
    return aware.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) == moment


def _covered(rows, lo: datetime, hi: datetime, tz_name: str = "") -> bool:
    """Чи є значення для кожної цілої години інтервалу (а для короткого - сусідні точки).

    Години, яких не існує в місцевому часі (перехід на літній час), не вимагаються.
    """
    have = {t for t, v, _ in rows if v is not None}
    first = lo.replace(minute=0, second=0, microsecond=0)
    if first < lo:
        first += timedelta(hours=1)
    hours = []
    h = first
    while h <= hi:
        if _exists_locally(h, tz_name):
            hours.append(h)
        h += timedelta(hours=1)
    if not hours:
        return any(t <= lo for t in have) and any(t >= hi for t in have)
    return all(h in have for h in hours)


def forecast(latitude: float, longitude: float, day: date, start: time | None = None, end: time | None = None,
             today: date | None = None) -> Forecast:
    """Прогноз для дати й, за потреби, часу події: T_min, T_max, ймовірність і суми опадів.

    Прогноз запитується лише для дат від сьогодні до межі FORECAST_DAYS_MAX днів; інтервал може переходити через
    північ. Недоступний сервіс, неповні дані чи непокритий інтервал повідомляються через WeatherError.
    """
    from .engine import context_rules as cr
    from .services.engine import get_rules
    today = today or dj_timezone.localdate()
    if day < today:
        raise WeatherError("Для минулих дат прогноз не запитується. Введіть температуру вручну.")
    last_day = today + timedelta(days=FORECAST_DAYS_MAX - 1)
    span_end = day + timedelta(days=1)                        # інтервал може переходити через північ
    if day > last_day:
        raise WeatherError(f"Прогноз доступний лише до {last_day:%d.%m.%Y}. Введіть температуру вручну.")
    params = {"latitude": f"{latitude:.4f}", "longitude": f"{longitude:.4f}",
              "hourly": "temperature_2m,precipitation_probability,rain,showers,snowfall",
              "precipitation_unit": "mm", "timezone": "auto", "timeformat": "unixtime",
              "start_date": day.isoformat(),
              "end_date": min(span_end, last_day).isoformat()}
    key = "om-fc:" + "|".join(f"{k}={v}" for k, v in sorted(params.items()))
    data = cache.get(key)
    from_cache = data is not None
    if data is None:
        data = _get_json(FORECAST_URL, params)
        if data.get("error"):
            raise WeatherError("Сервіс погоди повернув помилку. Введіть температуру вручну.")
    rows, tz_name = _local_hourly(data)                       # перевірка структури відповіді
    # Кешується лише відповідь без пропущених значень температури. Покриття конкретного інтервалу перевіряється
    # окремо при кожному запиті (і для кешованих даних), тож неповні дані ніколи не заповнюють температури.
    if not from_cache and all(v is not None for _, v, _ in rows):
        cache.set(key, data, FORECAST_TTL)
    cfg = get_rules().cfg
    start_dt = datetime.combine(day, start) if start else None
    end_dt = datetime.combine(day, end) if (start and end) else None
    hourly = [(t, float(v)) for t, v, _ in rows if v is not None and not (isinstance(v, float) and math.isnan(v))]
    win = cr.temperature_window(hourly, day, cfg, start_dt, end_dt)
    if win.t_low is None or not _covered(rows, win.start, win.end, tz_name):
        raise WeatherError("Прогноз не покриває весь вибраний інтервал. Введіть температуру вручну.")
    probs = [p for t, v, p in rows if win.start <= t <= win.end and p is not None]
    rain_mm, snowfall_cm = precipitation_sums(data, rows, win.start, win.end, tz_name)
    return Forecast(round(win.t_low, 1), round(win.t_high, 1), win.start, win.end, win.source == "event",
                    max(probs) if probs else None, tz_name, rain_mm, snowfall_cm)
