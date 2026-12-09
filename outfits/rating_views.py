"""Оцінки образів: збереження з картки рекомендації, редагування, видалення, сторінка «Оцінки образів».

Оцінки - відгук для статистики й аналізу. На порядок рекомендацій вони впливають лише через зворотний зв'язок
(feedback.py, перемикач rating_feedback); модель C, генератор і жорсткі правила їх не читають.
Кожна операція працює лише з оцінками профілю користувача: чужий запис дає 404, а дані картки перевіряються
підписом і власником. Запити з заголовком X-Requested-With: fetch (ratings.js) отримують JSON, інші -
перенаправлення з повідомленням.
"""
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import profile_required

from administration.models import CREATED, UPDATED

from .models import OutfitRating
from .ratings import CRITERIA, STRATEGY_LABELS, RatingError, save_from_card, statistics, unsign, update_scores


def _as_json(rating, created=None):
    """Відповідь для ratings.js: id і бали за шкалами (created - чи створено новий запис)."""
    data = {"ok": True, "id": rating.pk, **{n: getattr(rating, n) for n, _ in CRITERIA}}
    if created is not None:
        data["created"] = created
    return data


def _journal(request, outcome):
    """Подія журналу outfit_rating_saved після успішного збереження.

    created - новий запис оцінки, updated - оновлено наявний (повторна оцінка того самого образу в тих самих умовах
    або зміна на сторінці «Оцінки образів»). Бали в журнал не потрапляють.
    """
    from administration import journal
    from administration.models import OUTFIT_RATING_SAVED
    journal.record(request.user, OUTFIT_RATING_SAVED, outcome=outcome)


def _wants_json(request):
    """Чи надіслано запит із ratings.js (очікується JSON замість перенаправлення)."""
    return request.headers.get("x-requested-with") == "fetch"


@profile_required
@require_POST
def rating_save(request):
    """Оцінка з картки рекомендації: підписані дані картки + зірки. Створює або оновлює оцінку того самого образу."""
    try:
        payload = unsign(request.POST.get("token", ""), request.profile)
        rating, created = save_from_card(request.profile, payload, request.POST)
    except RatingError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    _journal(request, CREATED if created else UPDATED)
    return JsonResponse(_as_json(rating, created))


@profile_required
@require_POST
def rating_edit(request, pk):
    """Зміна балів збереженої оцінки свого профілю."""
    rating = get_object_or_404(OutfitRating, profile=request.profile, pk=pk)
    try:
        update_scores(rating, request.POST)
    except RatingError as exc:
        if _wants_json(request):
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect("outfits:rating_list")
    _journal(request, UPDATED)
    if _wants_json(request):
        return JsonResponse(_as_json(rating))
    messages.success(request, "Оцінку змінено.")
    return redirect("outfits:rating_list")


@profile_required
@require_POST
def rating_delete(request, pk):
    """Видалення оцінки свого профілю."""
    rating = get_object_or_404(OutfitRating, profile=request.profile, pk=pk)
    rating.delete()
    if _wants_json(request):
        return JsonResponse({"ok": True})
    messages.success(request, "Оцінку видалено.")
    return redirect("outfits:rating_list")


@profile_required
def rating_list(request):
    """Сторінка «Оцінки образів»: статистика, порівняння з ШІ (якщо модуль встановлено) і перелік оцінок."""
    from .services.recommendation import ROLE_LABELS, event_options
    labels = {e["code"]: e["label"] for e in event_options()}
    ratings = list(OutfitRating.objects.filter(profile=request.profile).prefetch_related("lines__item"))
    for r in ratings:
        r.event_label = labels.get(r.event, r.event)
        r.strategy_label = STRATEGY_LABELS.get(r.strategy, r.strategy)
        r.items = list(r.lines.all())
        for line in r.items:
            line.role_label = ROLE_LABELS.get(line.role, line.role)
    ai_stats = _attach_ai(request.profile, ratings)
    from wardrobe.analytics import personalization_text

    from . import rating_display
    stats = statistics(request.profile)
    rs = rating_display.stats_block(
        total=stats["total"], overall_avg=stats["overall_avg"], high=stats["high"],
        distribution=[(s, n) for s, n, _ in stats["distribution"]],
        criteria=[(c["label"], c["avg"], c["n"]) for c in stats["criteria"] if c["name"] != "overall"],
        groups=[(s["label"], s["avg"], s["n"]) for s in stats["strategies"]],
        total_label="Оцінено образів", groups_title="За добірками", count_forms="оцінка,оцінки,оцінок")
    # Порожній стан: чи впливають оцінки на підбір - за фактичними перемикачами (той самий текст, що в аналітиці).
    return render(request, "outfits/ratings.html", {"stats": stats, "rs": rs, "ratings": ratings, "criteria": CRITERIA,
                                                    "ai_stats": ai_stats,
                                                    "ai_block": rating_display.outfit_ai_block(ai_stats),
                                                    "personalization": personalization_text(stats["total"])})


def _attach_ai(profile, ratings):
    """Допоміжні оцінки Gemini (модуль outfit_genai, якщо встановлений): порівняння до кожної оцінки й статистика
    узгодженості. Лише показ; оцінки користувача не змінюються.
    """
    from django.apps import apps
    if not apps.is_installed("outfit_genai"):
        return None
    from outfit_genai import evaluation
    by_rating = {c.rating_id: c for c in evaluation.current_pairs().filter(
        rating__in=[r.pk for r in ratings]).select_related("evaluation")}
    for r in ratings:
        cmp = by_rating.get(r.pk)
        r.ai_rows = evaluation.view_rows(cmp) if cmp else None
        r.ai_changed = bool(cmp) and any(getattr(cmp, f"user_{n}") != getattr(r, n) for n, _ in CRITERIA)
    stats = evaluation.statistics(profile)
    return stats if stats["total"] else None
