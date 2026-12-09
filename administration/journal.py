"""Реєстрація системних подій. Один виклик record() відповідає одній операції застосунку.

Умови запису:
- SYSTEM_EVENT_HMAC_KEY містить щонайменше 32 символи;
- журнал активовано командою python manage.py system_events start;
- відбиток поточного ключа збігається зі збереженим.

Неактивність журналу не перешкоджає виконанню операцій користувача.
Причини неактивності реєструються в журналі Python (shafolad.journal) без персональних даних.

Запис подій виконується через transaction.on_commit після підтвердження транзакції,
а поза транзакцією - одразу. У разі відкату транзакції подія не зберігається.
Помилки БД (DatabaseError) журналюються без переривання основної операції.
Інші винятки всередині _write не перехоплюються.

Псевдонімізація користувачів: user_ref = HMAC-SHA-256(ключ, "user:<User.pk>").
За незмінного ключа псевдонім користувача залишається сталим між запитами та перезапусками.
Ключ зберігається в налаштуваннях, у БД зберігається лише його відбиток.
Зіставлення псевдонімів з обліковими записами для розрахунку метрики активації
виконується в оперативній пам'яті. Адміністратору доступні лише агреговані показники.

Псевдонімізація не є анонімізацією, оскільки події одного користувача залишаються пов'язаними.
"""
import hashlib
import hmac
import logging
import re
import time
import uuid

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from . import models as m

log = logging.getLogger("shafolad.journal")

MIN_KEY_LENGTH = 32
STATE_TTL_SECONDS = 60
BATCH_RE = re.compile(r"^[0-9a-f]{32}$")
_KEY_CHECK = b"shafolad:system-event:key-check"

_state = {"checked": 0.0, "active": False, "reason": ""}
_warned = set()


# ---------------------------------------------------------------- ключ і псевдонімізація
def hmac_key() -> bytes | None:
    """Ключ із settings.SYSTEM_EVENT_HMAC_KEY у UTF-8 або None, якщо рядок коротший за MIN_KEY_LENGTH символів."""
    key = getattr(settings, "SYSTEM_EVENT_HMAC_KEY", "") or ""
    return key.encode("utf-8") if len(key) >= MIN_KEY_LENGTH else None


def user_ref(user_pk, key: bytes | None = None) -> str:
    key = key or hmac_key()
    if key is None:
        raise RuntimeError("SYSTEM_EVENT_HMAC_KEY не задано або закороткий.")
    return hmac.new(key, f"user:{int(user_pk)}".encode(), hashlib.sha256).hexdigest()


def key_fingerprint(key: bytes) -> str:
    """Відбиток для перевірки, що ключ не змінено: перші 16 шістнадцяткових символів HMAC-SHA-256 від сталого рядка.
    Сам ключ не зберігається; за незмінного ключа відбиток однаковий."""
    return hmac.new(key, _KEY_CHECK, hashlib.sha256).hexdigest()[:16]


def new_batch_id() -> str:
    """Ідентифікатор пакета календарного підбору (uuid4, 32 шістнадцяткові символи): спільний для подій
    calendar_run одного запуску підбору (натискання «Підібрати образи») на сторінці дня або кількох днів; на сторінці
    кількох днів одному запуску відповідають кілька HTTP-запитів зі спільним batch_id. Персональних даних немає."""
    return uuid.uuid4().hex


def clean_batch_id(value) -> str | None:
    return value if isinstance(value, str) and BATCH_RE.match(value) else None


# ---------------------------------------------------------------- стан журналу
def reset_state():
    """Скидання кешу стану й попереджень у поточному процесі (після start / purge і в тестах). Інші процеси
    перечитують стан після спливу STATE_TTL_SECONDS."""
    _state.update(checked=0.0, active=False, reason="")
    _warned.clear()


def journal_state():
    """Перевірка активності журналу. Повертає пару (активний, причина).

        Результат кешується на STATE_TTL_SECONDS, тому зміни стану журналу або ключа
        в іншому процесі враховуються із затримкою.
        Відбиток події обчислюється за поточним ключем, тому записи з невідповідним
        відбитком виключаються з observed_events.
        """
    now = time.monotonic()
    if _state["checked"] and now - _state["checked"] < STATE_TTL_SECONDS:
        return _state["active"], _state["reason"]
    key = hmac_key()
    if key is None:
        active, reason = False, "SYSTEM_EVENT_HMAC_KEY не задано або коротший за 32 символи"
    else:
        meta = m.SystemEventJournal.objects.filter(pk=1).first()
        if meta is None:
            active, reason = False, "журнал не запущено (python manage.py system_events start)"
        elif meta.key_fingerprint != key_fingerprint(key):
            active, reason = False, "ключ SYSTEM_EVENT_HMAC_KEY не збігається з ключем, з яким журнал запущено"
        else:
            active, reason = True, ""
    _state.update(checked=now, active=active, reason=reason)
    return active, reason


def _warn_once(reason):
    if reason not in _warned:
        _warned.add(reason)
        log.warning("Журнал системних подій неактивний: %s. Події не записуються.", reason)


# ---------------------------------------------------------------- запис
def _write(fields):
    """Колбек transaction.on_commit: створює подію; DatabaseError лише записується в logger.error."""
    try:
        m.SystemEvent.objects.create(**fields)
    except DatabaseError as exc:
        log.error("Системну подію %s не записано: %s", fields.get("action_type"), type(exc).__name__)


def record(user, action_type, *, outcome=None, requested=None, returned=None, duration_ms=None, batch_id=None,
           requirements_met=None, details=None):
    """Реєстрація однієї операції застосунку. user - обліковий запис, використовується лише pk.

        True - запис заплановано через transaction.on_commit, але його збереження не гарантоване.
        False - журнал неактивний або виникла помилка підготовки запису.

        key_fingerprint відповідає ключу, використаному для обчислення user_ref.
        batch_id зберігається лише для calendar_run за коректного формату,
        details - лише для outfits_run і capsule_run.
        """
    try:
        active, reason = journal_state()
        if not active:
            _warn_once(reason)
            return False
        key = hmac_key()
        if key is None:
            _warn_once("SYSTEM_EVENT_HMAC_KEY не задано або коротший за 32 символи")
            return False
        fields = {
            "user_ref": user_ref(user.pk, key),
            "key_fingerprint": key_fingerprint(key),
            "requirements_met": requirements_met,
            "action_type": action_type,
            "occurred_at": timezone.now(),
            "outcome": outcome,
            "requested_count": requested,
            "returned_count": returned,
            "duration_ms": duration_ms,
            "batch_id": clean_batch_id(batch_id) if action_type == m.CALENDAR_RUN else None,
            # Знімок ознак запуску для аналітики правил підбору (версіонований JSON) - лише outfits_run і
            # capsule_run; без ідентифікаторів речей.
            "details": details if action_type in (m.OUTFITS_RUN, m.CAPSULE_RUN) else None,
        }
        transaction.on_commit(lambda: _write(fields))
        return True
    except Exception as exc:  # noqa: BLE001 - аналітика не має ламати операцію користувача
        log.error("Системну подію %s не записано: %s", action_type, type(exc).__name__)
        return False


def observed_events():
    """Вибірка подій актуального періоду спостереження для розрахунку журнальних метрик.

        Враховуються події з відбитком ключа запуску журналу та часом не раніше started_at
        і retained_from (після очищення). Верхня часова межа не встановлюється.
        Відповідність поточному ключу налаштувань не перевіряється.

        Повертає (queryset, метадані), якщо журнал запущено, інакше - (порожній queryset, None).
        """
    meta = m.SystemEventJournal.objects.filter(pk=1).first()
    if meta is None:
        return m.SystemEvent.objects.none(), None
    qs = m.SystemEvent.objects.filter(key_fingerprint=meta.key_fingerprint, occurred_at__gte=meta.started_at)
    if meta.retained_from is not None:
        qs = qs.filter(occurred_at__gte=meta.retained_from)
    return qs, meta


def elapsed_ms(started: float) -> int:
    """Тривалість від time.perf_counter() до зараз, цілі мілісекунди."""
    return max(0, round((time.perf_counter() - started) * 1000))


# ---------------------------------------------------------------- запуски алгоритмів
def run_outcome(returned: int | None, failed: bool) -> str:
    if failed:
        return m.ERROR
    return m.SUCCESS if returned else m.EMPTY


def calendar_runner(user, batch_id=None):
    """Обгортка run_group для plan_day (параметр run_group). Одиниця спостереження - один фактичний виклик
    run_group (підбір для однієї групи подій) = одна подія calendar_run, а не день, подія календаря чи натискання
    кнопки. batch_id об'єднує виклики одного запуску підбору «Підібрати образи» (new_batch_id).

    duration_ms охоплює лише виклик run_group, включно з першим завантаженням модуля підбору, якщо воно
    трапилось у цьому виклику; побудова умов події, отримання прогнозу погоди в plan_day і формування сторінки
    не вимірюються. requested - top_n цього виклику (за замовчуванням TOP_N з day_outfits), returned - кількість
    образів групи; для status=error і для винятку returned порожній. Виняток run_group записується як error
    і передається далі."""
    batch_id = clean_batch_id(batch_id)

    def runner(profile, events, **kwargs):
        from outfits.services import day_outfits
        requested = kwargs.get("top_n", day_outfits.TOP_N)
        started = time.perf_counter()
        try:
            result = day_outfits.run_group(profile, events, **kwargs)
        except Exception:
            record(user, m.CALENDAR_RUN, outcome=m.ERROR, requested=requested, duration_ms=elapsed_ms(started),
                   batch_id=batch_id)
            raise
        duration = elapsed_ms(started)
        failed = result.status == day_outfits.STATUS_ERROR
        returned = None if failed else len(result.outfits)
        record(user, m.CALENDAR_RUN, outcome=run_outcome(returned, failed), requested=requested,
               returned=returned, duration_ms=duration, batch_id=batch_id)
        return result

    return runner
