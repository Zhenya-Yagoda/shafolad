"""Оцінювання капсул: збереження оцінки результату (з конструктора чи сторінки капсули), «Оцінені капсули»,
зміна й видалення оцінки. Оцінки - відгук для статистики, на формування капсул не впливають.

Усі сторінки доступні лише користувачеві з профілем; капсула й оцінка вибираються з даних власниці (інакше 404),
чернетка - лише з її сесії. Запит від capsule_rating.js отримує JSON, звичайне надсилання форми - перехід
із повідомленням.
"""
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import profile_required
from administration.models import CREATED, UPDATED

from . import ratings
from .models import Capsule, CapsuleRating
from .storage import get_draft


def _wants_json(request):
    """Запит від capsule_rating.js (заголовок X-Requested-With: fetch)."""
    return request.headers.get("X-Requested-With") == "fetch"


def _answer(request, ok, text, rating=None, back=None):
    """JSON (ok, message і бали оцінки; помилка - 400) або повідомлення й перехід на back."""
    if _wants_json(request):
        data = {"ok": ok, "message": text}
        if rating is not None:
            data.update({"id": rating.pk, **{name: getattr(rating, name) for name, _, _ in ratings.SCALES}})
        return JsonResponse(data, status=200 if ok else 400)
    (messages.success if ok else messages.error)(request, text)
    return redirect(back or "capsules:rating_list")


@require_POST
@profile_required
def rating_save(request):
    """Оцінка результату: token - чернетка з конструктора, capsule - збережена капсула.

    Капсула старішого формату не оцінюється. Ключ - відбиток результату (ratings.capsule_key або result_key
    чернетки), тож повторне надсилання для того самого результату оновлює ту саму оцінку.
    """
    profile, capsule, back = request.profile, None, None
    token, capsule_id = request.POST.get("token", ""), request.POST.get("capsule", "")
    if capsule_id:
        capsule = get_object_or_404(Capsule, profile=profile, pk=capsule_id if capsule_id.isdigit() else 0)
        from .services_v3 import is_v3
        if not is_v3(capsule):
            return _answer(request, False, "Капсули попередньої версії не оцінюються.", back=capsule.get_absolute_url())
        source, key, back = ratings.capsule_source(capsule), ratings.capsule_key(capsule), capsule.get_absolute_url()
    else:
        draft = get_draft(request.session, token)
        if draft is None:
            return _answer(request, False, "Результат формування вже недоступний. Сформуйте капсулу знову.",
                           back="capsules:builder")
        source, key = draft, draft["params"].get("result_key") or ratings.draft_key(draft)
    try:
        rating, created = ratings.save_rating(profile, source, key, request.POST, capsule=capsule)
    except ratings.RatingError as exc:
        return _answer(request, False, str(exc), back=back)
    _journal(request, CREATED if created else UPDATED)
    return _answer(request, True, "Оцінку збережено." if created else "Оцінку оновлено.", rating, back=back)


@profile_required
def rating_list(request):
    """«Оцінені капсули»: статистика, порівняння з оцінками ШІ (якщо модуль увімкнено) і список оцінок."""
    stats = ratings.statistics(request.profile)
    items = list(CapsuleRating.objects.filter(profile=request.profile).select_related("capsule")
                 .prefetch_related("lines"))
    # Збережені оцінки ШІ саме цих результатів і цієї ;
    # лише показ збереженого - без підготовки колажу й без звернення до Gemini.
    from outfit_genai import capsule_eval, conf as genai_conf
    ai = capsule_eval.done_for_results(request.profile, {r.result_key for r in items}) if genai_conf.enabled() else {}
    for r in items:
        r.scales = ratings.scales_for(r)
        r.scores_text = " · ".join(f"{s['label']}: {s['value']}" for s in r.scales if s["value"])
        r.all_lines = list(r.lines.all())
        row = ai.get(r.result_key)
        r.ai_eval = capsule_eval.result_view(row, r) if row is not None else None
    from outfits import rating_display
    by_name = {c["name"]: c for c in stats["criteria"]}
    rs = rating_display.stats_block(
        total=stats["total"], overall_avg=by_name["overall"]["avg"], high=stats["high"],
        distribution=stats["distribution"],
        criteria=[(c["label"], c["avg"], c["n"]) for c in stats["criteria"] if c["name"] != "overall"],
        groups=[(k["label"], k["avg"], k["n"]) for k in stats["by_kind"]],
        total_label="Оцінено результатів", groups_title="За видами капсул", count_forms="оцінка,оцінки,оцінок")
    pairs = ratings.ai_pairs(ai.values())
    ai_block = rating_display.ai_block([(c["label"], c["n"], c["user_avg"], c["ai_avg"]) for c in pairs["criteria"]],
                                       subject="капсули", not_assessable=pairs["not_assessable"])
    return render(request, "capsules/ratings.html", {"stats": stats, "rs": rs, "ai_block": ai_block,
                                                     "ratings": items, "scales": ratings.SCALES})


@require_POST
@profile_required
def rating_edit(request, pk):
    """Нові бали наявної оцінки зі списку; знімок і склад не змінюються."""
    rating = get_object_or_404(CapsuleRating, profile=request.profile, pk=pk)
    try:
        scores = ratings.clean_scores(request.POST)
    except ratings.RatingError as exc:
        return _answer(request, False, str(exc))
    for name, value in scores.items():
        setattr(rating, name, value)
    rating.save()
    _journal(request, UPDATED)
    return _answer(request, True, "Оцінку оновлено.", rating)


def _journal(request, outcome):
    """Подія журналу capsule_rating_saved після успішного збереження: created - нова оцінка результату, updated -
    оновлено наявну. Бали й склад капсули в журнал не потрапляють."""
    from administration import journal
    from administration.models import CAPSULE_RATING_SAVED
    journal.record(request.user, CAPSULE_RATING_SAVED, outcome=outcome)


@require_POST
@profile_required
def rating_delete(request, pk):
    """Видаляє оцінку власниці; капсула й речі лишаються."""
    rating = get_object_or_404(CapsuleRating, profile=request.profile, pk=pk)
    rating.delete()
    return _answer(request, True, "Оцінку видалено. Капсула й речі лишилися без змін.")
