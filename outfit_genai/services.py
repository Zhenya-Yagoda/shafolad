"""Сервіс генеративної візуалізації образів.

Формує склад образу з підписаних даних картки, колаж, текстовий запит і ключ кешування.
Забезпечує резервування спроб, контроль денного ліміту та збереження результатів.

Звернення до Gemini виконується лише в generate() після підтвердження користувача (consent).
Повторна спроба після failed або unknown потребує окремого підтвердження (confirm_retry).
Автоматичні повтори не передбачені.

Готове зображення за поточним або сумісним ключем v2 повертається без нового запиту
та використання ліміту. Повторна генерація після помилки може спричинити додаткові витрати.
"""
from __future__ import annotations

import hashlib
import io
import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from django.core import signing
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from PIL import Image

from accounts.models import Profile
from wardrobe.models import Item

from . import client, collage, conf, prompt, prompt_v2
from .models import STATUS_DONE, STATUS_FAILED, STATUS_PENDING, STATUS_UNKNOWN, GeneratedOutfitImage

MAX_AGE = 7 * 24 * 3600          # строк дії підписаних даних картки, с
log = logging.getLogger(__name__)
# Повідомлення для користувача; технічна причина зберігається в полі error і в журналі сервера.
USER_FAILED = "Не вдалося створити зображення. Спробуйте пізніше."
USER_UNKNOWN = "Сервіс не відповів вчасно. Зачекайте хвилину й натисніть «Перевірити ще раз»."


def user_error(row) -> str:
    if row is None:
        return ""
    return {STATUS_FAILED: USER_FAILED, STATUS_UNKNOWN: USER_UNKNOWN}.get(row.status, "")


class GenaiError(Exception):
    """Повідомлення для користувача; state - стан запису (для вікна), якщо він є."""

    def __init__(self, message, state=None, row=None, api_called=False):
        super().__init__(message)
        self.state, self.row = state, row
        # True - помилка після резервування й запуску спроби генерації (для журналу подій); фактичного надсилання
        # запиту до Gemini не гарантує (наприклад, не встановлено бібліотеку google-genai);
        # False - відмова до запуску спроби (згода, ліміт, незавершена чи непідтверджена повторна спроба).
        self.api_called = api_called


@dataclass
class Prepared:
    items: list            # [(Item, роль)] у порядку колажу
    collage_png: bytes
    prompt: str
    cache_key: str
    jewellery: list = None     # назви дрібних прикрас, які модель може пропустити
    legacy_keys: tuple = ()    # ключі сумісних попередніх версій запиту (готове зображення v2 - без нового запиту)


def card_payload(profile, token: str) -> dict:
    """Ті самі підписані дані картки, що й для оцінювання."""
    from outfits.ratings import SALT
    try:
        payload = signing.loads(token or "", salt=SALT, max_age=MAX_AGE)
    except signing.SignatureExpired as exc:
        raise GenaiError("Рекомендація застаріла (понад 7 днів). Підберіть образи знову.") from exc
    except signing.BadSignature as exc:
        raise GenaiError("Дані рекомендації не пройшли перевірку. Оновіть сторінку.") from exc
    if payload.get("u") != profile.pk:
        raise GenaiError("Ця рекомендація належить іншому профілю.")
    return payload


def prepare(profile, payload) -> Prepared:
    """Колаж і запит без звернення до API. Усі речі мають належати профілю й мати фото, інакше GenaiError.
    Ключ кешування - хеш пікселів колажу (фактичний вміст фото), тексту запиту, моделі, версії шаблону, типу
    манекена, версії колажу та співвідношення сторін."""
    pairs = [(int(pk), str(role)) for pk, role in payload.get("items", [])]
    items = {i.pk: i for i in Item.objects.filter(profile=profile, pk__in=[pk for pk, _ in pairs])
             .select_related("subcategory", "color")}
    if not pairs or len(items) != len({pk for pk, _ in pairs}):
        raise GenaiError("Частини речей цього образу вже немає в гардеробі.")
    ordered = prompt.order_items([(items[pk], role) for pk, role in pairs])
    photos = []
    for item, _ in ordered:
        image = item.image
        if not image:
            raise GenaiError(f"Немає фото речі «{item.subcategory.name}».")
        try:
            with image.open("rb") as fh:
                photo = Image.open(fh)
                photo.load()
        except (FileNotFoundError, OSError) as exc:
            raise GenaiError(f"Не вдалося відкрити фото речі «{item.subcategory.name}».") from exc
        photos.append(photo)
    sheet = collage.build(photos)
    text = prompt.build(ordered)
    fingerprint = collage.fingerprint(sheet)
    key = cache_key(conf.model(), conf.PROMPT_VERSION, prompt.MANNEQUIN_TYPE, conf.COLLAGE_VERSION, conf.ASPECT_RATIO,
                    text, fingerprint)
    legacy = legacy_keys(ordered, photos, sheet, fingerprint)
    return Prepared(ordered, collage.to_png(sheet), text, key,
                    [i.subcategory.name for i in prompt.small_jewellery(ordered)], legacy)


def cache_key(model, prompt_version, mannequin, collage_version, aspect_ratio, text, fingerprint) -> str:
    return hashlib.sha256("|".join([model, prompt_version, mannequin, collage_version, aspect_ratio, text,
                                    fingerprint]).encode("utf-8")).hexdigest()


# Складники ключа зображень v2, крім моделі, тексту й відбитка колажу.
V2_COLLAGE_VERSION = "grid-v1"
V2_ASPECT_RATIO = "3:4"


def legacy_keys(ordered, photos, sheet, fingerprint) -> tuple:
    """Відтворення ключа кешування v2 за поточною моделлю, шаблоном і константами v2 та відбитком колажу.

        Якщо зміни фотографій, характеристик речей або моделі впливають на ключ кешування,
        раніше згенероване зображення не використовується.
        """
    if "v2" not in conf.COMPATIBLE_PROMPT_VERSIONS:
        return ()
    ordered_v2 = prompt_v2.order_items(ordered)
    if [(i.pk, r) for i, r in ordered_v2] != [(i.pk, r) for i, r in ordered]:
        by_pk = {item.pk: photo for (item, _), photo in zip(ordered, photos)}
        fingerprint = collage.fingerprint(collage.build([by_pk[item.pk] for item, _ in ordered_v2]))
    return (cache_key(conf.model(), "v2", prompt_v2.MANNEQUIN_TYPE, V2_COLLAGE_VERSION, V2_ASPECT_RATIO,
                      prompt_v2.build(ordered_v2), fingerprint),)


def _legacy_done(profile, keys):
    """Готове зображення сумісної попередньої версії запиту (тільки читання)."""
    if not keys:
        return None
    return (GeneratedOutfitImage.objects.filter(profile=profile, cache_key__in=list(keys), status=STATUS_DONE,
                                                prompt_version__in=conf.COMPATIBLE_PROMPT_VERSIONS)
            .exclude(image="").order_by("-finished_at", "-pk").first())


def _stale(row) -> bool:
    return row.status == STATUS_PENDING and row.requested_at < timezone.now() - timedelta(
        seconds=2 * conf.timeout_seconds() + 30)


def lookup(profile, key, legacy_keys=()):
    """Стан без звернення до API. key - ключ або Prepared (тоді враховуються й legacy_keys). Порядок: готове за
    поточним ключем -> готове сумісної попередньої версії (v2) -> запис за поточним ключем у будь-якому стані.
    Pending, старший за 2 тайм-аути + 30 с (наприклад, після перезапуску сервера), стає unknown. Запис v2 не
    змінюється."""
    if isinstance(key, Prepared):
        key, legacy_keys = key.cache_key, key.legacy_keys
    row = GeneratedOutfitImage.objects.filter(profile=profile, cache_key=key).first()
    if row is not None and _stale(row):
        GeneratedOutfitImage.objects.filter(pk=row.pk, status=STATUS_PENDING).update(
            status=STATUS_UNKNOWN, error="Генерацію перервано: невідомо, чи запит виконано.")
        row.refresh_from_db()
    if row is not None and row.status == STATUS_DONE and row.image:
        return row
    return _legacy_done(profile, legacy_keys) or row


def used_today(profile) -> int:
    """Зарезервовані спроби профілю за сьогодні (сума attempts_on_day записів зі спробою сьогодні)."""
    today = timezone.localdate()
    return GeneratedOutfitImage.objects.filter(profile=profile, last_attempt_on=today).aggregate(
        n=Sum("attempts_on_day"))["n"] or 0


def snapshot(items) -> list:
    return [{"pk": item.pk, "role": role, "subcategory": item.subcategory.name,
             "color": item.color.name if item.color else ""} for item, role in items]


def reserve(profile, key, *, confirm_retry: bool, items=None, legacy_keys=()):
    """Атомарна перевірка кешу, стану попередньої спроби та денного ліміту.

        Повертає пару (запис, ознака резервування). Блокування рядка профілю та обмеження унікальності
        запобігають одночасному резервуванню спроб з однаковим ключем.

        Готове зображення за сумісним ключем (legacy_keys) має пріоритет над незавершеним або невдалим
        записом за поточним ключем і повертається без нового запиту та використання ліміту.

        Повтор після failed або unknown, зокрема застарілого pending, потребує confirm_retry
        та зараховується до денного ліміту під час резервування.
        """
    with transaction.atomic():
        Profile.objects.select_for_update().get(pk=profile.pk)
        row = GeneratedOutfitImage.objects.select_for_update().filter(profile=profile, cache_key=key).first()
        if row is not None and _stale(row):
            row.status, row.error = STATUS_UNKNOWN, "Генерацію перервано: невідомо, чи запит виконано."
        if row is not None and row.status == STATUS_DONE and row.image:
            return row, False
        legacy = _legacy_done(profile, legacy_keys)
        if legacy is not None:
            return legacy, False
        if row is not None and row.status == STATUS_PENDING:
            raise GenaiError("Це зображення вже створюється. Зачекайте й перевірте ще раз.", STATUS_PENDING, row)
        if row is not None and row.status in (STATUS_FAILED, STATUS_UNKNOWN) and not confirm_retry:
            raise GenaiError("Попередня спроба не вдалася. Підтвердьте повторну спробу: вона зарахується до "
                             "денного ліміту.", row.status, row)
        limit = conf.daily_limit()
        if used_today(profile) >= limit:
            raise GenaiError(f"На сьогодні досягнуто ліміту нових зображень ({limit}). Збережені зображення "
                             "переглядати можна.", row.status if row else None, row)
        now, today = timezone.now(), timezone.localdate()
        if row is None:
            row = GeneratedOutfitImage(profile=profile, cache_key=key)
        row.model, row.prompt_version = conf.model(), conf.PROMPT_VERSION
        row.status, row.error, row.requested_at, row.finished_at = STATUS_PENDING, "", now, None
        row.attempts += 1
        row.attempts_on_day = (row.attempts_on_day if row.last_attempt_on == today else 0) + 1
        row.last_attempt_on = today
        if items is not None:
            row.items = items
        try:
            with transaction.atomic():
                row.save()
        except IntegrityError as exc:                 # паралельний запит устиг створити рядок
            raise GenaiError("Це зображення вже створюється. Зачекайте й перевірте ще раз.", STATUS_PENDING) from exc
        return row, True


def _finish(row, **fields):
    for name, value in fields.items():
        setattr(row, name, value)
    row.finished_at = timezone.now()
    row.save()
    return row


def generate(profile, payload, *, consent: bool, confirm_retry: bool = False, prepared=None):
    """Повертає пару (запис, згенеровано_зараз), де True означає нову генерацію, False - готовий результат із кешу.

        Звернення до API виконується після підтвердження (consent) та резервування спроби.
        Помилки клієнта й некоректні зображення обробляються через GenaiError(api_called=True)
        зі станом failed або unknown. Помилки медіасховища та збереження результату так не обробляються.
        """
    if not conf.enabled():
        raise GenaiError("Генеративну візуалізацію вимкнено: не задано GEMINI_API_KEY.")
    if not consent:
        raise GenaiError("Підтвердьте передачу фото речей у Google.")
    prep = prepared or prepare(profile, payload)
    row, reserved = reserve(profile, prep.cache_key, confirm_retry=confirm_retry, items=snapshot(prep.items),
                            legacy_keys=prep.legacy_keys)
    if not reserved:
        return row, False
    started = time.monotonic()
    try:
        result = client.generate(api_key=conf.api_key(), model=row.model, collage_png=prep.collage_png,
                                 prompt=prep.prompt, aspect_ratio=conf.ASPECT_RATIO, timeout_s=conf.timeout_seconds())
    except client.GenaiFailed as exc:
        _finish(row, status=STATUS_FAILED, error=str(exc)[:300], duration_ms=int((time.monotonic() - started) * 1000))
        log.warning("Gemini: помилка генерації (запис %s): %s", row.pk, exc)
        raise GenaiError(USER_FAILED, STATUS_FAILED, row, api_called=True) from exc
    except Exception as exc:                          # noqa: BLE001 - тайм-аут, обрив, непередбачене
        message = str(exc) if isinstance(exc, client.GenaiUnknown) else \
            "Непередбачена помилка під час звернення до сервісу: невідомо, чи запит виконано."
        _finish(row, status=STATUS_UNKNOWN, error=message[:300], duration_ms=int((time.monotonic() - started) * 1000))
        log.warning("Gemini: невідомий результат (запис %s): %r", row.pk, exc)
        raise GenaiError(USER_UNKNOWN, STATUS_UNKNOWN, row, api_called=True) from exc
    try:
        image = Image.open(io.BytesIO(result.image))
        image.load()
        buf = io.BytesIO()
        image.save(buf, format="PNG")
    except OSError as exc:
        _finish(row, status=STATUS_FAILED, error="Сервіс повернув пошкоджене зображення.")
        raise GenaiError(USER_FAILED, STATUS_FAILED, row, api_called=True) from exc
    if row.image:
        row.image.delete(save=False)
    row.image.save(f"{row.cache_key}.png", ContentFile(buf.getvalue()), save=False)
    _finish(row, status=STATUS_DONE, error="", duration_ms=int((time.monotonic() - started) * 1000),
            input_tokens=result.input_tokens, output_tokens=result.output_tokens)
    return row, True
