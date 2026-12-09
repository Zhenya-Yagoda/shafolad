"""Календарне планування: керування подіями, перегляд періоду, підбір та підтвердження образів.

Доступ: лише для користувачів із профілем та лише до власних подій і планів.
Зміни виконуються через POST із CSRF-захистом. Адреса повернення next обмежена поточним хостом.

Підбір запускається за явною дією користувача (run=1, refine або replace). Параметр run видаляється
з історії браузера, щоб повернення й оновлення сторінки не запускали повторний підбір.
Для кількох днів результати завантажуються окремими фрагментами. Підтверджені слоти пропускаються,
крім явного запиту на заміну. Виклики run_group реєструються в журналі подій (calendar_run).

Підтвердження: вибрані токени надсилаються одним POST на plan_confirm, оброблення виконує
services.plans. Картки оновлюються через fetch, без JavaScript використовується POST -> redirect -> GET.
Записи фактичного використання одягу створюються окремо через форму outfits:wear_create.

Кешування: сторінки використовують no-cache, private, фрагменти та стан - no-store.
Після відновлення сторінки з кешу браузера запитується лише стан підтверджень (plan_status).
Актуальність підтверджених образів перевіряється за даними БД, поглиблена перевірка погоди та правил
виконується лише за явною дією користувача (POST).
"""
from datetime import date, timedelta

from django.contrib import messages
from django.db.models import Prefetch
from django.http import Http404, JsonResponse
from django.template.loader import render_to_string
from django.utils.cache import patch_cache_control
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.permissions import profile_required
from administration import journal

from .forms import PERIOD_MAX_DAYS, PeriodForm, PlannerEventForm, period_dates
from .models import PlannedOutfit, PlannedOutfitItem, PlannerEvent

FORECAST_DAYS = 16          # як outfits.weather.FORECAST_DAYS_MAX


def _back(request, fallback):
    """next з POST або GET, якщо він веде на цей хост; інакше fallback."""
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=False):
        return nxt
    return fallback


def _add_more_url(request, day) -> str:
    """Нова форма на той самий день; безпечне next зберігається."""
    from urllib.parse import urlencode
    params = {"day": day.isoformat()}
    nxt = _back(request, "")
    if nxt:
        params["next"] = nxt
    return reverse("planner:calendar_event_new") + "?" + urlencode(params)


def _parse_day(value) -> date:
    """Дата з адреси (YYYY-MM-DD); некоректна - 404."""
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Http404("Некоректна дата.")


def _labels():
    from outfits.services.recommendation import event_options
    return {e["code"]: e["label"] for e in event_options()}


@profile_required
def period(request):
    """Календар на 7 або 14 днів: події, підтверджені образи (стан лише з БД) і позначка днів у межах прогнозу."""
    form = PeriodForm(request.GET or None)
    start, days = form.period()
    dates = period_dates(start, days)
    events = PlannerEvent.objects.filter(profile=request.profile, day__gte=dates[0], day__lte=dates[-1])
    labels = _labels()
    today = timezone.localdate()
    last_forecast = today + timedelta(days=FORECAST_DAYS - 1)
    by_day = {d: [] for d in dates}
    from .services.context import venue_missing
    from outfits.services.recommendation import event_options
    by_code = {x["code"]: x for x in event_options()}
    for e in events:
        e.type_label = labels.get(e.event_type, e.event_type)
        e.needs_venue = e.included and venue_missing(e, by_code)
        by_day[e.day].append(e)
    plans_by_day = {d: [] for d in dates}
    for v in _plan_views(request.profile, list(events), _plans(request.profile, day__gte=dates[0], day__lte=dates[-1]),
                         deep=False):
        plans_by_day[v.plan.day].append(v)       # deep=False: без запитів погоди
    for d, views in plans_by_day.items():
        # «Основний образ», якщо того дня є окремий образ: збережений або подія, позначена «Окремий образ»
        has_separate = (any(v.plan.separate for v in views)
                        or any(e.included and e.separate_outfit for e in by_day[d]))
        for v in views:
            _label_plan(v, has_separate)
    rows = [{"day": d, "events": by_day[d], "plans": plans_by_day[d], "in_forecast": today <= d <= last_forecast}
            for d in dates]
    return _fresh(render(request, "planner/period.html", {
        "rows": rows, "start": start, "end": dates[-1], "days": days, "prev": start - timedelta(days=days),
        "next_start": start + timedelta(days=days), "today": today, "period_max": PERIOD_MAX_DAYS,
        "has_location": request.profile.base_lat is not None,
        "last_plan_url": request.session.get(LAST_PLAN_KEY, ""), "confirm_result": _pop_result(request),
    }))


def _label_plan(pv, day_has_separate):
    """Формує короткий підпис підтвердженого образу за знімками PlannedOutfitEvent.
    Використовує попередньо завантажені дані без додаткових запитів до БД.

    Тип підпису залежить від слота та наявності окремих образів або відповідних позначок подій.
    Для однієї події відображаються назва й час, для двох - обидві назви,
    для більшої кількості - дві назви та «та ще N». Повний перелік доступний у pv.events_full.
    """
    pv.kind_label = ("Окремий образ" if pv.plan.separate
                     else "Основний образ" if day_has_separate else "Образ дня")
    events = [(title or "подія", time) for title, time in pv.events]
    names = [f"«{title}»" for title, _ in events]
    if len(events) == 1:
        pv.events_short = f"{names[0]}, {events[0][1]}"
    elif len(events) == 2:
        pv.events_short = f"{names[0]} і {names[1]}"
    elif events:
        pv.events_short = f"{names[0]}, {names[1]} та ще {len(events) - 2}"
    else:
        pv.events_short = ""
    pv.events_full = ", ".join(f"«{title}» ({time})" for title, time in events)


@profile_required
def event_create(request):
    """Створення події: day задає початкову дату, add_more відкриває нову форму на той самий день."""
    initial = {}
    if request.GET.get("day"):
        try:
            initial["day"] = date.fromisoformat(request.GET["day"])
        except ValueError:
            pass
    form = PlannerEventForm(request.POST or None, profile=request.profile, initial=initial)
    if request.method == "POST" and form.is_valid():
        event = form.save(commit=False)
        event.profile = request.profile
        event.save()
        messages.success(request, "Подію додано.")
        if request.POST.get("add_more"):
            return redirect(_add_more_url(request, event.day))
        return redirect(_back(request, reverse("planner:calendar_period") + f"?start={event.day:%Y-%m-%d}"))
    return render(request, "planner/event_form.html", {"form": form, "event": None, "events_json": form.events,
                                                        "next": _back(request, "")})


@profile_required
def event_edit(request, pk):
    event = get_object_or_404(PlannerEvent, pk=pk, profile=request.profile)
    form = PlannerEventForm(request.POST or None, instance=event, profile=request.profile)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Подію змінено.")
        if request.POST.get("add_more"):
            return redirect(_add_more_url(request, event.day))
        return redirect(_back(request, reverse("planner:calendar_period") + f"?start={event.day:%Y-%m-%d}"))
    return render(request, "planner/event_form.html", {"form": form, "event": event, "events_json": form.events,
                                                        "next": _back(request, "")})


@profile_required
def event_delete(request, pk):
    """GET - підтвердження з переліком підтверджених образів, до яких входить подія; POST - видалення.
    Підтверджені образи лишаються зі знімком події (посилання стає порожнім)."""
    event = get_object_or_404(PlannerEvent, pk=pk, profile=request.profile)
    if request.method == "POST":
        day = event.day
        event.delete()
        messages.success(request, "Подію видалено.")
        return redirect(_back(request, reverse("planner:calendar_period") + f"?start={day:%Y-%m-%d}"))
    planned = PlannedOutfit.objects.filter(profile=request.profile, event_links__event=event).distinct()
    return render(request, "planner/event_delete.html", {"event": event, "next": _back(request, ""),
                                                         "planned": list(planned)})


@require_POST
@profile_required
def event_toggle(request, pk):
    """Перемикає included або separate_outfit; інше поле - 404."""
    event = get_object_or_404(PlannerEvent, pk=pk, profile=request.profile)
    field = request.POST.get("field")
    if field not in ("included", "separate_outfit"):
        raise Http404("Невідоме поле.")
    setattr(event, field, not getattr(event, field))
    event.save(update_fields=[field, "updated_at"])
    return redirect(_back(request, reverse("planner:calendar_period") + f"?start={event.day:%Y-%m-%d}"))


# ---------------------------------------------------------------- план дня
def _preferences(request, groups_keys):
    """Побажання з параметрів сторінки: pref_item_<ключ> (pk речі) або pref_base_<ключ> (dress / separates)."""
    from outfits.services.day_outfits import BASE_DRESS, BASE_SEPARATES, Preference
    prefs, values = {}, {}
    for key in groups_keys:
        item, base = request.GET.get(f"pref_item_{key}", ""), request.GET.get(f"pref_base_{key}", "")
        values[key] = {"item": item if item.isdigit() else "", "base": base if base in (BASE_DRESS, BASE_SEPARATES) else ""}
        if values[key]["item"]:
            prefs[key] = Preference(item_pk=int(values[key]["item"]))
        elif values[key]["base"]:
            prefs[key] = Preference(base=values[key]["base"])
    return prefs, values


def _board_venue(group):
    """Місце для дошки образу. Перемикач «Для дороги / На місці» (лише для indoor_commute) ховає знімні шари, тож
    для групи з подією надворі дошка показує повний комплект без перемикача (outdoor), навіть якщо є подія з
    дорогою; однорідні групи - як у «Образах на день»."""
    keys = {c.venue_key for c in group.events}
    if "outdoor" in keys:
        return "outdoor"
    return "indoor_commute" if "indoor_commute" in keys else "indoor"


def _plans(profile, **filters):
    """Підтверджені образи користувача з попередньо завантаженим складом та зв'язками з подіями."""
    lines = PlannedOutfitItem.objects.select_related("item__subcategory", "item__color")
    return list(PlannedOutfit.objects.filter(profile=profile, **filters)
                .prefetch_related(Prefetch("lines", queryset=lines), "event_links"))


def _plan_views(profile, events, plans, *, deep=False, forecast=None):
    """Стан кожного плану. deep=True - лише для кнопки «Перевірити актуальність»: погода й правила для сьогодні й
    майбутніх днів (результат зберігається). Інакше - лише БД плюс збережений результат останньої такої перевірки."""
    from .services import plans as plan_service
    if not plans:
        return []
    today = timezone.localdate()
    excluded = plan_service.excluded_subcategories(profile)
    out = []
    for plan in plans:
        if deep and plan.day >= today:
            res = plan_service.check(plan, events, deep=True, forecast=forecast, excluded=excluded)
            plan_service.save_check(plan, res)
        else:
            res = plan_service.effective(plan, plan_service.check(plan, events, deep=False, excluded=excluded))
        out.append(plan_service.plan_view(plan, res))
    return out


def _fresh(response, *, part=False):
    """Сторінки з кнопками підтвердження браузер має перевіряти на сервері при кожному звичайному відкритті
    (no-cache не забороняє відновлення сторінки з кешу «Назад» - тоді скрипт оновлює лише стан). Фрагменти й стан
    (part) не зберігаються зовсім: інакше під час повернення «Назад» браузер підставляє старі картки з кешу."""
    if part:
        patch_cache_control(response, no_store=True, private=True)
    else:
        patch_cache_control(response, no_cache=True, private=True)
    return response


def _form_uid(day, slot) -> str:
    """Ідентифікатор групи у формі вибору образів: день і слот."""
    return f"{day:%Y%m%d}-{slot}"


def _has_personal(profile) -> bool:
    """Чи є персональні дані, які враховує добірка «Для вас» (потік P): улюблені чи небажані кольори, улюблені
    підкатегорії або записи використання - ті самі сигнали, що й personal_signals у outfits.services.recommendation.
    Лише для підпису «З урахуванням уподобань»; на підбір не впливає."""
    from outfits.models import WearRecordItem
    from wardrobe.models import PREF_PREFERRED, PREF_UNPREFERRED, ProfileColor, ProfileSubcategory
    return (ProfileColor.objects.filter(profile=profile, preference__in=[PREF_PREFERRED, PREF_UNPREFERRED]).exists()
            or ProfileSubcategory.objects.filter(profile=profile, preference=PREF_PREFERRED).exists()
            or WearRecordItem.objects.filter(profile=profile).exists())


def _day_context(request, day, run, *, overview=False, replace_slot=None, refine_slot=None, batch_id=None):
    """Формує денний план залежно від режиму підбору.

    overview - режим планування кількох днів із пропуском підтверджених слотів.
    Без run відображаються лише групи подій і стан підтверджень, без запуску моделі C та запиту погоди.
    replace_slot - підбір варіантів для заміни підтвердженого образу.
    refine_slot - повторний підбір непідтвердженої групи з побажаннями (pref_*).
    batch_id - ідентифікатор одного запуску підбору; для заміни та підбору з побажаннями - None.

    Кожен виклик run_group реєструється в журналі подій як calendar_run через
    administration.journal.calendar_runner без зміни правил і результатів підбору.
    """
    from .services import plans as plan_service
    from .services.planning import group_key, plan_day, split_groups
    profile = request.profile
    run_group = journal.calendar_runner(request.user, batch_id)
    today = timezone.localdate()
    events = list(PlannerEvent.objects.filter(profile=profile, day=day))
    labels = _labels()
    for e in events:
        e.type_label = labels.get(e.event_type, e.event_type)
    plan_views = _plan_views(profile, events, _plans(profile, day=day))      # без запитів погоди
    by_slot = {v.plan.slot: v for v in plan_views}
    keys = [group_key(m) for m, _ in split_groups(events)]
    prefs, pref_values = _preferences(request, keys)
    main_ref = by_slot.get("main")
    main_ref = main_ref if main_ref is not None and main_ref.board_ok else None
    if overview:
        if replace_slot is not None:
            skip, only = frozenset(), frozenset({replace_slot})
        elif refine_slot is not None:
            skip, only = frozenset(by_slot), frozenset({refine_slot})   # підтверджене не перераховується
        else:
            skip, only = frozenset(by_slot), (None if run else frozenset())
        plan = plan_day(profile, day, events, preferences=prefs, skip_slots=skip, only_slots=only,
                        main_reference=main_ref, run_group=run_group) if events else None
    elif replace_slot is not None:
        # «Підібрати інший» для підтвердженого образу на сторінці дня: лише цей слот (інші групи - без підбору й
        # погоди, not_run), як фрагмент заміни на сторінці плану.
        plan = plan_day(profile, day, events, preferences=prefs, only_slots=frozenset({replace_slot}),
                        main_reference=main_ref, run_group=run_group) if events else None
    else:
        plan = plan_day(profile, day, events, preferences=prefs, main_reference=main_ref,
                        run_group=run_group) if run and events else None
    can_confirm = day >= today
    if plan is not None:
        for n, g in enumerate(plan.groups, start=1):
            g.number = n
            g.board_venue = _board_venue(g)
            g.uid = f"{day:%Y%m%d}g{n}"
            g.form_uid = _form_uid(day, g.slot)
            g.pref = pref_values.get(g.key, {"item": "", "base": ""})
            g.confirmed = by_slot.get(g.slot)
            if g.result is not None:
                for position, o in enumerate(g.result.outfits, start=1):
                    o.board_id = f"{g.uid}r{o.rank}"
                    o.confirm_token = (plan_service.make_token(profile, day, g, o, position)
                                       if can_confirm and g.result.status == "ok" else "")
                    o.same_as_confirmed = (g.confirmed is not None and
                                           plan_service.outfit_signature(o) == g.confirmed.signature)
    slots = {g.slot for g in plan.groups} if plan is not None else set()
    return {"day": day, "today": today, "events": events, "plan": plan, "run": run, "can_confirm": can_confirm,
            "last_plan_url": request.session.get(LAST_PLAN_KEY, ""), "replace_slot": replace_slot,
            "has_personal": _has_personal(profile) if plan is not None else False,
            "plan_views": plan_views, "orphan_plans": [v for v in plan_views if v.plan.slot not in slots],
            "pref_values": pref_values,
            "pref_items": _preference_items(profile) if plan is not None else []}


def _preference_items(profile):
    """Доступні речі, що беруть участь в образах, - перелік для «Побажання до образу»."""
    from wardrobe.models import STATUS_AVAILABLE, Item
    return (Item.objects.filter(profile=profile, status=STATUS_AVAILABLE, subcategory__category__used_in_outfits=True)
            .select_related("subcategory", "subcategory__category", "color")
            .order_by("subcategory__category__name", "subcategory__name", "pk"))


LAST_PLAN_KEY = "planner_last_plan"              # адреса останньої сторінки «План на вибрані дні» (сесія)
RESULT_KEY = "planner_confirm_result"            # одноразовий підсумок підтвердження після переходу (сесія)


def _pop_result(request):
    return request.session.pop(RESULT_KEY, None)


@profile_required
def day_view(request, day):
    """Сторінка дня: події, підтверджені образи; підбір усіх груп - лише з run=1.

    replace=<слот> (разом із run=1) - «Підібрати інший» для підтвердженого образу без скрипта: підбір лише цього
    слота, інші групи дня не перебудовуються. Слот без підтвердженого образу - звичайна сторінка без підбору.
    """
    d = _parse_day(day)
    run = request.GET.get("run") == "1"
    replace = request.GET.get("replace") or None
    if replace is not None and not PlannedOutfit.objects.filter(profile=request.profile, day=d, slot=replace).exists():
        messages.info(request, "Підтвердженого образу для заміни немає: можливо, його вже скасовано чи замінено.")
        replace, run = None, False
    # Звичайний підбір дня (кнопка «Підібрати образи») - один пакет на запит; заміна слота - без пакета.
    batch = journal.new_batch_id() if run and replace is None else None
    ctx = _day_context(request, d, run=run, replace_slot=replace if run else None, batch_id=batch)
    if ctx["plan_views"] and ctx["can_confirm"] and not ctx["pref_items"]:
        # перелік речей для «Побажання до образу» в панелі заміни підтвердженого образу (скрипт копіює його в панель)
        ctx["pref_items"] = _preference_items(request.profile)
    ctx["confirm_result"] = _pop_result(request)
    return _fresh(render(request, "planner/day.html", ctx))


@profile_required
def day_fragment(request, day):
    """Формує фрагмент денного плану для сторінки кількох днів. Дні завантажуються послідовно.

    run=1 - підбір для непідтверджених груп;
    без run - лише склад груп і стан підтверджень;
    replace - підбір варіантів для заміни образу зазначеного слота;
    refine - повторний підбір зазначеної непідтвердженої групи з побажаннями (pref_base_*, pref_item_*).

    Для replace та refine повертається лише картка відповідної групи. Дані не зберігаються.
    """
    d = _parse_day(day)
    replace = request.GET.get("replace") or None
    if replace is not None and not PlannedOutfit.objects.filter(profile=request.profile, day=d, slot=replace).exists():
        raise Http404("Підтвердженого образу для заміни немає.")
    refine = request.GET.get("refine") or None
    run = request.GET.get("run") == "1"
    # batch - ідентифікатор натискання «Підібрати образи» на сторінці кількох днів
    batch = journal.clean_batch_id(request.GET.get("batch")) if run and replace is None and refine is None else None
    ctx = _day_context(request, d, run=run, overview=True, replace_slot=replace,
                       refine_slot=None if replace is not None else refine, batch_id=batch)
    ctx["fragment"] = True
    target = replace if replace is not None else refine
    if target is not None:
        # Лише одна група: картка (або панель заміни) повертається окремо, інші групи сторінки не змінюються.
        group = next((g for g in (ctx["plan"].groups if ctx["plan"] else []) if g.slot == target), None)
        if group is None:
            return _fresh(render(request, "planner/_replace_unavailable.html", ctx), part=True)
        ctx["g"] = group
        return _fresh(render(request, "planner/_group_card.html", ctx), part=True)
    return _fresh(render(request, "planner/_day_summary.html", ctx), part=True)


@profile_required
def plan_days(request):
    """Кілька вибраних днів: сторінка лише перелічує дні; підбір для кожного дня запитується окремо."""
    days = []
    for value in request.GET.getlist("day"):
        try:
            d = date.fromisoformat(value)
        except ValueError:
            continue
        if d not in days:
            days.append(d)
    days.sort()
    if not days:
        messages.error(request, "Виберіть хоча б один день.")
        return redirect("planner:calendar_period")
    if len(days) > PERIOD_MAX_DAYS:
        messages.error(request, f"За один раз можна вибрати до {PERIOD_MAX_DAYS} днів.")
        return redirect("planner:calendar_period")
    counts = {}
    for e in PlannerEvent.objects.filter(profile=request.profile, day__in=days):
        counts[e.day] = counts.get(e.day, 0) + 1
    from urllib.parse import urlencode
    base = reverse("planner:calendar_plan") + "?" + urlencode([("day", d.isoformat()) for d in days])
    request.session[LAST_PLAN_KEY] = base                 # для «До плану на вибрані дні» на сторінці дня
    run = request.GET.get("run") == "1"
    return _fresh(render(request, "planner/plan.html", {
        # один пакет на одне натискання «Підібрати образи»: той самий batch у адресах усіх днів (журнал подій)
        "days": [{"day": d, "count": counts.get(d, 0)} for d in days], "run": run,
        "batch_id": journal.new_batch_id() if run else "",
        "plan_url": base, "confirm_result": _pop_result(request), "first_day": days[0],
        "pref_items": _preference_items(request.profile)}))     # один перелік на сторінку для панелей побажань


# ---------------------------------------------------------------- підтверджені образи
def _outcome_label(outcome) -> str:
    """Підпис вибору в підсумку підтвердження: дата, вид образу й назви подій."""
    if outcome.day is None:
        return "Образ"
    kind = "основний образ" if outcome.slot == "main" else "окремий образ"
    titles = ""
    if outcome.plan is not None:
        titles = ", ".join(f"«{lk.snapshot.get('title', '')}»" for lk in outcome.plan.event_links.all())
    return f"{outcome.day:%d.%m}, {kind}" + (f" ({titles})" if titles else "")


@require_POST
@profile_required
def plan_confirm(request):
    """Підтвердження вибраних образів: кілька (сторінка плану, pick + choice_<uid>) або один (сторінка дня, token;
    заміна - replace=<номер плану> і replace_ok=1). Спільні серверні перевірки - services.plans.confirm_many.
    fetch -> JSON з результатом кожного вибору й оновленими картками; інакше POST -> redirect -> GET."""
    from .services import plans as plan_service
    tokens = [request.POST.get(f"choice_{uid}", "") for uid in request.POST.getlist("pick")]
    tokens += request.POST.getlist("token")
    replace = request.POST.get("replace", "")
    outcomes = plan_service.confirm_many(request.profile, tokens,
                                         replace_pk=int(replace) if replace.isdigit() else None,
                                         replace_ok=request.POST.get("replace_ok") == "1")
    saved = sum(1 for o in outcomes if o.status in (plan_service.SAVED, plan_service.REPLACED))
    # Подія журналу plan_confirmed - для кожного фактично збереженого плану (власна транзакція confirm уже
    # завершилась): created - новий підтверджений образ, replaced - заміна. «Уже збережено раніше», відхилені й
    # конфліктні вибори подій не створюють, тож повторне надсилання форми хибних подій не дає.
    from administration.models import CREATED, PLAN_CONFIRMED, REPLACED
    for o in outcomes:
        if o.status in (plan_service.SAVED, plan_service.REPLACED):
            journal.record(request.user, PLAN_CONFIRMED,
                           outcome=REPLACED if o.status == plan_service.REPLACED else CREATED)
    failed = sum(1 for o in outcomes if not o.ok)
    summary = f"Збережено: {saved}." + (f" Не збережено: {failed} (причини нижче)." if failed else "")
    rows = []
    day_view_cards = request.POST.get("view") == "day"   # заміна на сторінці дня: картка «Підтверджені образи»
    for o in outcomes:
        html = card_html = ""
        if o.plan is not None:
            views = _plan_views(request.profile, list(PlannerEvent.objects.filter(profile=request.profile, day=o.day)),
                                _plans(request.profile, pk=o.plan.pk))
            if views:
                today = timezone.localdate()
                html = render_to_string("planner/_group_confirmed.html", {
                    "pv": views[0], "day": o.day, "today": today,
                    "uid": _form_uid(o.day, o.slot)}, request=request)
                if day_view_cards:
                    card_html = render_to_string("planner/_plan_card.html", {
                        "pv": views[0], "day": o.day, "today": today, "can_confirm": o.day >= today},
                        request=request)
        rows.append({"day": o.day.isoformat() if o.day else "", "slot": o.slot,
                     "uid": _form_uid(o.day, o.slot) if o.day else "", "status": o.status, "ok": o.ok,
                     "label": _outcome_label(o), "message": o.message, "html": html, "card_html": card_html,
                     "plan": o.plan.pk if o.plan is not None else None})
    if request.headers.get("X-Requested-With") == "fetch":
        return JsonResponse({"summary": summary, "results": rows})
    request.session[RESULT_KEY] = {"summary": summary,
                                   "rows": [{k: r[k] for k in ("label", "message", "ok")} for r in rows]}
    fallback = reverse("planner:calendar_period")
    if len(outcomes) == 1 and outcomes[0].day is not None:
        fallback = reverse("planner:calendar_day", args=[outcomes[0].day.isoformat()])
    return redirect(_back(request, fallback))


@profile_required
def plan_status(request):
    """Стан підтверджень для вибраних днів (JSON, лише БД): без моделі C і без погоди. Для оновлення сторінки,
    відновленої з кешу браузера кнопкою «Назад»."""
    days = []
    for value in request.GET.getlist("day")[:PERIOD_MAX_DAYS]:
        try:
            days.append(date.fromisoformat(value))
        except ValueError:
            continue
    out = {d.isoformat(): {} for d in days}
    if days:
        events = list(PlannerEvent.objects.filter(profile=request.profile, day__in=days))
        today = timezone.localdate()
        for v in _plan_views(request.profile, events, _plans(request.profile, day__in=days)):
            uid = _form_uid(v.plan.day, v.plan.slot)
            out[v.plan.day.isoformat()][v.plan.slot] = {
                "plan": v.plan.pk, "state": v.state,
                "html": render_to_string("planner/_group_confirmed.html",
                                         {"pv": v, "day": v.plan.day, "today": today, "uid": uid}, request=request)}
    return _fresh(JsonResponse({"days": out}), part=True)


@profile_required
def plan_cancel(request, pk):
    """Скасування підтвердженого образу.

    GET - сторінка підтвердження скасування.
    POST - скасування власного плану через services.plans.cancel та перехід за next.
    POST через fetch - відповідь JSON без переходу, щоб зберегти вибір в інших групах.

    Для відповідної групи повертається адреса повторного підбору (refine) без збереження результатів.
    Чужий або вже скасований план - 404 (для fetch - JSON з поясненням).
    """
    from .services import plans as plan_service
    if request.method == "POST" and request.headers.get("X-Requested-With") == "fetch":
        plan = PlannedOutfit.objects.filter(pk=pk, profile=request.profile).only("day", "slot").first()
        gone = JsonResponse({"ok": False, "message": "Цей підтверджений образ не знайдено: можливо, його вже "
                             "скасовано чи замінено. Перевірте стан підтверджень."}, status=404)
        if plan is None:
            return gone
        slot = plan.slot
        try:
            day = plan_service.cancel(request.profile, plan.pk)
        except PlannedOutfit.DoesNotExist:          # скасовано іншим запитом між перевіркою й видаленням
            return gone
        from urllib.parse import urlencode
        return JsonResponse({"ok": True, "day": day.isoformat(), "slot": slot,
                             "message": "Підтвердження образу скасовано. Події й речі не змінено.",
                             "rerun": reverse("planner:calendar_day_fragment", args=[day.isoformat()])
                             + "?" + urlencode({"refine": slot})})
    plan = get_object_or_404(PlannedOutfit, pk=pk, profile=request.profile)
    day_url = reverse("planner:calendar_day", args=[plan.day.isoformat()])
    if request.method == "POST":
        plan_service.cancel(request.profile, plan.pk)
        messages.success(request, "Підтвердження образу скасовано. Події й речі не змінено.")
        return redirect(_back(request, day_url))
    view = plan_service.plan_view(_plans(request.profile, pk=plan.pk)[0], plan_service.CheckResult())
    return render(request, "planner/plan_cancel.html", {"pv": view, "day": plan.day, "next": _back(request, "")})


@require_POST
@profile_required
def plan_check(request, day):
    """Явна поглиблена перевірка актуальності підтверджених образів дня (погода й правила, результат зберігається).
    Для минулого дня нічого не перевіряється."""
    d = _parse_day(day)
    events = list(PlannerEvent.objects.filter(profile=request.profile, day=d))
    _plan_views(request.profile, events, _plans(request.profile, day=d), deep=True)
    if d < timezone.localdate():
        messages.info(request, "Минулий день: актуальність не перевіряється.")
    else:
        messages.success(request, "Актуальність підтверджених образів перевірено за поточним прогнозом. "
                                  "Склад образів не змінено.")
    return redirect(_back(request, reverse("planner:calendar_day", args=[d.isoformat()])))


# ---------------------------------------------------------------- ШІ-візуалізація підтвердженого образу
# Перевикористовується модуль outfit_genai: той самий колаж, текст запиту, ключ кешу, блокування,
# ліміт і таблиця GeneratedOutfitImage. Склад образу береться на сервері з рядків підтвердженого
# плану власника, а не з даних сторінки.
# Ключ кешу - хеш колажу з фото речей і тексту запиту. Тому той самий склад
# (вже візуалізований у «Образах») показує збережене зображення без нового запиту,
# а інший склад має інший ключ і окремий запис.
# До Gemini звертається лише generate і лише після явної згоди у вікні (consent);
# lookup до API не звертається.
def _plan_genai_payload(request):
    from outfit_genai.services import GenaiError
    token = request.POST.get("token", "")
    plan = (PlannedOutfit.objects.filter(pk=int(token), profile=request.profile).prefetch_related("lines").first()
            if token.isdigit() else None)
    if plan is None:
        raise GenaiError("Підтверджений образ не знайдено: можливо, його скасовано чи замінено. Оновіть сторінку.")
    lines = list(plan.lines.all())
    if not lines or any(ln.item_id is None for ln in lines):
        raise GenaiError("Частини речей цього образу вже немає в гардеробі.")
    return {"u": request.profile.pk, "items": [[ln.item_id, ln.role] for ln in lines]}


@require_POST
@profile_required
def plan_genai_lookup(request):
    """Чи є вже зображення складу цього підтвердженого образу (без звернення до API)."""
    from outfit_genai import services, views as genai_views
    genai_views._require_enabled()
    try:
        prep = services.prepare(request.profile, _plan_genai_payload(request))
    except services.GenaiError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse({"ok": True, **genai_views._info(request.profile, services.lookup(request.profile, prep), prep)})


@require_POST
@profile_required
def plan_genai_generate(request):
    """Генерація зображення підтвердженого образу - лише за явною згодою (як у «Образах»)."""
    from outfit_genai import conf, services, views as genai_views
    genai_views._require_enabled()
    try:
        payload = _plan_genai_payload(request)
        prep = services.prepare(request.profile, payload)
        row, created = services.generate(request.profile, payload, consent=request.POST.get("consent") == "1",
                                         confirm_retry=request.POST.get("confirm_retry") == "1", prepared=prep)
    except services.GenaiError as exc:
        genai_views.journal_genai(request, error=exc)           # журнал подій: ті самі правила, що й в «Образах»
        data = {"ok": False, "message": str(exc), "used": services.used_today(request.profile),
                "limit": conf.daily_limit(), "state": exc.state or "none"}
        return JsonResponse(data, status=409 if exc.state else 400)
    genai_views.journal_genai(request, created=created)
    return JsonResponse({"ok": True, "created": created, **genai_views._info(request.profile, row, prep)})
