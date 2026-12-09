"""Сторінки цифрового гардероба: перелік, додавання, перегляд, редагування й видалення предметів, фото
предметів, аналіз фото, повторне видалення фону та персональні параметри профілю.

Сторінки з персональними даними доступні лише ролі «користувач». Предмети відбираються за профілем поточного
користувача (_owned_items), тому запит до чужого предмета отримує відповідь 404.
"""
import mimetypes
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import ProtectedError
from django.http import FileResponse, Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.core.exceptions import ValidationError
from django.views.decorators.http import require_GET, require_POST

from accounts.models import ROLE_USER
from accounts.permissions import is_system_admin, profile_required

from .digitization import service as digitization
from .forms import (ItemCreateForm, ItemEditForm, ItemFilterForm, ItemStatusForm, ProfileParametersForm,
                    WeatherSettingsForm, sanitize_image)
from .models import STATUS_RETIRED, Color, Item, Subcategory

logger = logging.getLogger(__name__)


def _owned_items(request):
    """Предмети лише поточного профілю; через цю функцію проходять усі звернення до предметів у представленнях."""
    return Item.objects.filter(profile=request.profile).select_related("subcategory__category", "color")


def _phi_a_table():
    """Дані для попереднього заповнення форми після вибору підкатегорії: категорія (φ_K) і типові значення.

    Якщо в довіднику підкатегорій сезони не задано (поточний стан), пропонуються типові сезони підкатегорії
    з довідника правил формування образів - того самого, що використовує підбір образів. Формальність і
    утеплення з цього довідника не підставляються.
    """
    try:
        from outfits.services.items import typical_seasons
    except Exception:  # noqa: BLE001
        typical_seasons = None
    order = ["season_spring", "season_summer", "season_autumn", "season_winter"]
    code_of = {"season_spring": "spring", "season_summer": "summer", "season_autumn": "autumn", "season_winter": "winter"}
    table = {}
    for sub in Subcategory.objects.select_related("category"):
        row = sub.phi_a()
        if not row["seasons"] and typical_seasons is not None:
            try:
                typical = typical_seasons(sub)
            except Exception:  # noqa: BLE001
                typical = frozenset()
            row["seasons"] = [f for f in order if code_of[f] in typical]
        table[str(sub.pk)] = row
    return table


@login_required
def home(request):
    """Головна сторінка: користувача переспрямовує до гардероба, адміністратора - до статистики."""
    if request.user.role == ROLE_USER:
        return redirect("wardrobe:item_list")
    if is_system_admin(request.user):
        return redirect("administration:statistics")
    return render(request, "wardrobe/no_wardrobe_role.html", status=200)


@profile_required
def item_list(request):
    """Перелік предметів профілю з фільтрами й сортуванням."""
    # Запам'ятовуємо адресу списку з фільтрами, щоб повертатися на те саме місце після перегляду чи редагування.
    request.session["wardrobe_list_url"] = request.get_full_path()
    filter_form = ItemFilterForm(request.GET or None)
    all_items = _owned_items(request)
    items = filter_form.apply(all_items) if request.GET else all_items
    return render(request, "wardrobe/item_list.html", {
        "items": items,
        "filter_form": filter_form,
        "total_count": all_items.count(),
    })


@profile_required
def item_create(request):
    """Додавання предмета вручну або після аналізу фото.

    Після збереження обчислюється векторне представлення предмета для підбору образів; його збій не скасовує
    збереження. Початкові значення форми: формальність «повсякденний», утеплення «легкий».
    """
    if request.method == "POST":
        form = ItemCreateForm(request.POST, request.FILES, profile=request.profile)
        if form.is_valid():
            item = form.save(profile=request.profile)
            # Подія журналу item_added - після збереження речі; фото, назва й ознаки речі в журнал не потрапляють.
            from administration import journal
            from administration.models import ITEM_ADDED
            journal.record(request.user, ITEM_ADDED)
            messages.success(request, "Предмет додано до гардероба.")
            _compute_embedding(request, item)
            return redirect("wardrobe:item_detail", pk=item.pk)
    else:
        form = ItemCreateForm(initial={"formality_min": 1, "formality_max": 1, "warmth": 1, "use_processed": True},
                              profile=request.profile)
        if not Subcategory.objects.exists():
            messages.warning(request, "Довідник підкатегорій порожній. Заповніть reference_data/subcategories.csv "
                                      "і виконайте python manage.py load_reference_data.")
    return render(request, "wardrobe/item_form.html", {
        "form": form, "mode": "create", "phi_a": _phi_a_table(), "names": _reference_names(),
    })


def _compute_embedding(request, item):
    """Обчислює векторне представлення FashionCLIP предмета для підбору образів; збій не скасовує збереження.

    Без вектора предмет не пропонується в образах, календарі й капсулах, про що користувач отримує повідомлення.
    """
    try:
        from outfits.embeddings import compute_for_item
        compute_for_item(item)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Вектор FashionCLIP не обчислено для предмета %s: %s", item.pk, exc)
        from outfits.services.items import polyvore_type_for
        if polyvore_type_for(item) is None:
            # підкатегорія взагалі не використовується в образах (compute_for_item відмовляє саме з цієї причини)
            messages.info(request, "Річ додано. Її підкатегорія не використовується в підборі образів.")
        else:
            messages.info(request, "Річ додано, але її фото не вдалося опрацювати для підбору образів. Доки цього не "
                                   "зроблено, річ не пропонується в образах, календарі й капсулах. " + REPROCESS_TEXT)


# Підказка, як повторно обчислити вектор (ті самі дії перераховують його для предметів користувача).
REPROCESS_TEXT = ("Фото опрацьовується повторно, коли на сторінці речі ви застосовуєте видалення фону або повертаєте "
                  "початкове фото.")


def _sync_type(item):
    """Оновлює тип предмета для моделі сумісності C після зміни підкатегорії; сам вектор не перераховується."""
    from outfits.services.sync import sync_embedding_type
    return sync_embedding_type(item)


def _report_sync(request, status):
    """Повідомляє користувача про наслідки зміни підкатегорії для підбору образів."""
    from outfits.services import sync
    if status == sync.UNSUPPORTED:
        messages.info(request, "Нова підкатегорія не бере участі в підборі образів, тож річ не пропонуватиметься в образах.")
    elif status == sync.RESEARCH_MISMATCH:
        messages.warning(request, "Цю річ додано імпортом разом із типом для підбору образів. Після зміни підкатегорії "
                                  "цей тип не змінився, тому може їй не відповідати.")
    elif status == sync.NO_EMBEDDING:
        messages.info(request, "Фото цієї речі ще не опрацьовано для підбору, тому вона не пропонується в образах, "
                               "календарі й капсулах. " + REPROCESS_TEXT)


def _back_to_list(request, item=None):
    """Адреса повернення до гардероба: з тими самими фільтрами й прокручуванням до картки речі."""
    url = request.session.get("wardrobe_list_url") or reverse("wardrobe:item_list")
    if not url.startswith("/"):
        url = reverse("wardrobe:item_list")
    return f"{url}#item-{item.pk}" if item is not None else url


def _usage(profile, item):
    """Кількість використань і дата останнього використання - з підтверджених записів історії використання."""
    try:
        from django.db.models import Count, Max
        from outfits.models import WearRecordItem
        return WearRecordItem.objects.filter(profile=profile, item=item).aggregate(
            count=Count("record"), last=Max("record__worn_on"))
    except Exception:  # noqa: BLE001
        return None


def _attributes(item):
    """Характеристики предмета для сторінки перегляду з позначкою джерела (підтверджене чи типове значення)."""
    try:
        from outfits.services.items import describe
        return describe(item)
    except Exception:  # noqa: BLE001
        logger.exception("Не вдалося описати характеристики предмета %s", item.pk)
        return None


@profile_required
def item_detail(request, pk):
    """Сторінка предмета: фото, характеристики, кількість використань, вартість одного використання, статус."""
    from .analytics import cost_per_wear, money
    item = get_object_or_404(_owned_items(request), pk=pk)
    usage = _usage(request.profile, item)
    return render(request, "wardrobe/item_detail.html", {
        "item": item,
        "back_url": _back_to_list(request, item),
        "attributes": _attributes(item),
        "usage": usage,
        # Вартість одного використання: та сама кількість підтверджених використань, що й у рядку «Використано разів».
        "cpw": cost_per_wear(item.cost, usage["count"]) if usage else None,
        "cost_text": money(item.cost) if item.cost is not None else "",
        "status_form": ItemStatusForm(initial={"status": item.status}),
    })


@profile_required
def item_edit(request, pk):
    """Редагування предмета; після зміни підкатегорії оновлюється тип предмета для моделі сумісності."""
    item = get_object_or_404(_owned_items(request), pk=pk)
    if request.method == "POST":
        form = ItemEditForm(request.POST, instance=item)
        if form.is_valid():
            sync_status = None
            with transaction.atomic():
                form.save()
                if "subcategory" in form.changed_data:
                    sync_status = _sync_type(item)
            messages.success(request, "Зміни збережено.")
            _report_sync(request, sync_status)
            return redirect("wardrobe:item_detail", pk=item.pk)
    else:
        form = ItemEditForm(instance=item)
    return render(request, "wardrobe/item_form.html",
                  {"form": form, "mode": "edit", "item": item, "phi_a": _phi_a_table(),
                   "back_url": _back_to_list(request, item)})


@profile_required
@require_POST
def item_change_status(request, pk):
    """Зміна статусу доступності (лише POST)."""
    item = get_object_or_404(_owned_items(request), pk=pk)
    form = ItemStatusForm(request.POST)
    if form.is_valid():
        item.status = form.cleaned_data["status"]
        item.save(update_fields=["status", "updated_at"])
        messages.success(request, "Статус предмета оновлено.")
    else:
        messages.error(request, "Некоректний статус.")
    return redirect("wardrobe:item_detail", pk=item.pk)


@profile_required
def item_delete(request, pk):
    """Видалення предмета з обмеженнями; GET показує сторінку підтвердження, POST видаляє.

    Предмет у складі збереженої капсули або в історії використання захищений (on_delete=PROTECT у CapsuleItem,
    CapsuleOutfitItem і WearRecordItem): видалення завершується ProtectedError, і користувачу пропонується
    змінити статус на «вибув з гардеробу» (для капсул - з їх переліком). Підтверджені плани календаря й рядки
    оцінок зберігаються без посилання на предмет (SET_NULL), векторне представлення і зв'язок з Polyvore
    видаляються разом із предметом (CASCADE).
    """
    item = get_object_or_404(_owned_items(request), pk=pk)
    if request.method == "POST":
        storage = item.original_image.storage
        names = [f.name for f in (item.original_image, item.processed_image) if f]
        try:
            with transaction.atomic():
                item.delete()
                # Файли видаляються лише після успішного видалення запису.
                transaction.on_commit(lambda: [storage.delete(n) for n in names])
        except ProtectedError as exc:
            note = None
            from django.apps import apps
            if apps.is_installed("capsules"):            # капсули: назви й посилання (модуль можна вилучити)
                from capsules.storage import protected_capsules_message
                note = protected_capsules_message(exc)
            messages.error(request, note or ("Предмет має пов'язані записи і не може бути видалений. "
                                             "Змініть його статус на «вибув з гардеробу»."))
            return redirect("wardrobe:item_detail", pk=pk)
        messages.success(request, "Предмет видалено.")
        return redirect(_back_to_list(request))
    return render(request, "wardrobe/item_confirm_delete.html", {"item": item, "retired": STATUS_RETIRED})


@profile_required
def item_photo(request, pk):
    """Видає фото предмета лише власнику; прямих посилань на файли MEDIA немає.

    Параметр v: original - початкове фото, processed - фото без фону, без параметра - вибране для показу.
    """
    item = get_object_or_404(_owned_items(request), pk=pk)
    variant = request.GET.get("v")
    if variant == "original":
        image = item.original_image
    elif variant == "processed":
        image = item.processed_image
    else:
        image = item.image
    if not image:
        raise Http404
    try:
        handle = image.open("rb")
    except FileNotFoundError:
        raise Http404
    content_type = mimetypes.guess_type(image.name)[0] or "application/octet-stream"
    return FileResponse(handle, content_type=content_type)


@profile_required
def profile_parameters(request):
    """Сторінка «Параметри»: основна форма параметрів і окрема форма погодних налаштувань.

    Поле weather_action визначає, яку форму надіслано: save - зберегти погодні налаштування, restore - повернути
    запропоновані значення, відсутнє - основна форма. Профіль - лише поточного користувача; ідентифікатор
    профілю із запиту не приймається.
    """
    form = weather_form = None
    if request.method == "POST":
        action = request.POST.get("weather_action")
        if action == "restore":
            from outfits.services.weather_settings import restore_suggested
            restore_suggested(request.profile)
            # Повідомлення - у самому блоці (WEATHER_NOTICES), без переходу на початок сторінки; стан блоку й позицію
            # прокручування відновлює shafolad.js. Без JavaScript блок просто відкривається розгорнутим.
            return redirect(reverse("wardrobe:profile_parameters") + "?weather=restored")
        if action == "save":
            weather_form = WeatherSettingsForm(request.POST, profile=request.profile)
            if weather_form.is_valid():
                weather_form.save()
                return redirect(reverse("wardrobe:profile_parameters") + "?weather=saved")
        elif action:
            return HttpResponseBadRequest("Невідома дія.")
        else:
            form = ProfileParametersForm(request.POST, profile=request.profile)
            if form.is_valid():
                form.save()
                messages.success(request, "Персональні параметри збережено.")
                return redirect("wardrobe:profile_parameters")
    form = form or ProfileParametersForm(profile=request.profile)
    weather_form = weather_form or WeatherSettingsForm(profile=request.profile)
    notice = WEATHER_NOTICES.get(request.GET.get("weather")) if request.method == "GET" else None
    weather_open = bool(weather_form.errors) or notice is not None                  # після збереження - розгорнуто
    return render(request, "wardrobe/profile_parameters.html",
                  {"form": form, "weather_form": weather_form, "weather_open": weather_open, "weather_notice": notice})


# Повідомлення в блоці погодних налаштувань після переадресації (параметр weather у адресі).
WEATHER_NOTICES = {"saved": "Погодні налаштування збережено.",
                   "restored": "Відновлено запропоновані системою значення погодних параметрів."}


def _reference_names():
    """Назви підкатегорій і кольорів за id - для кнопок пропозицій аналізу у формі без додаткових запитів."""
    return {
        "subcategories": {str(s.pk): f"{s.name} ({s.category.name})"
                          for s in Subcategory.objects.select_related("category")},
        "colors": {str(c.pk): c.name for c in Color.objects.all()},
    }


@profile_required
@require_POST
def item_analyze(request):
    """Аналіз фото з форми додавання: фон, підкатегорія, колір; повертає JSON із пропозиціями.

    Нічого не зберігає в БД: предмет створюється лише після підтвердження форми. Неочікувана помилка повертає
    відповідь 500 з порадою заповнити характеристики вручну.
    """
    uploaded = request.FILES.get("original_image")
    if not uploaded:
        return JsonResponse({"ok": False, "message": "Спочатку виберіть фотографію."}, status=400)
    try:
        sanitized = sanitize_image(uploaded)
    except ValidationError as exc:
        return JsonResponse({"ok": False, "message": " ".join(exc.messages)}, status=400)
    try:
        result = digitization.analyze(request.profile, sanitized)
    except Exception:  # noqa: BLE001
        logger.exception("Аналіз фотографії завершився помилкою")
        return JsonResponse({"ok": False, "message": "Не вдалося проаналізувати фотографію. "
                                                     "Заповніть характеристики вручну."}, status=500)
    token = result["token"]
    payload = {"ok": True, **result,
               "original_url": reverse("wardrobe:analysis_image", args=[token, "original"])}
    if result["background"].get("status") == "ok":
        payload["processed_url"] = reverse("wardrobe:analysis_image", args=[token, "processed"])
    return JsonResponse(payload)


@profile_required
@require_GET
def analysis_image(request, token, kind):
    """Видає тимчасове зображення аналізу лише профілю, який його створив; браузер не кешує відповідь."""
    if kind not in ("original", "processed"):
        raise Http404
    path = digitization.find_file(request.profile.pk, token, kind)
    if path is None:
        raise Http404
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    response = FileResponse(open(path, "rb"), content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    return response


# ---------- Повторне видалення фону для збереженого предмета: лише з підтвердженням користувача ----------

def _replace_processed(item, data_or_none):
    """Замінює або прибирає фото без фону; початкове фото не змінюється. Старий файл видаляється після запису."""
    from django.core.files.base import ContentFile
    import uuid
    old_name = item.processed_image.name if item.processed_image else None
    storage = Item._meta.get_field("processed_image").storage
    if data_or_none is None:
        item.processed_image = None
    else:
        item.processed_image.save(f"{uuid.uuid4().hex}.png", ContentFile(data_or_none), save=False)
    with transaction.atomic():
        item.save(update_fields=["processed_image", "updated_at"])
        if old_name:
            transaction.on_commit(lambda: storage.delete(old_name))
    _refresh_user_embedding(item)


def _refresh_user_embedding(item):
    """Перераховує вектор предмета користувача після зміни вибраного фото.

    Вектор обчислюється з фото без фону, якщо воно є, інакше з початкового. Якщо перерахувати не вдалося,
    попередній вектор видаляється, бо він уже не відповідає фото. Вектори імпортованих предметів пов'язані
    з початковим фото Polyvore і не змінюються.
    """
    from outfits.models import SOURCE_DJANGO
    embedding = getattr(item, "embedding", None)
    if embedding is not None and embedding.source != SOURCE_DJANGO:
        return
    try:
        from outfits.embeddings import compute_for_item
        compute_for_item(item)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Вектор не оновлено для предмета %s: %s", item.pk, exc)
        if embedding is not None:
            embedding.delete()   # не залишаємо вектор, що більше не відповідає фото


@profile_required
@require_POST
def item_background_preview(request, pk):
    """Видаляє фон із початкового фото збереженого предмета й переходить до перегляду результату.

    Результат зберігається лише в тимчасовій папці аналізу; предмет змінюється тільки після підтвердження.
    """
    from PIL import Image
    from .digitization import background, color as color_mod, config as digit_config
    from .digitization.errors import DigitizationFailed, DigitizationUnavailable
    item = get_object_or_404(_owned_items(request), pk=pk)
    try:
        with item.original_image.open("rb") as f:
            image = Image.open(f)
            image.load()
        result = background.remove_background(digitization._limit_size(image))
    except (DigitizationUnavailable, DigitizationFailed) as exc:
        messages.error(request, exc.user_message)
        return redirect("wardrobe:item_detail", pk=pk)
    except OSError:
        messages.error(request, "Не вдалося прочитати початкове фото.")
        return redirect("wardrobe:item_detail", pk=pk)
    import uuid
    token = uuid.uuid4().hex
    folder = digitization.analysis_dir(request.profile.pk, token)
    folder.mkdir(parents=True, exist_ok=True)
    result.save(folder / digitization.PROCESSED, format="PNG", optimize=True)
    # Після POST - перенаправлення на звичайну сторінку перегляду (кнопка «Назад» не надсилає форму повторно).
    return redirect("wardrobe:item_background_review", pk=pk, token=token)


@profile_required
@require_GET
def item_background_review(request, pk, token):
    """Порівняння початкового фото й результату видалення фону з пропозицією кольору за маскою."""
    from PIL import Image
    from .digitization import color as color_mod, config as digit_config
    item = get_object_or_404(_owned_items(request), pk=pk)
    path = digitization.find_file(request.profile.pk, token, "processed")
    if path is None:
        # Сюди потрапляють кнопкою «Назад» після підтвердження: повертаємо до гардероба, а не на крок дії.
        return redirect(_back_to_list(request, item))
    with Image.open(path) as im:
        result = im.convert("RGBA")
    col = color_mod.dominant_color(result, digitization.color_palette(), digit_config.color_clusters(),
                                   digit_config.color_metric())
    suggested = Color.objects.filter(pk=col.ranked_color_ids[0]).first() if col.reliable else None
    response = render(request, "wardrobe/item_background.html", {
        "item": item, "token": token, "suggested_color": suggested,
        "color_message": "" if col.reliable else col.message,
        "processed_url": reverse("wardrobe:analysis_image", args=[token, "processed"]),
    })
    response["Cache-Control"] = "no-store"
    return response


@profile_required
@require_POST
def item_background_apply(request, pk):
    """Зберігає фото без фону та, за потреби, запропонований колір.

    Колір, підтверджений користувачем раніше, замінюється лише за явної позначки «Застосувати цей колір як
    підтверджений»; без неї колір змінюється, тільки якщо поточний не підтверджено (і позначається як
    визначений автоматично).
    """
    from .models import COLOR_SOURCE_AUTO, COLOR_SOURCE_USER
    item = get_object_or_404(_owned_items(request), pk=pk)
    token = request.POST.get("token", "")
    path = digitization.find_file(request.profile.pk, token, "processed")
    if path is None:
        messages.error(request, "Результат видалення фону застарів. Спробуйте ще раз.")
        return redirect("wardrobe:item_detail", pk=pk)
    _replace_processed(item, path.read_bytes())
    color_id = request.POST.get("color")
    if color_id and Color.objects.filter(pk=color_id).exists():
        if not (item.color_id and item.color_source == COLOR_SOURCE_USER) or request.POST.get("color_confirm"):
            item.color_id = int(color_id)
            item.color_source = COLOR_SOURCE_USER if request.POST.get("color_confirm") else COLOR_SOURCE_AUTO
            item.save(update_fields=["color", "color_source", "updated_at"])
    digitization.discard(request.profile.pk, token)
    messages.success(request, "Фото без фону збережено. Початкове фото не змінено.")
    return redirect("wardrobe:item_detail", pk=pk)


@profile_required
@require_POST
def item_background_reset(request, pk):
    """Повертає початкове фото: прибирає фото без фону й перераховує вектор предмета користувача."""
    item = get_object_or_404(_owned_items(request), pk=pk)
    if item.processed_image:
        _replace_processed(item, None)
        messages.success(request, "Повернуто початкове фото.")
    return redirect("wardrobe:item_detail", pk=pk)
