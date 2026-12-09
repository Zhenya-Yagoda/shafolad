"""Розрахунок журнальних метрик за подіями SystemEvent без зміни даних.

Джерело даних - journal.observed_events(). Початок спостереження obs_start визначається
як max(started_at, retained_from). Статистика за іншими таблицями обчислюється в administration.stats.

Часові вікна:
- період N днів - від початку дня (сьогодні - (N-1)) до now;
- увесь час - від obs_start до now;
- ефективне вікно - від max(початок періоду, obs_start) до now.
Якщо вибраний період спостерігався не повністю, показники позначаються як часткові.

Метрики:
- WAU - кількість різних активних користувачів за останні 7 календарних днів,
  незалежно від вибраного періоду. Враховуються події з будь-яким результатом.
- Активація - частка користувачів когорти, які виконали успішний підбір протягом
  7 діб після реєстрації. Когорта охоплює користувачів, зареєстрованих не раніше obs_start,
  чиє вікно активації завершилося у вибраному періоді.
- S(тип) = success / (success + empty + error).
- Частка капсул з усіма виконаними вимогами = кількість requirements_met=True /
  (success + empty + error).
- Q(тип) = Σ min(returned, requested) / Σ requested за подіями success і empty.
- P95(тип) = x_(⌈0,95·n⌉), метод найближчого рангу за тривалостями success і empty.
  Обчислюється за умови n >= P95_MIN_N.
- Медіана та максимум тривалості - за тією самою вибіркою без обмеження мінімального n.
- P_f - частка активних користувачів, які зверталися до відповідної функції у вибраному вікні,
  незалежно від результату операції.
- Оцінювання - кількість подій created та updated.
- ШІ-візуалізація - кількість подій genai_requested за результатами.
  api_calls = success + error, тобто зарезервовані спроби, зафіксовані в журналі.

За нульового знаменника або відсутності даних повертається None, а не 0.
За неповного 7-денного вікна обчислюється лише часткове значення WAU.
За відсутності або невідповідності ключа HMAC повні WAU та активація не обчислюються.
"""
import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from django.db.models import Count, Q
from django.utils import timezone

from accounts.models import ROLE_USER, User

from . import journal
from . import models as m
from .stats import PERIODS, normalize_period

# Події активності для WAU і знаменника P_f: усі зафіксовані змістовні дії користувача (кожен тип журналу -
# це дія, яку користувач ініціював: запуск підбору, формування, збереження, оцінка, запис використання, запит ШІ).
ACTIVITY_ACTIONS = (m.OUTFITS_RUN, m.CALENDAR_RUN, m.CAPSULE_RUN, m.GENAI_REQUESTED, m.ITEM_ADDED, m.WEAR_RECORDED,
                    m.OUTFIT_RATING_SAVED, m.CAPSULE_RATING_SAVED, m.CAPSULE_SAVED, m.PLAN_CONFIRMED)
# Функції для P_f: користувач «використав функцію», якщо в журналі є хоча б одна з цих подій.
FUNCTIONS = (
    ("outfits", "Підбір образів", (m.OUTFITS_RUN,)),
    ("capsules", "Капсули", (m.CAPSULE_RUN, m.CAPSULE_SAVED)),
    ("calendar", "Календарне планування", (m.CALENDAR_RUN, m.PLAN_CONFIRMED)),
)
# Успішна рекомендація для активації: success одного з трьох запусків підсистеми рекомендацій («Образи»,
# капсули, планування на період) - у кожному випадку користувач отримав щонайменше один сформований
# образ. Окремо - строгий варіант лише для сторінки «Образи».
ACTIVATION_ACTIONS = (m.OUTFITS_RUN, m.CALENDAR_RUN, m.CAPSULE_RUN)
ACTIVATION_DAYS = 7
RUN_TYPES = (
    (m.OUTFITS_RUN, "Підбір образів", "запуск сторінки «Образи»", 5000),
    (m.CALENDAR_RUN, "Календар: одна група подій", "виклик підбору для однієї групи подій", None),
    (m.CAPSULE_RUN, "Формування капсули", "запуск формування капсули", 15000),
)
P95_MIN_N = 20


@dataclass
class Window:
    start: datetime | None          # None - журнал не запущено
    end: datetime
    requested_start: datetime | None
    complete: bool                  # період повністю спостерігався і журнал зараз записує події
    covers_period: bool = True      # початок періоду не раніше початку спостереження


@dataclass
class JournalMetrics:
    available: bool
    reason: str = ""
    started_at: datetime | None = None
    retained_from: datetime | None = None
    obs_start: datetime | None = None
    window: Window | None = None
    recording: bool = True          # журнал зараз записує нові події (ключ задано й збігається)
    recording_reason: str = ""
    wau: dict = field(default_factory=dict)
    activation: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    runs: list = field(default_factory=list)
    ratings: dict = field(default_factory=dict)
    genai: dict = field(default_factory=dict)
    p95_min_n: int = P95_MIN_N


def share(num, den):
    return None if not den else num / den


def percent_text(value):
    return None if value is None else f"{value * 100:.1f}".replace(".", ",") + " %"


def p95_nearest_rank(values):
    """95-й перцентиль методом найближчого рангу: x_(k), k = ⌈0,95·n⌉ (1-based) у впорядкованій вибірці."""
    if not values:
        return None
    xs = sorted(values)
    return xs[math.ceil(0.95 * len(xs)) - 1]


def median(values):
    """Стандартна медіана: центральне значення (непарне n) або середнє двох центральних (парне n)."""
    return statistics.median(values) if values else None


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def build(period="30", now=None) -> JournalMetrics:
    period = normalize_period(period)
    now = now or timezone.now()
    observed, meta = journal.observed_events()
    if meta is None:
        return JournalMetrics(False, "Журнал подій не запущено: журнальні показники ще не накопичуються.")
    obs_start = max(meta.started_at, meta.retained_from) if meta.retained_from else meta.started_at
    jm = JournalMetrics(True, started_at=meta.started_at, retained_from=meta.retained_from, obs_start=obs_start)
    key = journal.hmac_key()
    key_ok = key is not None and journal.key_fingerprint(key) == meta.key_fingerprint
    if not key_ok:
        jm.recording = False
        jm.recording_reason = ("ключ SYSTEM_EVENT_HMAC_KEY не задано" if key is None else
                               "ключ SYSTEM_EVENT_HMAC_KEY не збігається з ключем, з яким журнал запущено")

    today = timezone.localtime(now).date()
    days = PERIODS[period]
    requested = _day_start(today - timedelta(days=days - 1)) if days else None
    start = max(requested, obs_start) if requested else obs_start
    covers = requested is None or requested >= obs_start
    jm.window = Window(start, now, requested, covers and key_ok, covers)
    events = observed.filter(occurred_at__gte=start, occurred_at__lte=now)

    # ---------------------------------------------------------------- WAU (останні 7 календарних днів)
    wau_start = _day_start(today - timedelta(days=6))
    wau_complete = wau_start >= obs_start and key_ok
    wau_events = observed.filter(action_type__in=ACTIVITY_ACTIONS, occurred_at__gte=max(wau_start, obs_start),
                                 occurred_at__lte=now)
    wau_users = wau_events.values("user_ref").distinct().count()
    jm.wau = {"complete": wau_complete, "start": wau_start, "value": wau_users if wau_complete else None,
              "partial_value": None if wau_complete else wau_users,
              "partial_start": None if wau_complete else obs_start}

    # ---------------------------------------------------------------- використання функцій (P_f)
    active = events.filter(action_type__in=ACTIVITY_ACTIONS).values("user_ref").distinct().count()
    funcs = []
    for code, label, actions in FUNCTIONS:
        n = events.filter(action_type__in=actions).values("user_ref").distinct().count()
        funcs.append({"code": code, "label": label, "users": n, "share": share(n, active),
                      "share_text": percent_text(share(n, active))})
    jm.usage = {"active": active, "functions": funcs}

    # ---------------------------------------------------------------- активація
    jm.activation = _activation(observed, obs_start, requested, now, key, key_ok)

    # ---------------------------------------------------------------- S, Q, P95 за типами запусків
    for action, label, unit, bound in RUN_TYPES:
        qs = events.filter(action_type=action)
        c = qs.aggregate(success=Count("pk", filter=Q(outcome=m.SUCCESS)), empty=Count("pk", filter=Q(outcome=m.EMPTY)),
                         error=Count("pk", filter=Q(outcome=m.ERROR)), rejected=Count("pk", filter=Q(outcome=m.REJECTED)),
                         full=Count("pk", filter=Q(requirements_met=True)),
                         partial=Count("pk", filter=Q(outcome=m.SUCCESS, requirements_met=False)))
        denom = c["success"] + c["empty"] + c["error"]
        counted = list(qs.filter(outcome__in=(m.SUCCESS, m.EMPTY), requested_count__isnull=False,
                                 returned_count__isnull=False).values_list("requested_count", "returned_count"))
        q_den = sum(r for r, _ in counted)
        q_num = sum(min(ret, r) for r, ret in counted)
        durations = list(qs.filter(outcome__in=(m.SUCCESS, m.EMPTY), duration_ms__isnull=False)
                         .values_list("duration_ms", flat=True))
        n_dur = len(durations)
        p95 = p95_nearest_rank(durations) if n_dur >= P95_MIN_N else None
        run = {"action": action, "label": label, "unit": unit, "bound_ms": bound, **c, "runs": denom,
               "s": share(c["success"], denom), "q": share(q_num, q_den), "q_n": len(counted),
               "q_requested": q_den, "q_returned": q_num, "p95_ms": p95, "p95_n": n_dur,
               "max_ms": max(durations) if durations else None,
               "median_ms": median(durations)}
        run["s_text"], run["q_text"] = percent_text(run["s"]), percent_text(run["q"])
        if action == m.CAPSULE_RUN:
            run["full_share"] = share(c["full"], denom)
            run["full_text"] = percent_text(run["full_share"])
        jm.runs.append(run)

    # ---------------------------------------------------------------- оцінки: факти збереження (журнал)
    for action, key_name in ((m.OUTFIT_RATING_SAVED, "outfit"), (m.CAPSULE_RATING_SAVED, "capsule")):
        jm.ratings[key_name] = events.filter(action_type=action).aggregate(
            created=Count("pk", filter=Q(outcome=m.CREATED)), updated=Count("pk", filter=Q(outcome=m.UPDATED)))

    # ---------------------------------------------------------------- ШІ-візуалізація (журнал)
    g = events.filter(action_type=m.GENAI_REQUESTED).aggregate(
        requests=Count("pk"), success=Count("pk", filter=Q(outcome=m.SUCCESS)),
        error=Count("pk", filter=Q(outcome=m.ERROR)), reused=Count("pk", filter=Q(outcome=m.REUSED)),
        rejected=Count("pk", filter=Q(outcome=m.REJECTED)))
    g["api_calls"] = g["success"] + g["error"]       # зарезервовані спроби в журналі, не підтверджені звернення
    jm.genai = g
    return jm


def _activation(observed, obs_start, requested, now, key, key_ok):
    """Визначення когорти користувачів та розрахунок частки активації.

        До когорти входять облікові записи ролі «користувач», зареєстровані не раніше obs_start,
        чиє 7-денне вікно активації завершилося у вибраному періоді.
        Для періоду «Увесь час» нижня межа завершення вікна не встановлюється.
        Стан облікового запису (is_active) не враховується.

        Активація потребує події success з ACTIVATION_ACTIONS протягом 7 діб після реєстрації.
        Пошук виконується серед усіх observed_events, незалежно від вибраного періоду.
        pending - користувачі, чиє вікно активації ще не завершилося; до знаменника не входять.

        За відсутності або невідповідності ключа cohort = None, за порожньої когорти частка = None.
        Зіставлення user_ref з обліковими записами через HMAC виконується лише в пам'яті сервера.
        """
    window = timedelta(days=ACTIVATION_DAYS)
    users = User.objects.filter(role=ROLE_USER, date_joined__gte=obs_start)
    pending = users.filter(date_joined__gt=now - window).count()
    out = {"period_start": requested, "pending": pending, "days": ACTIVATION_DAYS}
    if not key_ok:
        out.update(cohort=None, reason="ключ SYSTEM_EVENT_HMAC_KEY не задано або не збігається з ключем запуску "
                                       "журналу: нові події не записуються, а реєстрації неможливо зіставити з "
                                       "подіями.")
        return out
    finished = users.filter(date_joined__lte=now - window)
    if requested is not None:
        finished = finished.filter(date_joined__gte=requested - window)       # вікно завершилось у періоді
    cohort = list(finished.values_list("pk", "date_joined"))
    out["cohort"] = len(cohort)
    if not cohort:
        out.update(activated=0, activated_strict=0, share=None, share_strict=None, share_text=None,
                   share_strict_text=None)
        return out
    joined = {journal.user_ref(pk, key): dj for pk, dj in cohort}
    # Успішні запуски когорти (лише час і тип); перевірка вікна [date_joined, date_joined + 7 діб] - для кожного окремо.
    hits = (observed.filter(user_ref__in=list(joined), action_type__in=ACTIVATION_ACTIONS, outcome=m.SUCCESS,
                            occurred_at__gte=min(joined.values()), occurred_at__lte=max(joined.values()) + window)
            .values_list("user_ref", "action_type", "occurred_at"))
    any_ok, strict_ok = set(), set()
    for ref, action, at in hits:
        if joined[ref] <= at <= joined[ref] + window:
            any_ok.add(ref)
            if action == m.OUTFITS_RUN:
                strict_ok.add(ref)
    act, strict = len(any_ok), len(strict_ok)
    out.update(activated=act, activated_strict=strict, share=share(act, len(cohort)),
               share_strict=share(strict, len(cohort)))
    out["share_text"], out["share_strict_text"] = percent_text(out["share"]), percent_text(out["share_strict"])
    return out
