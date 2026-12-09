"""Аналітика гардероба для сторінки «Аналітика»: склад, використання предметів, вартість одного використання,
активність користувача.

Модуль лише читає БД: нічого не записує й не кешує, показники обчислюються під час кожного відкриття сторінки.
Усі вибірки обмежені профілем поточного користувача.

Позначення й визначення:
- I_cur - поточний склад гардероба: предмети зі статусами «доступний» і «тимчасово недоступний». Предмети, що
  вибули з гардероба, до складу не входять: дата вибуття не зберігається, тому їх не можна коректно віднести до
  періоду.
- Запис використання h_j - WearRecord (дата d_j і набір предметів B_j); одне використання предмета - рядок
  WearRecordItem. Два окремі підтверджені записи того самого предмета в один день - два використання. Так само
  (кількість рядків WearRecordItem) використання рахують картка предмета, історія використання й ранжування образів.
- Період аналізу D - 30 або 90 останніх календарних днів включно із сьогоднішнім (worn_on >= сьогодні - (N - 1))
  або вся історія. Верхня межа періоду не потрібна, бо форма використання не приймає дат у майбутньому.
- Показники за період: H_D - записи періоду; n_i(D) - кількість використань предмета i за період;
  N_log = |H_D| - кількість записів; N_use = Σ |B_j| - кількість використань (разом із предметами, що вже вибули);
  N_itm - кількість різних предметів I_cur, що мають використання; N_add - кількість предметів I_cur, доданих за
  період.
- Найчастіше використовувані предмети - до п'яти предметів з найбільшим n_i(D); за рівності першим іде предмет
  з пізнішою датою останнього використання в періоді, далі - з меншим id. Предмети, що вибули, теж можуть
  потрапити до переліку.
- Вартість одного використання (CPW): CPW_i = p_i / n_i, де p_i - вартість предмета, n_i - кількість його
  підтверджених використань за всю історію (не за вибраний період). Якщо вартість не задано або використань
  немає, показник не обчислюється. Арифметика десяткова (Decimal) без проміжного округлення; для показу -
  до двох знаків після коми без зайвих нулів.
- N_cost - кількість предметів I_cur із вартістю; N_cpw - з вартістю й хоча б одним використанням за всю історію.

Показники відображають лише записані в системі факти: відсутність запису не означає, що предмет не
використовувався. Агрегати рахуються за полем profile; з'єднання WearRecordItem -> WearRecord / Item має тип
«багато до одного», тому рядки використань під час підрахунку не розмножуються.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Exists, Max, Min, OuterRef, Q
from django.utils import timezone

from .models import STATUS_AVAILABLE, STATUS_RETIRED, STATUS_TEMPORARILY_UNAVAILABLE, Item

# Коди періодів аналізу й тривалість у днях (None - уся історія).
PERIODS = {"30": 30, "90": 90, "all": None}
PERIOD_LABELS = {"30": "30 днів", "90": "90 днів", "all": "Увесь час"}
DEFAULT_PERIOD = "30"
TOP_SUBCATEGORIES = 8          # стільки підкатегорій показується одразу, решта - у згорнутому блоці
TOP_ITEMS = 5                  # розмір переліку найчастіше використовуваних предметів
IN_WARDROBE = (STATUS_AVAILABLE, STATUS_TEMPORARILY_UNAVAILABLE)      # статуси поточного складу I_cur
SEASONS = (("spring", "season_spring", "Весна"), ("summer", "season_summer", "Літо"),
           ("autumn", "season_autumn", "Осінь"), ("winter", "season_winter", "Зима"))
NBSP = " "                    # нерозривний пробіл між розрядами грошових сум


# ---------------------------------------------------------------- гроші й слова
def money(value) -> str:
    """Decimal -> «3 000», «75», «37,5», «33,33» (до двох знаків, без зайвих нулів)."""
    q = Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, _, frac = f"{q:,.2f}".partition(".")
    whole = whole.replace(",", NBSP)
    frac = frac.rstrip("0")
    return f"{whole},{frac}" if frac else whole


def plural(n: int, one: str, few: str, many: str) -> str:
    """Українська форма слова для числа n: «1 річ», «2 речі», «5 речей»."""
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def ago(days: int) -> str:
    """Скільки днів тому: «сьогодні», «учора», «N днів тому»."""
    if days <= 0:
        return "сьогодні"
    if days == 1:
        return "учора"
    return f"{days} {plural(days, 'день', 'дні', 'днів')} тому"


@dataclass
class CostPerWear:
    """Вартість одного використання предмета; available=False - показник не обчислено, причина в reason."""

    available: bool
    value: Decimal | None = None
    value_text: str = ""
    cost_text: str = ""
    uses: int = 0
    reason: str = ""


def cost_per_wear(cost, uses: int) -> CostPerWear:
    """Обчислює CPW = вартість / кількість підтверджених використань за всю історію.

    Якщо вартість не задано або використань немає, показник не обчислюється (без ділення на нуль і умовних
    значень), а reason пояснює причину для картки предмета. Ділення - у Decimal без проміжного округлення.
    """
    uses = int(uses or 0)
    if cost is None and not uses:
        return CostPerWear(False, uses=0, reason="ціну не задано й підтверджених використань ще немає")
    if cost is None:
        return CostPerWear(False, uses=uses, reason="ціну не задано")
    cost = Decimal(cost)
    if not uses:
        return CostPerWear(False, cost_text=money(cost), uses=0, reason="підтверджених використань ще немає")
    value = cost / Decimal(uses)
    return CostPerWear(True, value, money(value), money(cost), uses)


# ---------------------------------------------------------------- результат
@dataclass
class Bar:
    """Рядок горизонтальної діаграми: підпис, значення й довжина смуги."""

    label: str
    count: int
    share: int = 0                                   # відсоток ширини смуги відносно найбільшого значення
    note: str = ""
    color: str = ""


@dataclass
class TopItem:
    """Предмет переліку найчастіше використовуваних: використання за період і за всю історію, остання дата, CPW."""

    item: Item
    uses_period: int
    uses_total: int
    last: date | None
    cpw: CostPerWear


@dataclass
class Analytics:
    """Усі показники сторінки аналітики, згруповані за блоками: склад, використання, вартість, активність."""

    period: str
    period_label: str
    period_start: date | None
    today: date
    # склад
    total: int = 0
    unavailable: int = 0
    retired: int = 0
    top_subcategories: list = field(default_factory=list)      # [Bar]
    other_categories: list = field(default_factory=list)       # [(назва категорії, [Bar])]
    other_count: int = 0
    colors: list = field(default_factory=list)                 # [Bar]
    seasons: list = field(default_factory=list)                # [Bar]
    no_season: int = 0
    # використання
    first_record: date | None = None
    last_record: date | None = None
    last_record_ago: str = ""
    records: int = 0
    uses: int = 0
    items_with_records: int = 0
    added_in_period: int = 0
    by_category: list = field(default_factory=list)            # [Bar]
    top_items: list = field(default_factory=list)              # [TopItem]
    top_all_single: bool = False
    # вартість
    with_cost: int = 0
    cpw_available: int = 0
    cpw_example: tuple | None = None                           # (Item, CostPerWear) - приклад формули на власній речі
    # активність
    activity: dict = field(default_factory=dict)
    personalization: str = ""
    genai_enabled: bool = False

    @property
    def has_records(self) -> bool:
        """Чи є в профілі хоча б один запис використання за всю історію."""
        return self.first_record is not None


def _bars(rows, key="n"):
    """Будує рядки діаграми; довжина смуги - відсоток від найбільшого значення групи (найбільше - 100 %)."""
    top = max((r[key] for r in rows), default=0)
    return [Bar(r["label"], r[key], round(100 * r[key] / top) if top else 0, r.get("note", ""), r.get("color", ""))
            for r in rows]


def parse_period(value) -> str:
    """Код періоду із запиту; невідоме значення замінюється на 30 днів."""
    return value if value in PERIODS else DEFAULT_PERIOD


def build(profile, period: str = DEFAULT_PERIOD, today: date | None = None) -> Analytics:
    """Обчислює всі показники сторінки аналітики для профілю.

    period - код періоду аналізу використання (30, 90 або all); склад гардероба, CPW і активність від періоду не
    залежать. today можна передати явно (тести); інакше - поточна дата часового поясу застосунку.
    """
    from outfits.models import WearRecord, WearRecordItem
    period = parse_period(period)
    today = today or timezone.localdate()
    days = PERIODS[period]
    start = today - timedelta(days=days - 1) if days else None      # перший день періоду D (сьогодні входить)
    a = Analytics(period, PERIOD_LABELS[period], start, today)

    # ---------- склад (поточний стан, без вибулих): один агрегатний запит для всіх лічильників
    # Сезони рахуються окремо для кожного сезону, тому один предмет може входити в кілька сезонів.
    items = Item.objects.filter(profile=profile, status__in=IN_WARDROBE)
    in_wardrobe = Q(status__in=IN_WARDROBE)
    fields = {
        "total": Count("id", filter=in_wardrobe),
        "unavailable": Count("id", filter=Q(status=STATUS_TEMPORARILY_UNAVAILABLE)),
        "retired": Count("id", filter=Q(status=STATUS_RETIRED)),
        "no_season": Count("id", filter=in_wardrobe & Q(season_spring=False, season_summer=False,
                                                         season_autumn=False, season_winter=False)),
        **{key: Count("id", filter=in_wardrobe & Q(**{name: True})) for key, name, _ in SEASONS},
    }
    if start:
        fields["added"] = Count("id", filter=in_wardrobe & Q(added_at__gte=start))
    agg = Item.objects.filter(profile=profile).aggregate(**fields)
    a.total, a.unavailable, a.retired = agg["total"], agg["unavailable"], agg["retired"]
    a.added_in_period, a.no_season = agg.get("added", 0), agg["no_season"]
    a.seasons = _bars([{"label": label, "n": agg[key]} for key, _, label in SEASONS])

    subs = list(items.values("subcategory_id", "subcategory__name", "subcategory__category__name",
                             "subcategory__category_id")
                .annotate(n=Count("id")).order_by("-n", "subcategory__name"))
    top = subs[:TOP_SUBCATEGORIES]
    a.top_subcategories = _bars([{"label": s["subcategory__name"], "n": s["n"]} for s in top])
    # Решта підкатегорій групується за категоріями для згорнутого блоку.
    rest = subs[TOP_SUBCATEGORIES:]
    a.other_count = sum(s["n"] for s in rest)
    groups = {}
    for s in sorted(rest, key=lambda s: (s["subcategory__category_id"], -s["n"], s["subcategory__name"])):
        groups.setdefault(s["subcategory__category__name"], []).append({"label": s["subcategory__name"], "n": s["n"]})
    a.other_categories = [(name, _bars(rows)) for name, rows in groups.items()]

    colors = list(items.values("color__name").annotate(n=Count("id")).order_by("-n", "color__name"))
    a.colors = _bars([{"label": c["color__name"] or "не визначено", "n": c["n"], "color": c["color__name"] or ""}
                      for c in colors])

    # ---------- використання: межі всієї історії, потім показники за період D
    span = WearRecord.objects.filter(profile=profile).aggregate(first=Min("worn_on"), last=Max("worn_on"))
    a.first_record, a.last_record = span["first"], span["last"]
    if a.last_record:
        a.last_record_ago = ago((today - a.last_record).days)
    if a.has_records:
        records = WearRecord.objects.filter(profile=profile)
        lines = WearRecordItem.objects.filter(profile=profile)
        if start:
            records = records.filter(worn_on__gte=start)
            lines = lines.filter(record__worn_on__gte=start)
        a.records = records.count()
        # N_use - усі рядки використань періоду (з вибулими предметами); N_itm - різні предмети поточного складу.
        usage = lines.aggregate(uses=Count("record"),
                                items=Count("item", distinct=True, filter=Q(item__status__in=IN_WARDROBE)))
        a.uses, a.items_with_records = usage["uses"], usage["items"]

        # Використання за категоріями; підпис категорії - її підкатегорії від найчастіше використовуваної.
        per_sub = list(lines.values("item__subcategory__category_id", "item__subcategory__category__name",
                                    "item__subcategory__name").annotate(n=Count("record")))
        cats = {}
        for row in per_sub:
            c = cats.setdefault(row["item__subcategory__category_id"],
                                {"label": row["item__subcategory__category__name"], "n": 0, "subs": []})
            c["n"] += row["n"]
            c["subs"].append((-row["n"], row["item__subcategory__name"]))
        rows = sorted(cats.values(), key=lambda c: (-c["n"], c["label"]))
        for c in rows:
            c["note"] = ", ".join(name.lower() for _, name in sorted(c["subs"]))
        a.by_category = _bars(rows)

        # Топ-5 за n_i(D); за рівності - пізніша дата останнього використання в періоді, далі менший id.
        # Для кожного з них окремо рахуються використання й остання дата за всю історію (для CPW).
        top_rows = list(lines.values("item").annotate(n=Count("record"), last=Max("record__worn_on"))
                        .order_by("-n", "-last", "item")[:TOP_ITEMS])
        ids = [r["item"] for r in top_rows]
        if ids:
            objs = Item.objects.filter(profile=profile, pk__in=ids).select_related("subcategory", "color").in_bulk()
            totals = {r["item"]: r for r in WearRecordItem.objects.filter(profile=profile, item__in=ids)
                      .values("item").annotate(n=Count("record"), last=Max("record__worn_on"))}
            for r in top_rows:
                total = totals[r["item"]]
                item = objs[r["item"]]
                a.top_items.append(TopItem(item, r["n"], total["n"], total["last"],
                                           cost_per_wear(item.cost, total["n"])))
            # Якщо кожен предмет має лише одне використання за період, перелік не показується: виділити
            # найчастіше використовувані неможливо.
            a.top_all_single = all(t.uses_period == 1 for t in a.top_items)

    # ---------- вартість одного використання (охоплення): N_cost і N_cpw
    # Exists перевіряє наявність хоча б одного використання й не дублює предмет через кілька записів.
    used = WearRecordItem.objects.filter(profile=profile, item=OuterRef("pk"))
    cov = items.annotate(used=Exists(used)).aggregate(
        with_cost=Count("id", filter=Q(cost__isnull=False)),
        both=Count("id", filter=Q(cost__isnull=False, used=True)))
    a.with_cost, a.cpw_available = cov["with_cost"], cov["both"]
    if a.cpw_available:
        # Приклад формули на власному предметі: предмет поточного складу з вартістю й найбільшою кількістю
        # підтверджених використань (той самий підрахунок рядків WearRecordItem, що й у картці предмета).
        ex = (items.filter(cost__isnull=False).select_related("subcategory", "color")
              .annotate(n=Count("wear_lines")).filter(n__gt=0).order_by("-n", "pk").first())
        if ex is not None:
            a.cpw_example = (ex, cost_per_wear(ex.cost, ex.n))

    # ---------- активність і персоналізація
    a.activity, a.genai_enabled = activity(profile, today)
    a.personalization = personalization_text(a.activity["ratings"])
    return a


def activity(profile, today: date):
    """Поточні лічильники активності, незалежні від періоду.

    Повертає (лічильники, чи увімкнено генеративну візуалізацію).

    Лічильники без дублювання: оцінки образів (унікальні за профілем і ключем ідентичності образу), актуальні
    підтверджені плани (день >= сьогодні; замінені й скасовані плани видаляються, тож це не історія
    підтверджень), збережені капсули, готові генеративні зображення (унікальні за профілем і ключем складу).
    """
    from capsules.models import Capsule
    from outfit_genai import conf as genai_conf
    from outfit_genai.models import STATUS_DONE, GeneratedOutfitImage
    from outfits.models import OutfitRating
    from planner.models import PlannedOutfit
    counts = {
        "ratings": OutfitRating.objects.filter(profile=profile).count(),
        "plans": PlannedOutfit.objects.filter(profile=profile, day__gte=today).count(),
        "capsules": Capsule.objects.filter(profile=profile).count(),
        "images": GeneratedOutfitImage.objects.filter(profile=profile, status=STATUS_DONE).count(),
    }
    return counts, genai_conf.enabled()


def feedback_switches() -> tuple[bool, bool]:
    """Чи враховуються оцінки образів у ранжуванні: пара (сторінка «Образи», календар) з налаштувань ранжування."""
    from outfits.services.ranking import load_ranking_config
    cfg = load_ranking_config().get("rating_feedback") or {}
    return bool(cfg.get("enabled", False)), bool(cfg.get("calendar", False))


def personalization_text(ratings: int) -> str:
    """Пояснення для користувача, як його оцінки впливають на рекомендації за чинних налаштувань.

    Текст описує лише те, що робить механізм: оцінка конкретного поєднання предметів за схожих умов змінює
    порядок рекомендацій (нижче / вище), але не забороняє образ і не змінює правил. Тверджень про покращення
    рекомендацій немає.
    """
    outfits_on, calendar_on = feedback_switches()
    if not outfits_on and not calendar_on:
        if ratings:
            return ("Ваші оцінки збережено, але зараз вони не змінюють порядок рекомендацій: урахування оцінок "
                    "вимкнено в налаштуваннях системи.")
        return "Урахування оцінок у рекомендаціях зараз вимкнено в налаштуваннях системи."
    where = ("на сторінці «Образи» та в календарі" if outfits_on and calendar_on
             else "на сторінці «Образи»" if outfits_on else "у календарі")
    if not ratings:
        return (f"Ви ще не оцінювали образи. Оцініть кілька рекомендацій на сторінці «Образи» – ШафоЛад врахує ваші "
                f"оцінки під час наступного підбору {where} за схожих умов.")
    return (f"Ваші оцінки враховуються під час наступного підбору {where} за схожих умов. Образ із низькою оцінкою "
            "показується нижче, а з високою може показуватися вище, але жоден образ не забороняється.")
