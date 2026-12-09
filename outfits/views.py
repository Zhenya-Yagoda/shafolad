"""Сторінка «Підбір образів» і службові запити погоди.

Представлення лише перевіряє форму й готує дані для показу; підбір виконує services/recommendation.run. Усі
представлення доступні лише користувачу з профілем (profile_required) і працюють з даними його профілю. Дані, які
приходять від браузера (місто, координати, ознака прогнозу), сервер повторно перевіряє, а опади бере лише з власного
запиту прогнозу.
"""
from django.shortcuts import render

from accounts.permissions import profile_required
from wardrobe.models import Item

from .forms import FORMALITY_LABELS, RecommendationForm
from .services.recommendation import VENUE_LABELS, RecommendationRequest, excluded_lines, run, strategy_columns


@profile_required
def recommendations(request):
    """Форма умов підбору й результат: дві стратегії, підсумок умов, підписані дані карток для оцінювання."""
    submitted = "event" in request.GET
    form = RecommendationForm(request.GET if submitted else None)
    result = None
    summary = {}
    if submitted and form.is_valid():
        data = form.cleaned_data
        req = RecommendationRequest(event=data["event"], day=data["day"], t_min=data["t_min"], t_max=data["t_max"],
                                    formality=data["formality"], venue=data["venue"] or None,
                                    precipitation=_forecast_precipitation(request.GET, data))
        result = _journaled_run(request, req)
        if result.error and result.technical:
            # Технічні подробиці помилки - у журнал сервера, а не на сторінку користувача.
            import logging
            logging.getLogger(__name__).warning("Підбір образів: %s", "; ".join(result.technical))
        event = form.selected_event()
        temps = None
        if data["t_min"] is not None or data["t_max"] is not None:
            lo = data["t_min"] if data["t_min"] is not None else data["t_max"]
            hi = data["t_max"] if data["t_max"] is not None else data["t_min"]
            temps = f"{lo:g} °C" if lo == hi else f"{lo:g}...{hi:g} °C"
        summary = {
            "event": event["label"] if event else "",
            "day": data["day"],
            "temps": temps,
            "single_temp": (data["t_min"] is None) != (data["t_max"] is None),
            "venue": VENUE_LABELS.get(result.venue_key or "", ""),
            "formality": FORMALITY_LABELS.get(result.formality, ""),
        }
    columns = strategy_columns(result) if result is not None and not result.error else None
    if submitted and form.is_valid() and result is not None and result.outfits:
        _attach_ratings(request.profile, result, form.cleaned_data)
    total = Item.objects.filter(profile=request.profile).count()
    profile = request.profile
    # Координати передаються готовим рядком із крапкою: з LANGUAGE_CODE="uk" шаблон вивів би число з комою.
    weather_home = {"name": profile.base_location_name,
                    "lat": f"{float(profile.base_lat):.5f}" if profile.base_lat is not None else None,
                    "lon": f"{float(profile.base_lon):.5f}" if profile.base_lon is not None else None}
    return render(request, "outfits/recommendations.html", {
        "form": form, "result": result, "summary": summary, "columns": columns,
        "excluded_lines": excluded_lines(result) if result is not None else [], "submitted": submitted, "total_count": total,
        "weather_home": weather_home, "weather_state": _weather_state(request.GET),
    })


def _journaled_run(request, req):
    """Один фактичний виклик recommendation.run() = одна подія журналу outfits_run.

    Кожен GET із коректною формою справді виконує підбір (зокрема після оновлення сторінки), тому кожен такий
    виклик реєструється. Межі часу - сам виклик run(): правила, гардероб, модель C, ранжування, включно з першим
    завантаженням модуля підбору, якщо воно відбулося саме тут; без прогнозу погоди (отримано раніше), позначок
    оцінок і рендерингу сторінки. requested - TOP_N (кількість образів, яку формує run), returned - кількість
    сформованих образів; для помилки (result.error або виняток) returned порожній: образи не сформовано.
    """
    import time

    from administration import journal
    from administration.models import OUTFITS_RUN, ERROR
    from .services.recommendation import TOP_N
    started = time.perf_counter()
    try:
        result = run(request.profile, req)
    except Exception:
        journal.record(request.user, OUTFITS_RUN, outcome=ERROR, requested=TOP_N, duration_ms=journal.elapsed_ms(started))
        raise
    duration = journal.elapsed_ms(started)
    failed = bool(result.error)
    returned = None if failed else len(result.outfits)
    # Знімок умов запуску - після вимірювання тривалості (у duration_ms не входить); помилка знімка - details = None.
    from .services.context_snapshot import safe_build
    details = None if failed else safe_build(result)
    journal.record(request.user, OUTFITS_RUN, outcome=journal.run_outcome(returned, failed), requested=TOP_N,
                   returned=returned, duration_ms=duration, details=details)
    return result


def _weather_state(params):
    """Місто, час і ознака автоматичного прогнозу з попереднього підбору (лише для повторного показу у формі).

    Значення з прихованих полів w_* перевіряються: некоректні координати чи час відкидаються.
    """
    import re
    state = {"label": params.get("w_label", "")[:200], "lat": "", "lon": "", "start": "", "end": "", "auto": ""}
    try:
        lat, lon = float(params.get("w_lat", "")), float(params.get("w_lon", ""))
        if -90 <= lat <= 90 and -180 <= lon <= 180 and state["label"]:
            state["lat"], state["lon"] = f"{lat:.4f}", f"{lon:.4f}"
    except ValueError:
        state["label"] = ""
    for key in ("start", "end"):
        value = params.get(f"w_{key}", "")
        state[key] = value if re.fullmatch(r"\d{2}:\d{2}", value or "") else ""
    state["auto"] = params.get("w_auto", "")[:200] if state["lat"] else ""
    return state


def _attach_ratings(profile, result, data):
    """Кожній картці - підписані дані для оцінювання й наявна оцінка того самого образу в тих самих умовах
    та стратегії (за ключем ідентичності). Вплив оцінок на порядок - у recommendation.run (feedback.py).
    """
    from .models import OutfitRating
    from .ratings import card_payload, identity_key, sign
    lo, hi = data["t_min"], data["t_max"]
    if lo is not None and hi is None:
        hi = lo
    if hi is not None and lo is None:
        lo = hi
    keys = {}
    for outfit in result.outfits:
        payload = card_payload(profile, outfit, day=data["day"], event=data["event"], venue_key=result.venue_key,
                               formality=result.formality, t_min=lo, t_max=hi, rain=result.rain, snow=result.snow)
        outfit.rating_token = sign(payload)
        outfit.rating_key = identity_key(payload)
        outfit.has_temperature = lo is not None
        keys[outfit.rating_key] = outfit
    for rating in OutfitRating.objects.filter(profile=profile, identity_key__in=list(keys)):
        keys[rating.identity_key].rating = rating


def _forecast_precipitation(params, data):
    """Опади з прогнозу - лише якщо температури у формі взято з прогнозу Open-Meteo для того самого міста, дати й
    інтервалу (сервер повторно отримує прогноз, зазвичай із кешу, і звіряє T_min і T_max). Ручна температура чи
    змінені після прогнозу значення - None: опади не враховуються. Клієнтським значенням опадів сервер не довіряє.
    Якщо прогноз зараз недоступний, повертається PrecipitationInfo без даних: на підбір це не впливає.
    """
    from .services.precipitation import PrecipitationInfo
    from .weather import WeatherError, forecast
    if not params.get("w_auto") or data.get("t_min") is None or data.get("t_max") is None:
        return None
    try:
        lat, lon = float(params.get("w_lat", "")), float(params.get("w_lon", ""))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        start, end = _parse_time(params.get("w_start")), _parse_time(params.get("w_end"))
    except (TypeError, ValueError):
        return None
    if bool(start) != bool(end):
        return None
    try:
        fc = forecast(lat, lon, data["day"], start, end)
    except WeatherError:
        return PrecipitationInfo()                         # прогноз зараз недоступний: опади не враховуються
    if abs(fc.t_min - data["t_min"]) > 0.05 or abs(fc.t_max - data["t_max"]) > 0.05:
        return None                                        # температуру змінено вручну
    return PrecipitationInfo(fc.rain_mm, fc.snowfall_cm, fc.precipitation_probability_max)


# ---------------------------------------------------------------- погода (Open-Meteo)

def _parse_time(value):
    """Час «ГГ:ХХ» або None для порожнього значення; некоректне значення - ValueError."""
    from datetime import time
    if not value:
        return None
    try:
        hh, mm = value.split(":")[:2]
        return time(int(hh), int(mm))
    except (ValueError, TypeError):
        raise ValueError("Некоректний час.")


@profile_required
def weather_geocode(request):
    """JSON із варіантами міста для автодоповнення; перший варіант без участі користувача не обирається."""
    from django.http import JsonResponse
    from .weather import WeatherError, geocode
    try:
        places = geocode(request.GET.get("q", ""))
    except WeatherError as exc:
        return JsonResponse({"ok": False, "message": exc.user_message})
    return JsonResponse({"ok": True, "results": [
        {"id": p.id, "label": p.label, "name": p.name, "lat": round(p.latitude, 4), "lon": round(p.longitude, 4)}
        for p in places]})


@profile_required
def weather_forecast(request):
    """JSON із T_min і T_max для полів форми, суми й імовірністю опадів. Профіль не змінюється.

    Помилки вхідних даних і сервісу погоди повертаються як {"ok": false, "message": ...} з текстом для користувача.
    """
    from datetime import date
    from django.http import JsonResponse
    from .weather import ATTRIBUTION, ATTRIBUTION_URL, WeatherError, forecast
    try:
        lat, lon = float(request.GET["lat"]), float(request.GET["lon"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError
        day = date.fromisoformat(request.GET["day"])
        start, end = _parse_time(request.GET.get("start")), _parse_time(request.GET.get("end"))
    except (KeyError, ValueError):
        return JsonResponse({"ok": False, "message": "Оберіть місто й дату, а час вкажіть у форматі ГГ:ХХ."})
    if bool(start) != bool(end):
        return JsonResponse({"ok": False, "message": "Вкажіть і час початку, і час завершення або залиште обидва поля "
                                                     "порожніми (тоді діє інтервал 08:00–20:00)."})
    try:
        fc = forecast(lat, lon, day, start, end)
    except WeatherError as exc:
        return JsonResponse({"ok": False, "message": exc.user_message})
    interval = f"{fc.interval_start:%H:%M}–{fc.interval_end:%H:%M}"
    if fc.interval_end.date() != fc.interval_start.date():
        interval = f"{fc.interval_start:%d.%m %H:%M}–{fc.interval_end:%d.%m %H:%M}"
    return JsonResponse({
        "ok": True, "t_min": fc.t_min, "t_max": fc.t_max, "interval": interval, "with_margin": fc.with_margin,
        "precipitation_probability_max": fc.precipitation_probability_max, "timezone": fc.timezone,
        "rain_mm": fc.rain_mm, "snowfall_cm": fc.snowfall_cm,
        "attribution": ATTRIBUTION, "attribution_url": ATTRIBUTION_URL,
    })
