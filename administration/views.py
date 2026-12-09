"""Сторінки ролі «адміністратор»: «Облікові записи», «Статистика» (поточний стан таблиць - administration/stats.py,
журнал системних подій - administration/metrics.py) і «Аналіз рекомендацій» (аналітика правил підбору за
знімками журналу - administration/context_analytics.py).

Усі представлення захищені admin_required: гість переходить на сторінку входу, інші ролі отримують 403.
«Облікові записи» охоплюють лише роль «користувач»: адміністратор бачить email, дату реєстрації, статус та
ідентифікатори записів (в адресах дій і атрибутах розмітки). «Статистика» й «Аналіз рекомендацій» містять
агреговані показники. Речі, фото, образи, капсули, події календаря й індивідуальні оцінки в шаблони не
передаються. JSON-відповідей немає.
"""
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from accounts.models import ROLE_USER, User
from accounts.permissions import admin_required

from . import context_analytics, metrics, stats

PAGE_SIZE = 25
STATUS_FILTERS = {"all": "Усі", "active": "Активні", "blocked": "Заблоковані"}
STATUS_WORDS = {"all": "", "active": "активний", "blocked": "заблокований"}
EMAIL_MAX = 254
# Дія -> нове значення is_active. Дія явно задає потрібний стан, тож повторне надсилання тієї самої дії не
# перемикає статус назад.
ACTIONS = {"block": False, "restore": True}
ACCOUNT_FIELDS = ("pk", "email", "date_joined", "is_active")


def _filters(params):
    q = (params.get("q") or "").strip()[:EMAIL_MAX]
    status = params.get("status") if params.get("status") in STATUS_FILTERS else "all"
    page = params.get("page") or ""
    return q, status, page if page.isdigit() else ""


def _list_url(q, status, page=""):
    query = {k: v for k, v in (("q", q), ("status", status if status != "all" else ""), ("page", page)) if v}
    url = reverse("administration:accounts")
    return f"{url}?{urlencode(query)}" if query else url


@admin_required
@require_safe
def home(request):
    return redirect("administration:statistics")


@admin_required
@require_safe
def account_list(request):
    """Перелік облікових записів ролі «користувач»: пошук за email без урахування регістру, лічильники статусів
    у межах пошуку, фільтр за статусом і пагінація по PAGE_SIZE. Параметри пошуку, фільтра й сторінки
    зберігаються в посиланнях і передаються на сторінку підтвердження (back_query)."""
    q, status, page = _filters(request.GET)
    users = User.objects.filter(role=ROLE_USER)
    if q:
        users = users.filter(email__icontains=q)
    counts = users.aggregate(all=Count("pk"), active=Count("pk", filter=Q(is_active=True)),
                             blocked=Count("pk", filter=Q(is_active=False)))
    if status == "active":
        users = users.filter(is_active=True)
    elif status == "blocked":
        users = users.filter(is_active=False)
    rows = users.order_by("-date_joined", "-pk").values(*ACCOUNT_FIELDS)
    page_obj = Paginator(rows, PAGE_SIZE).get_page(page or 1)
    current_page = str(page_obj.number) if page_obj.number > 1 else ""
    filters = [{"key": key, "label": label, "count": counts[key], "url": _list_url(q, key),
                "current": key == status} for key, label in STATUS_FILTERS.items()]
    return render(request, "administration/accounts.html", {
        "q": q,
        "status": status,
        "status_word": STATUS_WORDS[status],
        "filters": filters,
        "page_obj": page_obj,
        "total_users": User.objects.filter(role=ROLE_USER).count(),
        "back_query": urlencode({k: v for k, v in (("q", q), ("status", status), ("page", current_page)) if v}),
        "prev_url": _list_url(q, status, str(page_obj.previous_page_number())) if page_obj.has_previous() else "",
        "next_url": _list_url(q, status, str(page_obj.next_page_number())) if page_obj.has_next() else "",
        "reset_url": _list_url("", status),
    })


@admin_required
@require_http_methods(["GET", "POST"])
def account_status(request, pk):
    """GET - сторінка підтвердження, якщо зміна потрібна; POST (з CSRF) - зміна is_active. Лише облікові записи ролі
    «користувач»: адміністратори (зокрема власний запис) сюди не потрапляють - 404. Невідома дія або вже
    встановлений стан - повідомлення й перенаправлення до переліку без зміни статусу. Дані гардероба та інші
    записи користувача не змінюються й не видаляються. Запис сесії заблокованого користувача не видаляється, але
    на наступному запиті ModelBackend не повертає неактивного користувача, тож автентифікований доступ втрачається."""
    params = request.POST if request.method == "POST" else request.GET
    q, status, page = _filters(params)
    back = _list_url(q, status, page)
    target = get_object_or_404(
        User.objects.filter(role=ROLE_USER).exclude(pk=request.user.pk).only(*[f for f in ACCOUNT_FIELDS if f != "pk"]),
        pk=pk,
    )
    action = params.get("action")
    if action not in ACTIONS:
        messages.error(request, "Невідома дія з обліковим записом.")
        return redirect(back)
    new_state = ACTIONS[action]
    if target.is_active == new_state:
        messages.info(request, f"Обліковий запис {target.email} уже {'активний' if new_state else 'заблокований'}.")
        return redirect(back)
    if request.method == "GET":
        return render(request, "administration/account_confirm.html", {
            "target": {"pk": target.pk, "email": target.email, "date_joined": target.date_joined,
                       "is_active": target.is_active},
            "action": action,
            "q": q, "status": status, "page": page,
            "back": back,
        })
    User.objects.filter(pk=target.pk, role=ROLE_USER).update(is_active=new_state)
    if new_state:
        messages.success(request, f"Доступ для {target.email} відновлено. Дані облікового запису не змінювалися.")
    else:
        messages.success(request, f"Обліковий запис {target.email} заблоковано. Дані збережено, доступ можна відновити.")
    return redirect(back)


@admin_required
@require_safe
def statistics(request):
    """s - поточний стан таблиць (stats.build), m - показники журналу системних подій (metrics.build) за тим самим
    періодом."""
    period = stats.normalize_period(request.GET.get("period"))
    return render(request, "administration/statistics.html", {"s": stats.build(period), "m": metrics.build(period)})


@admin_required
@require_safe
def recommendation_analysis(request):
    """«Аналіз рекомендацій»: аналітика правил підбору за знімками журналу (administration/context_analytics.py).
    Лише агрегати; склад образів, речі й псевдоніми користувачів у шаблон не передаються."""
    return render(request, "administration/recommendation_analysis.html",
                  {"a": context_analytics.page(request.GET.get("period"))})
