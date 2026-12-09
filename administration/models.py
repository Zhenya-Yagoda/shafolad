"""Журнал системних подій: технічні факти виконання функцій для агрегованих метрик адміністратора.

SystemEvent - подія користувача (одна фактична операція), SystemEventJournal - технічні метадані самого журналу.
Подія не містить email, фото, ідентифікаторів речей, складу образів чи капсул, подій календаря й балів оцінок.
Користувач представлений псевдонімом user_ref = HMAC-SHA-256 від User.pk (administration/journal.py); це
псевдонімізація, а не анонімізація, тож псевдонім і ключ також потребують захисту. details може містити
структурований знімок ознак запуску рекомендацій (умови події, класи погоди, ознаки правил підбору й показаних
образів) без ідентифікаторів речей. Допустимі пари тип - результат закріплено обмеженнями БД нижче.
"""
from django.db import models
from django.db.models import Q

# Запуски алгоритмів: мають результат, кількості й тривалість.
OUTFITS_RUN = "outfits_run"
CALENDAR_RUN = "calendar_run"
CAPSULE_RUN = "capsule_run"
# Запит користувача на ШІ-візуалізацію образу (outfit_genai.views.journal_genai): success і error - зарезервовані
# спроби, відображені в журналі, а не підтверджені звернення до Gemini чи витрати.
GENAI_REQUESTED = "genai_requested"
# Збереження (запис створюється лише після підтвердженого збереження).
ITEM_ADDED = "item_added"
WEAR_RECORDED = "wear_recorded"
OUTFIT_RATING_SAVED = "outfit_rating_saved"
CAPSULE_RATING_SAVED = "capsule_rating_saved"
CAPSULE_SAVED = "capsule_saved"
PLAN_CONFIRMED = "plan_confirmed"

ACTION_CHOICES = [
    (OUTFITS_RUN, "Підбір образів («Образи»)"),
    (CALENDAR_RUN, "Підбір для групи подій календаря"),
    (CAPSULE_RUN, "Формування капсули"),
    (GENAI_REQUESTED, "Запит ШІ-візуалізації образу"),
    (ITEM_ADDED, "Додано річ"),
    (WEAR_RECORDED, "Створено запис використання"),
    (OUTFIT_RATING_SAVED, "Збережено оцінку образу"),
    (CAPSULE_RATING_SAVED, "Збережено оцінку капсули"),
    (CAPSULE_SAVED, "Збережено капсулу"),
    (PLAN_CONFIRMED, "Підтверджено образ календаря"),
]
RUN_ACTIONS = (OUTFITS_RUN, CALENDAR_RUN, CAPSULE_RUN)
RATING_ACTIONS = (OUTFIT_RATING_SAVED, CAPSULE_RATING_SAVED)
REPLACEABLE_ACTIONS = (CAPSULE_SAVED, PLAN_CONFIRMED)
SIMPLE_ACTIONS = (ITEM_ADDED, WEAR_RECORDED)

# Результати (узгоджений словник; допустимі пари тип-результат закріплені обмеженням у БД).
SUCCESS, EMPTY, ERROR, REJECTED = "success", "empty", "error", "rejected"
REUSED = "reused"
CREATED, UPDATED, REPLACED = "created", "updated", "replaced"
RUN_OUTCOMES = (SUCCESS, EMPTY, ERROR, REJECTED)
GENAI_OUTCOMES = (SUCCESS, REUSED, REJECTED, ERROR)
RATING_OUTCOMES = (CREATED, UPDATED)
REPLACE_OUTCOMES = (CREATED, REPLACED)
OUTCOME_CHOICES = [(v, v) for v in (SUCCESS, EMPTY, ERROR, REJECTED, REUSED, CREATED, UPDATED, REPLACED)]


class SystemEvent(models.Model):
    user_ref = models.CharField("псевдонім користувача (HMAC-SHA-256)", max_length=64)
    action_type = models.CharField("тип дії", max_length=32, choices=ACTION_CHOICES)
    occurred_at = models.DateTimeField("час події (завершення операції)")
    outcome = models.CharField("результат", max_length=16, choices=OUTCOME_CHOICES, null=True, blank=True)
    requested_count = models.PositiveSmallIntegerField("запитано образів", null=True, blank=True)
    returned_count = models.PositiveSmallIntegerField("отримано образів", null=True, blank=True)
    duration_ms = models.PositiveIntegerField("тривалість, мс", null=True, blank=True)
    batch_id = models.CharField("пакет календарного підбору", max_length=32, null=True, blank=True)
    # Лише capsule_run із результатом success / empty: фактичне UniversalResult.fully_covered (усі вимоги капсули
    # виконано: N різних образів, кожна погодна й ситуаційна умова, особливі виходи, обов'язкові аксесуари).
    requirements_met = models.BooleanField("усі вимоги капсули виконано", null=True, blank=True)
    # Відбиток ключа HMAC, яким сформовано user_ref саме цієї події (журнал.key_fingerprint). Метрики беруть лише
    # події з відбитком поточного запуску журналу, тож події до й після зміни ключа не змішуються.
    key_fingerprint = models.CharField("відбиток ключа HMAC", max_length=16)
    # Версіонований знімок ознак запуску для аналітики правил підбору ({"v": ..., "kind": "outfits" | "capsule", ...}):
    # outfits_run із результатом success / empty (outfits/services/context_snapshot.py) і capsule_run із результатом
    # success (context_analytics.capsule_details). Інші події й події без знімка - NULL.
    details = models.JSONField("ознаки контексту запуску", null=True, blank=True)

    class Meta:
        verbose_name = "системна подія"
        verbose_name_plural = "системні події"
        indexes = [
            models.Index(fields=["action_type", "occurred_at"], name="sysevent_action_time"),
            models.Index(fields=["user_ref", "occurred_at"], name="sysevent_user_time"),
        ]
        constraints = [
            models.CheckConstraint(
                name="sysevent_outcome_matches_action",
                condition=(Q(action_type__in=RUN_ACTIONS, outcome__in=RUN_OUTCOMES)
                           | Q(action_type=GENAI_REQUESTED, outcome__in=GENAI_OUTCOMES)
                           | Q(action_type__in=RATING_ACTIONS, outcome__in=RATING_OUTCOMES)
                           | Q(action_type__in=REPLACEABLE_ACTIONS, outcome__in=REPLACE_OUTCOMES)
                           | Q(action_type__in=SIMPLE_ACTIONS, outcome__isnull=True)),
            ),
            models.CheckConstraint(
                name="sysevent_measures_only_for_runs",
                condition=Q(action_type__in=RUN_ACTIONS) | Q(requested_count__isnull=True, returned_count__isnull=True,
                                                            duration_ms__isnull=True),
            ),
            models.CheckConstraint(
                name="sysevent_returned_le_requested",
                condition=Q(returned_count__isnull=True) | Q(requested_count__isnull=True)
                | Q(returned_count__lte=models.F("requested_count")),
            ),
            models.CheckConstraint(
                name="sysevent_batch_only_calendar",
                condition=Q(batch_id__isnull=True) | Q(action_type=CALENDAR_RUN, batch_id__regex=r"^[0-9a-f]{32}$"),
            ),
            models.CheckConstraint(name="sysevent_user_ref_hex", condition=Q(user_ref__regex=r"^[0-9a-f]{64}$")),
            models.CheckConstraint(name="sysevent_key_fingerprint_hex",
                                   condition=Q(key_fingerprint__regex=r"^[0-9a-f]{16}$")),
            # requirements_met задано тоді й лише тоді, коли капсулу сформовано (success / empty)
            models.CheckConstraint(
                name="sysevent_requirements_met_only_capsule_result",
                condition=(Q(action_type=CAPSULE_RUN, outcome__in=(SUCCESS, EMPTY), requirements_met__isnull=False)
                           | (Q(requirements_met__isnull=True)
                              & ~Q(action_type=CAPSULE_RUN, outcome__in=(SUCCESS, EMPTY)))),
            ),
            # повне виконання вимог включає вимогу «N різних образів»: тоді отримано рівно N
            models.CheckConstraint(
                name="sysevent_requirements_met_full",
                condition=~Q(requirements_met=True) | Q(outcome=SUCCESS, returned_count=models.F("requested_count")),
            ),
        ]

    def __str__(self):
        return f"{self.action_type} {self.outcome or ''} {self.occurred_at:%Y-%m-%d %H:%M}"


class SystemEventJournal(models.Model):
    """Технічні метадані журналу (один рядок, id=1). Не подія користувача.

    started_at - момент, коли оператор явно запустив журналювання командою `system_events start` (ключ HMAC
    перевірено). Нові події записуються лише після цього; метрики беруть лише події, не раніші за started_at.
    key_fingerprint - відбиток ключа HMAC (не сам ключ): якщо поточний ключ має інший відбиток, журналювання
    припиняється після оновлення кешу стану (journal.journal_state), бо інакше user_ref тих самих користувачів став
    би іншим; події з іншим відбитком не входять до спостереження. retained_from - нижня часова межа спостереження
    після очищення старих подій (`system_events purge`); метрики не беруть подій, раніших за неї."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    started_at = models.DateTimeField("початок спостереження")
    key_fingerprint = models.CharField("відбиток ключа HMAC", max_length=16)
    retained_from = models.DateTimeField("події зберігаються з", null=True, blank=True)

    class Meta:
        verbose_name = "метадані журналу подій"
        constraints = [models.CheckConstraint(name="sysevent_journal_single_row", condition=Q(id=1))]
