"""Календарне планування: події користувачки й підтверджені образи. Рекомендації не зберігаються - вони
детерміновані й обчислюються заново через outfits.services.day_outfits.run_group.

PlannerEvent.source - походження події; у застосунку події створюються вручну (manual).
PlannerEvent.external_id - ідентифікатор події в зовнішньому календарі; для ручних подій порожній, а для непорожніх
значень обмеження planner_event_external_unique не допускає дублювання (профіль, джерело, ідентифікатор).
PlannerEvent.type_source - хто визначив тип ситуації; у застосунку його задає користувачка (user).
Значення google і classifier передбачені схемою даних, але застосунок їх не створює."""
from django.db import models

from accounts.models import Profile

SOURCE_MANUAL = "manual"
SOURCE_GOOGLE = "google"
TYPE_SOURCE_USER = "user"
TYPE_SOURCE_CLASSIFIER = "classifier"
VENUES = (("indoor", "у приміщенні, без дороги"), ("indoor_commute", "у приміщенні, з дорогою надворі"),
          ("outdoor", "надворі"))


class PlannerEvent(models.Model):
    """Подія календаря для денного плану: included - чи враховувати подію, separate_outfit - окремий образ для
    неї (services.planning)."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="planner_events")
    source = models.CharField(max_length=10, default=SOURCE_MANUAL,
                              choices=((SOURCE_MANUAL, "Додано вручну"), (SOURCE_GOOGLE, "Google Calendar")))
    external_id = models.CharField(max_length=255, blank=True, default="")
    title = models.CharField("Назва", max_length=120)
    day = models.DateField("Дата")
    start_time = models.TimeField("Початок", null=True, blank=True)        # обидва порожні - на весь день
    end_time = models.TimeField("Завершення", null=True, blank=True)
    event_type = models.CharField("Тип ситуації", max_length=20)           # код каталогу подій (event_options)
    type_source = models.CharField(max_length=12, default=TYPE_SOURCE_USER,
                                   choices=((TYPE_SOURCE_USER, "користувач"), (TYPE_SOURCE_CLASSIFIER, "класифікатор")))
    formality = models.PositiveSmallIntegerField("Формальність", null=True, blank=True)   # порожньо - типова події
    venue = models.CharField("Місце", max_length=20, blank=True, default="", choices=VENUES)  # порожньо - типове
    # Місто події: назва й координати з вибору в підказках геокодування (заповнює сторінка); порожньо - місто профілю.
    place_name = models.CharField("Місто", max_length=200, blank=True, default="")
    place_lat = models.DecimalField(max_digits=8, decimal_places=5, null=True, blank=True)
    place_lon = models.DecimalField(max_digits=8, decimal_places=5, null=True, blank=True)
    t_min = models.DecimalField("Мінімальна температура, °C", max_digits=4, decimal_places=1, null=True, blank=True)
    t_max = models.DecimalField("Максимальна температура, °C", max_digits=4, decimal_places=1, null=True, blank=True)
    included = models.BooleanField("Враховувати в плані", default=True)
    separate_outfit = models.BooleanField("Окремий образ", default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Подія календаря"
        verbose_name_plural = "Події календаря"
        ordering = ["day", "start_time", "id"]
        indexes = [models.Index(fields=["profile", "day"], name="planner_event_profile_day")]
        constraints = [
            models.UniqueConstraint(fields=["profile", "source", "external_id"], condition=~models.Q(external_id=""),
                                    name="planner_event_external_unique"),
            models.CheckConstraint(condition=(models.Q(start_time__isnull=True) & models.Q(end_time__isnull=True)) |
                                   (models.Q(start_time__isnull=False) & models.Q(end_time__isnull=False) &
                                    models.Q(end_time__gt=models.F("start_time"))),
                                   name="planner_event_time_order"),
            models.CheckConstraint(condition=models.Q(t_min__isnull=True) | models.Q(t_max__isnull=True) |
                                   models.Q(t_min__lte=models.F("t_max")), name="planner_event_temperature_order"),
            models.CheckConstraint(condition=models.Q(formality__isnull=True) | models.Q(formality__gte=1, formality__lte=3),
                                   name="planner_event_formality_range"),
            # координати - обидві або жодної, у допустимих межах (походження з геокодування сервер не перевіряє)
            models.CheckConstraint(condition=(models.Q(place_lat__isnull=True) & models.Q(place_lon__isnull=True)) |
                                   (models.Q(place_lat__isnull=False, place_lon__isnull=False) &
                                    models.Q(place_lat__gte=-90, place_lat__lte=90) &
                                    models.Q(place_lon__gte=-180, place_lon__lte=180)),
                                   name="planner_event_place_coordinates"),
        ]

    def __str__(self):
        return f"{self.day:%d.%m.%Y} {self.title}"

    @property
    def all_day(self) -> bool:
        return self.start_time is None

    @property
    def time_label(self) -> str:
        return "весь день" if self.all_day else f"{self.start_time:%H:%M}–{self.end_time:%H:%M}"


# Поточна рекомендація обчислюється run_group і не зберігається.
# Підтверджений план зберігається лише за явною дією користувача.
# Фактичне використання одягу (outfits.WearRecord) реєструється окремо через відповідну форму.
# Підтвердження плану не створює записів використання, а запис використання не змінює план.

SLOT_MAIN = "main"
PLAN_RECOMMENDED = "recommended"
PLAN_ALTERNATIVE = "alternative"
REVIEW_OK = "ok"
REVIEW_UNCHECKED = "unchecked"
REVIEW_NEEDED = "review"
REVIEW_ORDER = {REVIEW_OK: 0, REVIEW_UNCHECKED: 1, REVIEW_NEEDED: 2}     # review > unchecked > ok
# Стратегія, у добірці якої показано образ: C - базова, P - персоналізована.
STREAMS = (("C", "за сумісністю (C)"), ("P", "для вас (P)"))


class PlannedOutfit(models.Model):
    """Підтверджений образ одного слота дня: основний образ (slot="main") або окремий образ події
    (slot="event-<id>"). Один план на слот; заміна чи скасування - лише дією користувачки."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="planned_outfits")
    day = models.DateField("Дата")
    slot = models.CharField(max_length=32)
    separate = models.BooleanField(default=False)
    group_key = models.CharField(max_length=200)                  # id подій групи на момент підтвердження
    source = models.CharField(max_length=12, choices=((PLAN_RECOMMENDED, "рекомендований"),
                                                      (PLAN_ALTERNATIVE, "альтернатива")))
    shown_position = models.PositiveSmallIntegerField()          # 1 - рекомендований, 2… - альтернативи (як показано)
    rank = models.PositiveSmallIntegerField()                    # ранг у результаті run_group
    stream = models.CharField(max_length=1, blank=True, default="", choices=STREAMS)
    preference = models.CharField(max_length=200, blank=True, default="")   # опис побажання, з яким підібрано
    context = models.JSONField(default=list)                     # умови кожної події на момент підтвердження
    board_venue = models.CharField(max_length=20, blank=True, default="")   # місце для дошки образу
    review_state = models.CharField(max_length=10, default=REVIEW_OK,
                                    choices=((REVIEW_OK, "актуальний"), (REVIEW_UNCHECKED, "не перевірено"),
                                             (REVIEW_NEEDED, "потребує перевірки")))
    review_reasons = models.JSONField(default=list)              # причини стану review з останньої перевірки
    review_info = models.JSONField(default=list)                 # інформаційні рядки (наприклад, зміна прогнозу)
    checked_at = models.DateTimeField(null=True, blank=True)    # остання перевірка кнопкою; порожньо - не перевіряли
    confirmed_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Підтверджений образ"
        verbose_name_plural = "Підтверджені образи"
        ordering = ["day", "separate", "id"]
        indexes = [models.Index(fields=["profile", "day"], name="planner_plan_profile_day")]
        constraints = [
            models.UniqueConstraint(fields=["profile", "day", "slot"], name="planner_plan_slot_unique"),
            models.CheckConstraint(condition=models.Q(review_state__in=[REVIEW_OK, REVIEW_UNCHECKED, REVIEW_NEEDED]),
                                   name="planner_plan_review_state"),
            models.CheckConstraint(condition=models.Q(source__in=[PLAN_RECOMMENDED, PLAN_ALTERNATIVE]),
                                   name="planner_plan_source"),
            models.CheckConstraint(condition=models.Q(stream__in=["", "C", "P"]), name="planner_plan_stream"),
        ]

    def __str__(self):
        return f"{self.day:%d.%m.%Y} {self.slot}"


class PlannedOutfitItem(models.Model):
    """Річ підтвердженого образу з роллю й ознакою знімного шару. Видалення речі не видаляє план: посилання
    стає порожнім, а назва й колір лишаються текстовим знімком."""
    plan = models.ForeignKey(PlannedOutfit, on_delete=models.CASCADE, related_name="lines")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="+")  # як у plan
    item = models.ForeignKey("wardrobe.Item", on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="planned_lines")
    role = models.CharField(max_length=12)
    removable = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=120)                      # знімок: підкатегорія
    color = models.CharField(max_length=60, blank=True, default="")

    class Meta:
        ordering = ["plan", "position"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "item"], condition=models.Q(item__isnull=False),
                                    name="planner_plan_item_unique"),
            models.UniqueConstraint(fields=["plan", "position"], name="planner_plan_item_position"),
        ]

    @property
    def label(self) -> str:
        return f"{self.name}, {self.color.lower()}" if self.color else self.name


class PlannedOutfitEvent(models.Model):
    """Подія групи підтвердженого образу зі знімком на момент підтвердження. Видалення події не видаляє план:
    посилання стає порожнім, знімок лишається.
    """
    plan = models.ForeignKey(PlannedOutfit, on_delete=models.CASCADE, related_name="event_links")
    event = models.ForeignKey(PlannerEvent, on_delete=models.SET_NULL, null=True, blank=True, related_name="plan_links")
    snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ["plan", "id"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "event"], condition=models.Q(event__isnull=False),
                                    name="planner_plan_event_unique"),
        ]
