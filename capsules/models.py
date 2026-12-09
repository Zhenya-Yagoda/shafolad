"""Моделі збережених капсульних наборів та їх оцінок.

Capsule - капсула, CapsuleItem - її речі, CapsuleNeed - рядки комплектів,
CapsuleOutfitItem - речі комплектів, CapsuleRating та CapsuleRatingItem - оцінки.

Ізоляція даних користувачів забезпечується полями user_id та складеними зовнішніми ключами PostgreSQL.
Речі збереженої капсули захищені від видалення (PROTECT). Видалення капсули не видаляє речей гардероба.

Збережена капсула не перераховується при зміні статусів речей.
params містить параметри форми (version = 3) та знімок результату (params["result"])
для відображення та повторного формування капсули.
"""
from django.db import models
from django.urls import reverse

from accounts.models import Profile
from wardrobe.models import Item


class Capsule(models.Model):
    """Збережена капсула: параметри формування, підсумок вимог і примітки; склад - у CapsuleItem і CapsuleNeed."""
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="capsules")
    title = models.CharField("Назва", max_length=120)
    scenario = models.CharField("Сценарій", max_length=40)                   # варіант або характер (city, casual…)
    date_from = models.DateField("Перший день", null=True, blank=True)      # лише реальні дати (прогноз, календар)
    date_to = models.DateField("Останній день", null=True, blank=True)
    purpose = models.CharField("Призначення", max_length=30, blank=True)     # вид капсули з форми (travel | seasonal)
    season = models.CharField("Сезон", max_length=10, blank=True)            # для капсул без реальних дат
    location_name = models.CharField("Місто", max_length=200, blank=True)
    weather_mode = models.CharField("Погода", max_length=20)
    weather_note = models.CharField(max_length=300, blank=True)
    max_items = models.PositiveSmallIntegerField("Ліміт речей", null=True, blank=True)
    params = models.JSONField("Параметри формування", default=dict)       # для «Сформувати знову»
    coverage = models.PositiveSmallIntegerField(default=0)
    total_needs = models.PositiveSmallIntegerField(default=0)
    notes = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Капсула"
        verbose_name_plural = "Капсули"
        ordering = ["-date_from", "-id"]
        constraints = [models.UniqueConstraint(fields=["profile", "id"], name="capsule_owner_id_unique")]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("capsules:detail", args=[self.pk])


class CapsuleNeed(models.Model):
    """Рядок комплекту (CAPSULE_SITUATION): основа (group), ситуація, умови події й погода, комплект у parts.

    Один рядок на кожну пару «основа × пара умов», для якої показано комплект; covered - чи має комплект усі
    обов'язкові аксесуари, reason - пояснення, якщо ні.
    """
    capsule = models.ForeignKey(Capsule, on_delete=models.CASCADE, related_name="needs")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="+")
    position = models.PositiveSmallIntegerField()
    day = models.DateField(null=True, blank=True)                    # реальна дата (календарні капсули) або порожньо
    group = models.PositiveSmallIntegerField(null=True, blank=True)  # номер основного образу в результаті (від 0)
    season = models.CharField(max_length=10, blank=True)
    condition_label = models.CharField(max_length=200, blank=True)
    event = models.CharField(max_length=30)
    venue = models.CharField(max_length=30, blank=True)              # задане (порожньо - за замовчуванням події)
    venue_key = models.CharField(max_length=30)                      # фактичне місце для візуалізації
    formality = models.PositiveSmallIntegerField(null=True, blank=True)
    t_min = models.FloatField(null=True, blank=True)
    t_max = models.FloatField(null=True, blank=True)
    covered = models.BooleanField(default=False)
    reason = models.CharField(max_length=300, blank=True)
    logit = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["capsule", "position"], name="capsule_need_position_unique"),
            models.UniqueConstraint(fields=["profile", "id"], name="capsule_need_owner_id_unique"),
        ]


class CapsuleItem(models.Model):
    """Річ капсули (CAPSULE_ITEM). Складений PK (capsule_id, item_id)."""
    pk = models.CompositePrimaryKey("capsule", "item")
    capsule = models.ForeignKey(Capsule, on_delete=models.CASCADE, related_name="lines")
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="capsule_lines")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="+")
    is_accessory = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position"]


class CapsuleOutfitItem(models.Model):
    """Річ у комплекті рядка CapsuleNeed з точною роллю й ознакою знімності. Складений PK (need_id, item_id)."""
    pk = models.CompositePrimaryKey("need", "item")
    need = models.ForeignKey(CapsuleNeed, on_delete=models.CASCADE, related_name="parts")
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="capsule_outfit_lines")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="+")
    role = models.CharField(max_length=20)
    removable = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position"]

    @property
    def capsule(self):
        """Капсула рядка (для повідомлення про захищену від видалення річ)."""
        return self.need.capsule


RATING_SCALE_FIELDS = ("overall", "weather_fit", "purpose_fit", "combinability", "compactness", "sufficiency")


def _scale_checks(prefix):
    """Обмеження БД для шкал оцінки: overall обов'язкова 1-5, решта - NULL або 1-5."""
    checks = [models.CheckConstraint(condition=models.Q(overall__gte=1, overall__lte=5), name=f"{prefix}_overall_1_5")]
    for name in RATING_SCALE_FIELDS[1:]:
        checks.append(models.CheckConstraint(
            condition=models.Q(**{f"{name}__isnull": True}) | models.Q(**{f"{name}__gte": 1, f"{name}__lte": 5}),
            name=f"{prefix}_{name}_1_5"))
    return checks


class CapsuleRating(models.Model):
    """Оцінка користувачем сформованого результату капсули (CAPSULE_RATING): суб'єктивний відгук для статистики.
    Алгоритм формування, модель C і персоналізація цих даних не читають.

    Ідентичність - (user_id, result_key): відбиток конкретного результату (параметри формування + склад речей і
    комплектів, capsules/ratings.py). Новий результат - нова оцінка; повторне оцінювання того самого результату
    оновлює наявну. Параметри й підсумок результату записуються як знімок і далі не змінюються; змінюються лише
    оцінки. Видалення капсули чи речі оцінку не видаляє (SET_NULL), знімок лишається.
    """

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="capsule_ratings")
    result_key = models.CharField(max_length=64)
    capsule = models.ForeignKey(Capsule, on_delete=models.SET_NULL, null=True, blank=True, related_name="ratings")
    # знімок параметрів формування
    kind = models.CharField("Вид капсули", max_length=20)
    variant = models.CharField("Варіант", max_length=20, blank=True)
    kind_label = models.CharField(max_length=120, blank=True)
    weather_mode = models.CharField("Погода", max_length=20)
    season = models.CharField(max_length=10, blank=True)
    days = models.PositiveSmallIntegerField("Кількість днів", null=True, blank=True)
    outfits_requested = models.PositiveSmallIntegerField("Запитано образів")
    dressy_event = models.CharField(max_length=30, blank=True)
    dressy_outfits = models.PositiveSmallIntegerField(default=0)
    max_items = models.PositiveSmallIntegerField("Ліміт речей", null=True, blank=True)
    # знімок результату
    items_count = models.PositiveSmallIntegerField("Речей (без аксесуарів)")
    accessories_count = models.PositiveSmallIntegerField("Аксесуарів")
    outfits_count = models.PositiveSmallIntegerField("Різних образів")
    kits_count = models.PositiveSmallIntegerField("Комплектів")
    coverage = models.PositiveSmallIntegerField("Виконано вимог")
    total_needs = models.PositiveSmallIntegerField("Усього вимог")
    fully_covered = models.BooleanField(default=False)
    snapshot = models.JSONField(default=dict)          # параметри формування й комплекти (речі з ролями)
    # оцінки 1-5; обов'язкова лише загальна
    overall = models.PositiveSmallIntegerField("Загальна оцінка")
    weather_fit = models.PositiveSmallIntegerField("Погода / сезон", null=True, blank=True)
    purpose_fit = models.PositiveSmallIntegerField("Призначення", null=True, blank=True)
    combinability = models.PositiveSmallIntegerField("Поєднуваність", null=True, blank=True)
    compactness = models.PositiveSmallIntegerField("Компактність", null=True, blank=True)
    sufficiency = models.PositiveSmallIntegerField("Достатність", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Оцінка капсули"
        verbose_name_plural = "Оцінки капсул"
        ordering = ["-updated_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["profile", "result_key"], name="capsule_rating_result_unique"),
                       *_scale_checks("capsule_rating")]


class CapsuleRatingItem(models.Model):
    """Склад оціненої капсули на момент оцінювання.

    Копія підкатегорії й кольору лишається й після видалення речі: item стає NULL (SET_NULL), тож оцінки не
    блокують видалення речей.
    """

    rating = models.ForeignKey(CapsuleRating, on_delete=models.CASCADE, related_name="lines")
    ordinal = models.PositiveSmallIntegerField()
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True, related_name="capsule_rating_lines")
    item_ref = models.BigIntegerField("Ідентифікатор речі на момент оцінювання")
    is_accessory = models.BooleanField(default=False)
    subcategory_name = models.CharField(max_length=120)
    color_name = models.CharField(max_length=120, blank=True)

    class Meta:
        verbose_name = "Річ в оціненій капсулі"
        verbose_name_plural = "Речі в оцінених капсулах"
        ordering = ["rating", "ordinal"]
        constraints = [models.UniqueConstraint(fields=["rating", "ordinal"], name="capsule_rating_item_ordinal_unique")]
