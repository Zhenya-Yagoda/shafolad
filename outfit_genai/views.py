"""Представлення outfit_genai: генеративна візуалізація образів і комплектів капсул, оцінювання образів і капсул
засобами ШІ, галерея й видача збережених файлів.

Усі представлення мають profile_required і вибирають записи лише профілю поточного користувача; методи обмежено
require_GET / require_POST, POST-запити перевіряє CsrfViewMiddleware. Представлення стану, нових спроб і колажу
викликають _require_enabled. Видача й видалення збережених зображень, галерея та файл колажу від нього не залежать.
Перевірка стану до Gemini не звертається; нова спроба виконується лише за явною дією користувача."""
import mimetypes

from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from accounts.permissions import profile_required

from . import conf, services
from .models import STATUS_DONE, GeneratedOutfitImage


def _require_enabled():
    """404, якщо conf.enabled() повертає False; у поточній реалізації це відсутність непорожнього ключа Gemini."""
    if not conf.enabled():
        raise Http404("Генеративну візуалізацію вимкнено.")


def _info(profile, row, prep=None):
    data = {"used": services.used_today(profile), "limit": conf.daily_limit(), "model": conf.model(),
            "state": row.status if row else "none", "jewellery": (prep.jewellery if prep else None) or []}
    if row is not None:
        data["error"] = services.user_error(row)
        if row.status == STATUS_DONE and row.image:
            data["image_url"] = reverse("outfit_genai:image", args=[row.pk])
            data["finished_at"] = row.finished_at.isoformat() if row.finished_at else None
    return data


@profile_required
@require_POST
def lookup(request):
    """Стан зображення образу за підписаними даними картки (services.card_payload). Колаж будується лише для
    ключа кешування; до Gemini не звертається."""
    _require_enabled()
    try:
        payload = services.card_payload(request.profile, request.POST.get("token", ""))
        prep = services.prepare(request.profile, payload)
    except services.GenaiError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse({"ok": True, **_info(request.profile, services.lookup(request.profile, prep), prep)})


@profile_required
@require_POST
def generate(request):
    """Генерація зображення образу за явною дією; згоду й підтвердження повтору перевіряє services.generate.
    created - у цьому запиті зарезервовано спробу й збережено зображення; готове зображення повертається з
    created=False. Відмова з відомим станом запису - 409, інші помилки - 400."""
    _require_enabled()
    try:
        payload = services.card_payload(request.profile, request.POST.get("token", ""))
        prep = services.prepare(request.profile, payload)
        row, created = services.generate(request.profile, payload, consent=request.POST.get("consent") == "1",
                                         confirm_retry=request.POST.get("confirm_retry") == "1", prepared=prep)
    except services.GenaiError as exc:
        journal_genai(request, error=exc)
        data = {"ok": False, "message": str(exc), "used": services.used_today(request.profile),
                "limit": conf.daily_limit(), "state": exc.state or "none"}
        return JsonResponse(data, status=409 if exc.state else 400)
    journal_genai(request, created=created)
    return JsonResponse({"ok": True, "created": created, **_info(request.profile, row, prep)})


def journal_genai(request, *, created=None, error=None):
    """Реєстрація події genai_requested для генеративної візуалізації образів.

        Статуси події:
        success - зарезервовано спробу та збережено зображення;
        reused - використано готове зображення без нової спроби;
        rejected - відмова до резервування;
        error - оброблена помилка або невідомий результат після резервування.

        Сума success та error відображає кількість зарезервованих спроб, зафіксованих у журналі,
        а не фактичну кількість звернень до API. Необроблені помилки можуть не потрапити до журналу.

        Генерація комплектів капсул тут не журналюється.
        Тривалість генерації зберігається в GeneratedOutfitImage.duration_ms.
        """
    from administration import journal
    from administration.models import ERROR, GENAI_REQUESTED, REJECTED, REUSED, SUCCESS
    if error is not None:
        outcome = ERROR if error.api_called else REJECTED
    else:
        outcome = SUCCESS if created else REUSED
    journal.record(request.user, GENAI_REQUESTED, outcome=outcome)


@profile_required
@require_GET
def image(request, pk):
    """Надання файла готового зображення лише власнику запису без прямого доступу через media.
        Доступ не залежить від наявності GEMINI_API_KEY та стану модуля.
        За відсутності файла повертається 404."""
    row = get_object_or_404(GeneratedOutfitImage, profile=request.profile, pk=pk, status=STATUS_DONE)
    if not row.image:
        raise Http404
    try:
        handle = row.image.open("rb")
    except FileNotFoundError:
        raise Http404
    return FileResponse(handle, content_type=mimetypes.guess_type(row.image.name)[0] or "image/png")


@profile_required
@require_GET
def gallery(request):
    """«Мої ШІ-зображення»: готові зображення власника зі складом образу на момент генерації. Від _require_enabled
    не залежить; до Gemini не звертається."""
    from django.shortcuts import render

    from outfits.services.recommendation import ROLE_LABELS
    from wardrobe.models import Item

    rows = list(GeneratedOutfitImage.objects.filter(profile=request.profile, status=STATUS_DONE)
                .exclude(image="").order_by("-finished_at", "-pk"))
    pks = {entry.get("pk") for row in rows for entry in row.items or []}
    alive = set(Item.objects.filter(profile=request.profile, pk__in=pks).values_list("pk", flat=True))
    for row in rows:
        row.lines = [dict(entry, role_label=ROLE_LABELS.get(entry.get("role"), entry.get("role")),
                          exists=entry.get("pk") in alive) for entry in row.items or []]
    return render(request, "outfit_genai/gallery.html", {"rows": rows})


@profile_required
@require_POST
def delete(request, pk):
    from django.contrib import messages
    from django.shortcuts import redirect
    row = get_object_or_404(GeneratedOutfitImage, profile=request.profile, pk=pk)
    row.delete()                                      # файл видаляє сигнал post_delete
    messages.success(request, "Зображення видалено.")
    return redirect("outfit_genai:gallery")


# ---------------------------------------------------------------- допоміжна оцінка образу Gemini
def _eval_info(profile, comparison=None, row=None):
    """Стан для вікна оцінки: done - порівнянна пара; cached - готова відповідь за ключем ще без пари (показується
    без нової згоди); інакше стан запису або none. used - зарезервовані сьогодні спроби оцінки."""
    from . import evaluation
    data = {"used": evaluation.used_today(profile), "limit": conf.eval_daily_limit(), "state": "none"}
    if comparison is not None:
        data.update(state="done", rows=evaluation.view_rows(comparison),
                    assessable=comparison.evaluation.overall is not None)
    elif row is not None:
        data.update(state=row.status if row.status != STATUS_DONE else "cached", error=evaluation.user_error(row))
    return data


@profile_required
@require_POST
def eval_lookup(request):
    """Стан оцінки ШІ для показаного образу: чи збережено власну оцінку, чи є порівнянна пара або запис відповіді
    за ключем. До Gemini не звертається."""
    _require_enabled()
    from . import evaluation
    from .models import OutfitEvaluationComparison
    try:
        payload = services.card_payload(request.profile, request.POST.get("token", ""))
        rating = evaluation.find_rating(request.profile, payload)
        if rating is None:
            return JsonResponse({"ok": True, "rated": False, **_eval_info(request.profile)})
        cmp = OutfitEvaluationComparison.objects.filter(rating=rating).select_related("evaluation").first()
        if cmp is not None and evaluation.is_current(cmp):
            return JsonResponse({"ok": True, "rated": True, **_eval_info(request.profile, cmp)})
        prep = evaluation.prepare(request.profile, payload)
    except services.GenaiError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    row = evaluation.lookup(request.profile, prep.key)
    return JsonResponse({"ok": True, "rated": True, **_eval_info(request.profile, row=row)})


@profile_required
@require_POST
def eval_request(request):
    """Оцінювання образу засобами ШІ після збереження оцінки користувача (evaluation.request).

        Згода потрібна для нової спроби або заміни непорівнянної пари оцінок.
        Готова відповідь за тим самим ключем або порівнянна пара повертається без нової згоди.
        Повтор після failed або unknown потребує окремого підтвердження.

        called - ознака резервування нової спроби, а не підтвердженого звернення до API чи витрат.
        """
    _require_enabled()
    from . import evaluation
    try:
        payload = services.card_payload(request.profile, request.POST.get("token", ""))
        cmp, called = evaluation.request(request.profile, payload, consent=request.POST.get("consent") == "1",
                                         confirm_retry=request.POST.get("confirm_retry") == "1")
    except services.GenaiError as exc:
        return JsonResponse({"ok": False, "message": str(exc), "used": evaluation.used_today(request.profile),
                             "limit": conf.eval_daily_limit(), "state": exc.state or "none"},
                            status=409 if exc.state else 400)
    return JsonResponse({"ok": True, "called": called, **_eval_info(request.profile, cmp)})


# ---------------------------------------------------------------- ШІ-візуалізація збереженої капсули
def _capsule(request, pk):
    """Капсула лише профілю поточного користувача, інакше 404."""
    from capsules.models import Capsule
    return get_object_or_404(Capsule, profile=request.profile, pk=pk)


@profile_required
@require_GET
def capsule_state(request, pk):
    """Комплекти капсули, готові зображення, ліміт і колаж. До Gemini не звертається."""
    from . import capsule_viz
    _require_enabled()
    try:
        data = capsule_viz.state(request.profile, _capsule(request, pk))
    except capsule_viz.CapsuleVizError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse({"ok": True, **data})


@profile_required
@require_POST
def capsule_generate(request, pk):
    """Одне зображення комплекту за номером kit (комплект будується на сервері); браузер надсилає комплекти по одному,
    наступний - після відповіді. Згоду й підтвердження повтору перевіряє services.generate. created - у цьому
    запиті зарезервовано спробу й збережено зображення."""
    from . import capsule_viz
    _require_enabled()
    capsule = _capsule(request, pk)
    try:
        row, created = capsule_viz.generate_kit(request.profile, capsule, request.POST.get("kit"),
                                                consent=request.POST.get("consent") == "1",
                                                confirm_retry=request.POST.get("confirm_retry") == "1")
    except capsule_viz.CapsuleVizError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    except services.GenaiError as exc:
        return JsonResponse({"ok": False, "message": str(exc), "state": exc.state or "none",
                             "used": services.used_today(request.profile), "limit": conf.daily_limit()},
                            status=409 if exc.state else 400)
    return JsonResponse({"ok": True, "created": created, "state": row.status,
                         "image_url": reverse("outfit_genai:image", args=[row.pk]),
                         "used": services.used_today(request.profile), "limit": conf.daily_limit()})


@profile_required
@require_POST
def capsule_collage(request, pk):
    """Колаж із готових зображень вибраних комплектів (локально, без запитів до Gemini)."""
    from . import capsule_viz
    _require_enabled()
    capsule = _capsule(request, pk)
    try:
        viz = capsule_viz.build_collage(request.profile, capsule,
                                        capsule_viz.parse_selection(request.POST.get("kits")))
    except capsule_viz.CapsuleVizError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse({"ok": True, "url": reverse("outfit_genai:capsule_collage_file", args=[capsule.pk]),
                         "selection": viz.selection, "panels": viz.panels})


@profile_required
@require_GET
def capsule_collage_file(request, pk):
    """Файл колажу лише для власника капсули. Від _require_enabled не залежить, тож працює й без GEMINI_API_KEY."""
    from .models import CapsuleVisualization
    viz = get_object_or_404(CapsuleVisualization, profile=request.profile, capsule__pk=pk)
    if not viz.collage:
        raise Http404
    try:
        handle = viz.collage.open("rb")
    except FileNotFoundError:
        raise Http404
    response = FileResponse(handle, content_type="image/png")
    if request.GET.get("download"):
        response["Content-Disposition"] = f'attachment; filename="capsule-{pk}-collage.png"'
    return response


# ---------------------------------------------------------------- ШІ-оцінка збереженої капсули
@profile_required
@require_GET
def capsule_eval_block(request, pk):
    """Формування HTML-фрагмента оцінювання капсули засобами ШІ для оновлення без перезавантаження сторінки.

        Доступ лише до капсули поточного профілю та версії v3 (is_v3).
        Наявність оцінки користувача та актуальність eval_key перевіряються через capsule_eval.state.
        Звернення до Gemini не виконується.
        """
    from django.shortcuts import render
    from capsules.services_v3 import is_v3
    from . import capsule_eval
    _require_enabled()
    capsule = _capsule(request, pk)
    if not is_v3(capsule):
        raise Http404("Капсули попередньої версії не оцінюються.")
    response = render(request, "outfit_genai/_capsule_eval.html",
                      {"saved": capsule, "ai_eval": capsule_eval.state(request.profile, capsule)})
    response["Cache-Control"] = "no-store"
    return response


@profile_required
@require_POST
def capsule_evaluate(request, pk):
    """Оцінювання збереженої капсули засобами ШІ за явною дією (кнопка, POST, CSRF). Згода потрібна перед новою
    спробою; готова відповідь за тим самим eval_key повертається без нової згоди. POST -> redirect -> GET на
    сторінку капсули, результат або помилка - повідомленням. Помилка не змінює ні капсули, ні оцінки користувача."""
    from django.contrib import messages
    from django.shortcuts import redirect
    from . import capsule_eval
    _require_enabled()
    capsule = _capsule(request, pk)
    try:
        row, called = capsule_eval.request(request.profile, capsule, consent=request.POST.get("consent") == "1",
                                           confirm_retry=request.POST.get("retry") == "1")
    except services.GenaiError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Оцінку ШІ отримано." if called else "Оцінку ШІ вже отримано раніше.")
    return redirect(reverse("capsules:detail", args=[capsule.pk]) + "#capsule-ai-eval")


# ---------------------------------------------------------------- оцінка чернетки конструктора 
def _draft_target(request):
    """Отримання Target чернетки за токеном (POST або GET) із сесії поточного користувача.

        Склад визначається за серверними даними чернетки, речі мають належати гардеробу профілю.
        За відсутності токена, чернетки чи її речей або невідповідності версії повертається 404.
        """
    from capsules.services_v3 import is_v3
    from capsules.storage import CapsuleSaveError, get_draft
    from . import capsule_eval
    token = (request.POST if request.method == "POST" else request.GET).get("token", "")
    draft = get_draft(request.session, token) if token else None
    if draft is None:
        raise Http404("Результат формування вже недоступний. Сформуйте капсулу знову.")
    try:
        target = capsule_eval.for_draft(request.profile, draft, token=token)
    except CapsuleSaveError as exc:
        raise Http404(str(exc)) from exc
    if not is_v3(target.fields):
        raise Http404("Капсули попередньої версії не оцінюються.")
    return target


def _draft_block(request, target, error=""):
    """HTML-фрагмент «Оцінка ШІ» чернетки; error - повідомлення останньої дії. До Gemini не звертається."""
    from django.shortcuts import render
    from . import capsule_eval
    ai_eval = capsule_eval.state(request.profile, target)
    if error:
        ai_eval["error"] = error
    response = render(request, "outfit_genai/_capsule_eval.html", {"ai_eval": ai_eval})
    response["Cache-Control"] = "no-store"
    return response


@profile_required
@require_GET
def capsule_draft_eval_block(request):
    """HTML-фрагмент «Оцінка ШІ» чернетки конструктора для оновлення після збереження власної оцінки. Належність
    і формат перевіряє _draft_target. До Gemini не звертається."""
    _require_enabled()
    return _draft_block(request, _draft_target(request))


@profile_required
@require_POST
def capsule_draft_evaluate(request):
    """Оцінювання чернетки засобами ШІ за явною дією (кнопка, POST, CSRF); згода й готова відповідь - як у
    capsule_evaluate. Сторінку конструктора не можна відкрити знову GET-запитом, тому fetch-запит
    (X-Requested-With: fetch) отримує оновлений HTML-блок із повідомленням про помилку. Звичайний POST без
    JavaScript отримує повідомлення й перенаправлення на «Оцінені капсули», де оцінку видно за результатом."""
    from django.contrib import messages
    from django.shortcuts import redirect
    from . import capsule_eval
    _require_enabled()
    target = _draft_target(request)
    error, text = "", ""
    try:
        row, called = capsule_eval.request(request.profile, target, consent=request.POST.get("consent") == "1",
                                           confirm_retry=request.POST.get("retry") == "1")
    except services.GenaiError as exc:
        error = str(exc)
    else:
        text = "Оцінку ШІ отримано." if called else "Оцінку ШІ вже отримано раніше."
    if request.headers.get("X-Requested-With") == "fetch":
        return _draft_block(request, target, error)
    (messages.error if error else messages.success)(request, error or text)
    return redirect("capsules:rating_list")
