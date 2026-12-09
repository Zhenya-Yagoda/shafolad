"""Сторінки капсул: формування, збереження, список, перегляд і видалення.

Конструктор (capsule_builder_v3) перевіряє форму, викликає services_v3.form_universal і кладе результат у сесію
як чернетку з токеном; capsule_save записує саме цю чернетку (storage.save_draft) без перерахунку. Усі сторінки
доступні лише користувачеві з профілем, а капсули й речі вибираються тільки з його даних: чужа капсула дає 404.
Капсули старіших форматів (не version = 3) можна лише видалити або сформувати нову капсулу замість них.
"""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import profile_required
from outfits.services.engine import EngineUnavailable

from .models import Capsule
from .services_v3 import CapsuleInputError
from .storage import CapsuleSaveError, get_draft, put_draft, save_draft


@require_POST
@profile_required
def capsule_save(request):
    """Зберігає чернетку з сесії як нову капсулу або замінює нею капсулу власника (mode = replace).

    Разом із капсулою в одній транзакції до неї прив'язуються оцінки цього результату, поставлені до збереження.
    Недоступна чернетка чи помилка збереження - повідомлення й повернення до конструктора.
    """
    draft = get_draft(request.session, request.POST.get("token", ""))
    if draft is None:
        messages.error(request, "Результат формування вже недоступний. Сформуйте капсулу знову.")
        return redirect("capsules:builder")
    replace = None
    if request.POST.get("mode") == "replace":
        replace = get_object_or_404(Capsule, profile=request.profile, pk=request.POST.get("replace_id") or 0)
    from django.db import transaction

    from outfit_genai import capsule_eval

    from .ratings import link_saved
    try:
        # Капсула й зв'язки оцінок цього результату - одна транзакція: або все, або нічого.
        with transaction.atomic():
            capsule = save_draft(request.profile, draft, title=request.POST.get("title", "").strip(),
                                 replace=replace)
            link_saved(request.profile, capsule)        # оцінка саме цього результату, якщо її поставили до збереження
            capsule_eval.link_saved(request.profile, capsule)   # оцінка ШІ чернетки: той самий запис, без запиту
    except CapsuleSaveError as exc:
        messages.error(request, str(exc))
        return redirect("capsules:builder")
    from administration import journal
    from administration.models import CAPSULE_SAVED, CREATED, REPLACED
    # Реєстрація події після успішного збереження капсули.
    journal.record(request.user, CAPSULE_SAVED, outcome=REPLACED if replace else CREATED)
    messages.success(request, "Капсулу замінено." if replace else "Капсулу збережено.")
    return redirect(capsule)


THUMBS = 10      # мініатюр речей у рядку «Мої капсули»
SORTS = (("new", "Спочатку нові"), ("date", "За датою поїздки"), ("kind", "За видом"))


def _sorted_capsules(qs, sort):
    """Порядок «Мої капсули»: нові спочатку; за датою поїздки (найближчі спочатку, без дат - у кінці);
    за видом (подорожі, сезонні, решта). Лише порядок показу, дані не змінюються."""
    from django.db.models import Case, F, IntegerField, Value, When
    if sort == "date":
        return qs.order_by(F("date_from").asc(nulls_last=True), "-created_at", "-id")
    if sort == "kind":
        kind = Case(When(purpose="travel", then=Value(0)), When(purpose="seasonal", then=Value(1)),
                    default=Value(2), output_field=IntegerField())
        return qs.order_by(kind, "-created_at", "-id")
    return qs.order_by("-created_at", "-id")


@profile_required
def capsule_list(request):
    """«Мої капсули»: сортування з SORTS (некоректне значення - «нові спочатку») і мініатюри речей."""
    from django.db.models import Prefetch

    from .models import CapsuleItem
    from .services_v3 import is_v3
    sort = request.GET.get("sort")
    if sort not in dict(SORTS):
        sort = "new"
    # Мініатюри - зі збереженого складу капсули одним додатковим запитом: спершу основні речі, потім аксесуари.
    lines = CapsuleItem.objects.select_related("item__subcategory").order_by("is_accessory", "position")
    capsules = list(_sorted_capsules(request.profile.capsules.all(), sort).prefetch_related(
        Prefetch("lines", queryset=lines)))
    for c in capsules:
        all_lines = list(c.lines.all())
        c.thumbs = [line.item for line in all_lines[:THUMBS]]
        c.thumbs_more = max(0, len(all_lines) - THUMBS)
        c.is_v3 = is_v3(c)                 # інші - збережені попередніми версіями конструктора
        c.kind_label = (c.params.get("result") or {}).get("kind_label", "") if c.is_v3 else ""
    return render(request, "capsules/list.html", {"capsules": capsules, "sorts": SORTS, "sort": sort})


@profile_required
def capsule_detail(request, pk):
    """Перегляд збереженої капсули без перерахунку; капсула старішого формату - сторінка з поясненням."""
    capsule = get_object_or_404(Capsule, profile=request.profile, pk=pk)
    from .services_v3 import is_v3, saved_universal_view
    if is_v3(capsule):
        from . import ratings
        rating = ratings.find(request.profile, ratings.capsule_key(capsule))
        from outfit_genai import capsule_eval, conf as genai_conf
        return render(request, "capsules/detail_v3.html", {
            "saved": capsule, "result": saved_universal_view(capsule),
            "rating": rating, "rating_scales": ratings.scales_for(rating),
            # «Оцінка ШІ»: лише збережений стан, без звернення до Gemini
            "ai_eval": capsule_eval.state(request.profile, capsule) if genai_conf.enabled() else None})
    # капсула попередньої версії конструктора: перегляд не підтримується, доступні нова капсула й видалення
    return render(request, "capsules/detail_legacy.html", {"saved": capsule})


@profile_required
def capsule_delete(request, pk):
    """GET - підтвердження, POST - видалення капсули власника (речі гардероба лишаються)."""
    capsule = get_object_or_404(Capsule, profile=request.profile, pk=pk)
    if request.method == "POST":
        capsule.delete()                     # зв'язки звільняються, речі гардероба лишаються
        messages.success(request, "Капсулу видалено. Речі лишилися у гардеробі.")
        return redirect("capsules:list")
    return render(request, "capsules/delete.html", {"saved": capsule})


def _journaled_form_universal(request, form_universal, data, excluded):
    """Реєстрація однієї події capsule_run за кожен фактичний виклик form_universal.

    success / empty - сформовано щонайменше один / жодного із запитаних різних образів.
    requirements_met - ознака повного виконання вимог капсули.
    requested - запитана кількість різних образів N (вимога kind="total").
    returned - кількість сформованих різних основ із повними комплектами, не більше N.
    target і coverage характеризують одиниці вимог, а не кількість образів.

    duration - неокруглений час підготовки задачі, формування капсули та побудови результату
    (UniversalView.journal_seconds), включно з початковим завантаженням модуля підбору,
    якщо воно відбулося під час виклику. Час отримання прогнозу погоди не враховується.

    rejected - відхилення параметрів до запуску алгоритму (CapsuleInputError).
    error - недоступність модуля підбору або непередбачений виняток.
    Для rejected та error кількісні показники й тривалість не заповнюються.
    """
    from administration import journal
    from administration.models import CAPSULE_RUN, ERROR, REJECTED, SUCCESS
    try:
        view, draft = form_universal(request.profile, data, excluded)
    except CapsuleInputError:
        journal.record(request.user, CAPSULE_RUN, outcome=REJECTED)
        raise
    except Exception:
        journal.record(request.user, CAPSULE_RUN, outcome=ERROR)
        raise
    seconds = view.journal_seconds
    total = next((r for r in view.requirements if r.kind == "total"), None)
    requested = total.required if total is not None else None
    returned = total.achieved if total is not None else None
    # requirements_met - фактичне UniversalResult.fully_covered (через UniversalView): повне виконання всіх вимог.
    # success + True - повне виконання; success + False - частковий результат; empty + False - жодного образу.
    outcome = journal.run_outcome(returned, False)
    # Аналітика: кількості речей, образів і комплектів лише для успішного запуску; помилка - None.
    from administration.context_analytics import capsule_details
    details = capsule_details(draft) if outcome == SUCCESS else None
    journal.record(request.user, CAPSULE_RUN, outcome=outcome,
                   requested=requested, returned=returned, requirements_met=bool(view.fully_covered),
                   duration_ms=max(0, round(seconds * 1000)) if seconds is not None else None, details=details)
    return view, draft


# Сторінка «Капсули»: подорож або сезонна капсула, N різних основних образів.

@profile_required
def capsule_builder_v3(request):
    """Конструктор капсульного набору.

    GET - порожня форма або відновлення параметрів збереженої капсули (?from=pk, version = 3).
    Для недоступного виду капсули або непідтримуваного формату відображається порожня форма з поясненням.
    POST - перевірка форми, формування капсули, збереження чернетки в сесії та пошук наявної оцінки результату.

    Помилки параметрів і недоступність модуля підбору відображаються над формою.
    """
    from wardrobe.models import Item

    from .forms_v3 import UNSUPPORTED_VARIANT_NOTE, CapsuleV3Form, VARIANT_DEFAULTS, reform_initial, unsupported_variant
    from . import ratings
    from .services_v3 import SEASON_NOTE, form_universal, is_v3

    profile = request.profile
    rating = None
    result, error, token, replace_target, legacy_source = None, None, None, None, None
    reform_note = None
    if request.method == "POST":
        form = CapsuleV3Form(request.POST)
        if form.is_valid():
            try:
                excluded = form.excluded_ids()
                result, draft = _journaled_form_universal(request, form_universal, form.cleaned_data, excluded)
                # відбиток саме цього результату: за ним оцінка до збереження знаходиться й після збереження
                draft["params"]["result_key"] = rating_key = ratings.draft_key(draft)
                token = put_draft(request.session, draft)
                rating = ratings.find(profile, rating_key)
            except CapsuleInputError as exc:
                error = str(exc)
            except EngineUnavailable as exc:
                error = exc.user_message
            rid = form.cleaned_data.get("replace_id")
            if rid:
                replace_target = Capsule.objects.filter(profile=profile, pk=rid).first()
    else:
        initial = {}
        source = request.GET.get("from")
        if source and source.isdigit():
            source_capsule = get_object_or_404(Capsule, profile=profile, pk=int(source))
            if is_v3(source_capsule) and unsupported_variant(source_capsule.params):
                # вид капсули, якого вже немає у формі (море / відпочинок, змішана): порожня форма з поясненням
                reform_note = UNSUPPORTED_VARIANT_NOTE
            elif is_v3(source_capsule):
                replace_target = source_capsule
                initial, reform_note = reform_initial(replace_target.params)
                initial["replace_id"] = replace_target.pk
            else:
                # капсула попередньої версії: її параметри не перетворюються, форма порожня
                legacy_source = source_capsule
        if not initial and profile.base_lat is not None and profile.base_lon is not None:
            initial = {"city": profile.base_location_name, "city_label": profile.base_location_name,
                       "city_lat": float(profile.base_lat), "city_lon": float(profile.base_lon)}
        form = CapsuleV3Form(initial=initial)
    excluded_items = []
    if form.is_bound and form.is_valid():
        excluded_items = list(Item.objects.filter(profile=profile, pk__in=form.excluded_ids())
                              .select_related("subcategory", "color"))
    draft = get_draft(request.session, token) if token else None
    ai_eval = None
    from outfit_genai import conf as genai_conf
    if draft is not None and genai_conf.enabled():
        from outfit_genai import capsule_eval
        from .storage import CapsuleSaveError
        try:
            ai_eval = capsule_eval.state(profile, capsule_eval.for_draft(profile, draft, token=token))
        except (CapsuleSaveError, capsule_eval.GenaiError):
            ai_eval = None
    return render(request, "capsules/builder_v3.html", {
        "form": form, "result": result, "error": error, "excluded_items": excluded_items, "draft_token": token,
        "draft_title": replace_target.title if replace_target else (draft["title"] if draft else ""),
        "replace_target": replace_target, "legacy_source": legacy_source, "reform_note": reform_note,
        "variant_defaults": VARIANT_DEFAULTS,
        "season_note": SEASON_NOTE,
        "rating": rating, "rating_scales": ratings.scales_for(rating), "ai_eval": ai_eval,
    })
