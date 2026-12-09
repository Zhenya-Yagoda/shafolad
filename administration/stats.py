"""Агрегована адміністративна статистика за наявними таблицями БД без журналу подій.

Показники поділяються на дві групи:
- поточний стан - загальні лічильники, оцінки та розподіли балів незалежно від вибраного періоду;
- показники за період - кількість створених або оновлених записів за відповідними датами.
Видалені записи не враховуються, тому статистика не відображає повну історію операцій.

Період N днів охоплює N календарних днів до поточного моменту за часовим поясом проєкту.
Для періоду «Увесь час» часові обмеження відсутні, окремі рядки за період не відображаються.

Враховуються облікові записи ролі «користувач», зокрема заблоковані.
До шаблонів передаються лише агреговані показники без приватного вмісту користувачів.

Порівняння оцінок користувачів та ШІ (ai_agreement) здійснюється за спільними вибірками
та формулами (outfits.rating_pairs). Показники характеризують узгодженість, а не точність ШІ.

Вибраний період впливає лише на кількість нових пар оцінок:
- для образів - за пізнішим із часу створення пари та часу запиту до ШІ;
- для капсул - за requested_at.

Метрики на основі журналу системних подій обчислюються в administration.metrics.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone

from accounts.models import ROLE_USER, User
from capsules.models import Capsule, CapsuleRating
from outfit_genai.models import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_UNKNOWN,
    GeneratedOutfitImage,
)
from outfits.models import OutfitRating, WearRecord
from planner.models import PlannedOutfit
from wardrobe.models import Item

PERIODS = {"7": 7, "30": 30, "all": None}
PERIOD_LABELS = {"7": "7 днів", "30": "30 днів", "all": "Увесь час"}
PERIOD_PHRASES = {"7": "за 7 днів", "30": "за 30 днів", "all": ""}
DEFAULT_PERIOD = "30"
SCORES = (1, 2, 3, 4, 5)


def normalize_period(value) -> str:
    return value if value in PERIODS else DEFAULT_PERIOD


def decimal_text(value: float, digits: int = 1) -> str:
    """Один (або digits) знак після коми, українською: 4,2."""
    return f"{value:.{digits}f}".replace(".", ",")


@dataclass
class RatingStats:
    total: int
    users: int
    average: str | None
    distribution: list            # [{"score", "count", "percent", "width"}]
    created_in_period: int | None
    updated_in_period: int | None
    linked: int | None = None     # лише для капсул: прив'язані до збереженої капсули
    # Детальні критерії (без загальної оцінки): [{"label", "n", "avg", "width", "counts": [{"score", "count"}]}].
    # Пропущений критерій не рахується як 0: n і розподіл - лише заповнені відповіді.
    criteria: list = field(default_factory=list)


@dataclass
class Statistics:
    period: str
    period_label: str
    period_phrase: str
    start: date | None
    today: date
    periods: list = field(default_factory=list)
    accounts: dict = field(default_factory=dict)
    content: dict = field(default_factory=dict)
    outfit_ratings: RatingStats | None = None
    capsule_ratings: RatingStats | None = None
    genai: dict = field(default_factory=dict)
    ai_agreement: list = field(default_factory=list)      # [образи, капсули]: _ai_group


def _day_start(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time.min))


def _rating_stats(qs, start_dt, with_link=False, criteria=()) -> RatingStats:
    """Статистика оцінок образів і капсул. Повторне оцінювання оновлює наявний запис.

        total - кількість збережених оцінок, а не операцій оцінювання.
        Середній бал і розподіл обчислюються за останніми збереженими значеннями.
        За вибраний період окремо підраховуються створені (created_at) та раніше створені,
        але оновлені записи (updated_at).

        Для кожного критерію (_criterion) визначаються середній бал, кількість відповідей та розподіл балів.
        Відсутні бали не враховуються. За відсутності оцінок average = None.
        """
    agg = {
        "total": Count("pk"),
        "users": Count("profile", distinct=True),
        "avg": Avg("overall"),
        **{f"s{s}": Count("pk", filter=Q(overall=s)) for s in SCORES},
    }
    if start_dt is not None:
        agg["created_in"] = Count("pk", filter=Q(created_at__gte=start_dt))
        agg["updated_in"] = Count("pk", filter=Q(created_at__lt=start_dt, updated_at__gte=start_dt))
    if with_link:
        agg["linked"] = Count("pk", filter=Q(capsule__isnull=False))
    # Критерії - у тому самому агрегатному запиті
    for name, _label in criteria:
        agg[f"c_{name}_avg"] = Avg(name)
        agg[f"c_{name}_n"] = Count("pk", filter=Q(**{f"{name}__isnull": False}))
        for sc in SCORES:
            agg[f"c_{name}_{sc}"] = Count("pk", filter=Q(**{name: sc}))
    r = qs.aggregate(**agg)
    total = r["total"]
    # Ширина смуги = частка від усіх оцінок (та сама, що й показаний відсоток), а не від найчастішого бала.
    distribution = [{
        "score": s,
        "count": r[f"s{s}"],
        "percent": round(r[f"s{s}"] * 100 / total) if total else 0,
        "width": round(r[f"s{s}"] * 100 / total) if total else 0,
    } for s in SCORES]
    return RatingStats(
        total=total,
        users=r["users"],
        average=decimal_text(r["avg"], 2) if total else None,     # два знаки, як у парному порівнянні з ШІ
        distribution=distribution,
        created_in_period=r.get("created_in"),
        updated_in_period=r.get("updated_in"),
        linked=r.get("linked"),
        criteria=[_criterion(label, r, name) for name, label in criteria],
    )


def _criterion(label, r, name) -> dict:
    """Середній бал за п'ятибальною шкалою (два знаки після коми) та кількість відповідей.
        Ширина смуги = round(average / 5 * 100).
        За відсутності відповідей середній бал - None, ширина смуги - 0.
        """
    n, avg = r[f"c_{name}_n"], r[f"c_{name}_avg"]
    has = bool(n) and avg is not None
    return {"name": name, "label": label, "n": n, "avg": decimal_text(avg, 2) if has else None,
            "width": round(avg * 100 / SCORES[-1]) if has else 0,
            "counts": [{"score": sc, "count": r[f"c_{name}_{sc}"]} for sc in SCORES]}


def _ai_group(key, title, summary, start_dt) -> dict:
    """Подання результатів парного порівняння оцінок.

        Середні бали та середня абсолютна різниця (mae) округлюються до двох знаків після коми.
        within1 - пари з розбіжністю не більше одного бала.
        Відсутні показники подаються як None. Частка точних збігів не відображається.
        """
    def num(value):
        return decimal_text(value, 2) if value is not None else None
    rows = [{"label": c["label"], "n": c["n"], "user_avg": num(c["user_avg"]), "ai_avg": num(c["ai_avg"]),
             "mae": num(c["mae"]), "within1_n": c["within1_n"],
             "within1_pct": round(c["within1"] * 100) if c["n"] else None} for c in summary["criteria"]]
    return {"key": key, "title": title, "users": summary["users"], "pairs": rows[0]["n"], "rows": rows,
            "not_assessable": summary["not_assessable"], "new_pairs": summary.get("overall_since")}


def ai_agreement(start_dt=None) -> list:
    """Образи й капсули: ті самі пари, що й на сторінках користувачів, для всіх користувачів. Образи - поточні
    пари evaluation.current_pairs; капсули - останній запис кожного результату з поточною оцінкою користувача
    (done_for_rated_results). По одному запиту до БД для образів і капсул."""
    from capsules.ratings import ai_pairs
    from outfit_genai import capsule_eval, evaluation
    return [_ai_group("outfits", "Образи", evaluation.statistics(since=start_dt), start_dt),
            _ai_group("capsules", "Капсули", ai_pairs(capsule_eval.done_for_rated_results(), since=start_dt), start_dt)]


def build(period: str = DEFAULT_PERIOD, today: date | None = None) -> Statistics:
    period = normalize_period(period)
    today = today or timezone.localdate()
    days = PERIODS[period]
    start = today - timedelta(days=days - 1) if days else None
    start_dt = _day_start(start) if start else None
    st = Statistics(period, PERIOD_LABELS[period], PERIOD_PHRASES[period], start, today,
                    periods=[(key, PERIOD_LABELS[key]) for key in PERIODS])

    # Облікові записи: лише роль «користувач» (адміністратори не враховуються).
    acc = {"total": Count("pk"), "active": Count("pk", filter=Q(is_active=True)),
           "blocked": Count("pk", filter=Q(is_active=False))}
    if start_dt is not None:
        acc["new"] = Count("pk", filter=Q(date_joined__gte=start_dt))
    st.accounts = User.objects.filter(role=ROLE_USER).aggregate(**acc)

    # Наповнення системи: поточний стан + додане за період (лише рядки, що досі є в базі).
    items = {"total": Count("pk"), "owners": Count("profile", distinct=True)}
    if start is not None:
        items["new"] = Count("pk", filter=Q(added_at__gte=start))
    item_agg = Item.objects.aggregate(**items)

    def counted(model):
        spec = {"total": Count("pk")}
        if start_dt is not None:
            spec["new"] = Count("pk", filter=Q(created_at__gte=start_dt))
        return model.objects.aggregate(**spec)

    st.content = {
        "items": item_agg["total"],
        "items_new": item_agg.get("new"),
        "owners": item_agg["owners"],
        "capsules": counted(Capsule),
        "wear": counted(WearRecord),
        # Поточні підтверджені образи календаря: збережені слоти на сьогодні й пізніше (не історія підтверджень).
        "plans_upcoming": PlannedOutfit.objects.filter(day__gte=today).count(),
    }

    from capsules.ratings import SCALES as CAPSULE_SCALES
    from outfits.ratings import CRITERIA as OUTFIT_CRITERIA
    st.outfit_ratings = _rating_stats(OutfitRating.objects.all(), start_dt,
                                      criteria=[c for c in OUTFIT_CRITERIA if c[0] != "overall"])
    st.capsule_ratings = _rating_stats(CapsuleRating.objects.all(), start_dt, with_link=True,
                                       criteria=[(n, label) for n, label, _q in CAPSULE_SCALES if n != "overall"])

    # ШІ-візуалізація: поточний стан наявних записів. Період не застосовується - зберігається лише час останнього
    # запиту. attempts - зарезервовані спроби в наявних записах, а не підтверджені звернення до Gemini чи витрати.
    g = GeneratedOutfitImage.objects.aggregate(
        records=Count("pk"),
        done=Count("pk", filter=Q(status=STATUS_DONE)),
        users_done=Count("profile", distinct=True, filter=Q(status=STATUS_DONE)),
        failed=Count("pk", filter=Q(status=STATUS_FAILED)),
        unknown=Count("pk", filter=Q(status=STATUS_UNKNOWN)),
        pending=Count("pk", filter=Q(status=STATUS_PENDING)),
        attempts=Sum("attempts"),
    )
    g["attempts"] = g["attempts"] or 0
    st.genai = g
    st.ai_agreement = ai_agreement(start_dt)
    return st
