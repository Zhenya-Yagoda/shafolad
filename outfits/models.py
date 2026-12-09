"""Дані підсистеми рекомендацій, що доповнюють ITEM.

ItemEmbedding    - вектор FashionCLIP предмета (512 чисел float16, L2-нормований) і тип Polyvore для моделі C;
ExternalItemRef  - зовнішній ідентифікатор імпортованого предмета (захист від повторного імпорту);
WearRecord, WearRecordItem - історія використання одягу: дата й фактично використані речі;
OutfitRating, OutfitRatingItem - оцінка показаної рекомендації: умови рекомендації, стратегія, бали за шкалами
й історичний склад образу.
Усі записи належать одному профілю; власника речей у складених записах додатково перевіряє база даних.
"""
import numpy as np
from django.db import models

from accounts.models import Profile
from wardrobe.models import Item

VECTOR_DIM = 512
SOURCE_RESEARCH = "research_export"
SOURCE_DJANGO = "django_encoder"
SOURCE_CHOICES = [
    (SOURCE_RESEARCH, "готовий вектор дослідного модуля"),
    (SOURCE_DJANGO, "обчислено в застосунку"),
]


class ItemEmbedding(models.Model):
    """Вектор FashionCLIP предмета для моделі C.

    revision - ревізія FashionCLIP, якою обчислено вектор: речі з іншою ревізією в підбір не потрапляють.
    polyvore_type узгоджується з підкатегорією після її зміни (services/sync.py).
    """
    item = models.OneToOneField(Item, on_delete=models.CASCADE, primary_key=True, related_name="embedding")
    repo_id = models.CharField("Модель", max_length=100)
    revision = models.CharField("Ревізія моделі (commit)", max_length=40)
    vector = models.BinaryField("Вектор float16")
    polyvore_type = models.CharField("Тип Polyvore для моделі C", max_length=20)
    source = models.CharField("Джерело", max_length=20, choices=SOURCE_CHOICES)
    image_variant = models.CharField("Яке зображення кодувалось", max_length=40)
    created_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Вектор FashionCLIP"
        verbose_name_plural = "Вектори FashionCLIP"
        constraints = [
            models.CheckConstraint(condition=models.Q(source__in=[SOURCE_RESEARCH, SOURCE_DJANGO]),
                                   name="embedding_source_valid"),
        ]

    @staticmethod
    def pack(vector):
        """Вектор довжини VECTOR_DIM -> байти float16 (little-endian); нескінченні значення не допускаються."""
        array = np.asarray(vector, dtype=np.float32).reshape(-1)
        if array.shape[0] != VECTOR_DIM or not np.all(np.isfinite(array)):
            raise ValueError(f"Очікується скінченний вектор довжини {VECTOR_DIM}")
        return array.astype("<f2").tobytes()

    def as_array(self):
        """Збережений вектор як масив float32; неправильна довжина - ValueError."""
        array = np.frombuffer(bytes(self.vector), dtype="<f2").astype(np.float32)
        if array.shape[0] != VECTOR_DIM:
            raise ValueError(f"Пошкоджений вектор предмета {self.item_id}: {array.shape[0]} чисел")
        return array


class ExternalItemRef(models.Model):
    """Зовнішній ідентифікатор імпортованої речі; унікальний у межах профілю й джерела.

    Для речей Polyvore external_id використовується як id речі в ядрі рекомендацій (services/items.build_wardrobe),
    тож результати збігаються з експериментальною реалізацією.
    """
    item = models.OneToOneField(Item, on_delete=models.CASCADE, primary_key=True, related_name="external_ref")
    profile_id = models.BigIntegerField("Профіль")
    source = models.CharField("Джерело", max_length=20)
    external_id = models.CharField("Зовнішній ідентифікатор", max_length=64)

    class Meta:
        verbose_name = "Зовнішній ідентифікатор предмета"
        constraints = [
            models.UniqueConstraint(fields=["profile_id", "source", "external_id"], name="external_ref_unique"),
        ]


class WearRecord(models.Model):
    """Підтверджений факт використання речей (WEAR_RECORD). Створюється лише вручну, після підтвердження.

    Записи історії використання одягу враховує персоналізована стратегія ранжування (кількість використань речі).
    """

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="wear_records")
    worn_on = models.DateField("Дата використання")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Запис носіння"
        verbose_name_plural = "Записи носіння"
        ordering = ["-worn_on", "-id"]
        constraints = [
            # Ціль складеного FK із WEAR_RECORD_ITEM (user_id, wear_record_id).
            models.UniqueConstraint(fields=["profile", "id"], name="wear_record_owner_id_unique"),
        ]


class WearRecordItem(models.Model):
    """Річ у записі використання (WEAR_RECORD_ITEM). Складений PK (wear_record_id, item_id).

    user_id дублюється, щоб PostgreSQL перевіряла складені FK (user_id, wear_record_id) і (user_id, item_id),
    створені в міграції: у записі можуть бути лише речі того самого власника. Річ з історією використання
    видалити не можна (PROTECT).
    """

    pk = models.CompositePrimaryKey("record", "item")
    record = models.ForeignKey(WearRecord, on_delete=models.CASCADE, db_column="wear_record_id", related_name="lines")
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="wear_lines")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="+")

    class Meta:
        verbose_name = "Річ у записі носіння"
        verbose_name_plural = "Речі в записах носіння"


STRATEGY_CHOICES = [("C", "базова стратегія (за сумісністю)"), ("P", "персоналізована стратегія (для вас)")]


class OutfitRating(models.Model):
    """Оцінка користувачем показаної рекомендації (OUTFIT_RATING): відгук для статистики, аналізу й адаптивного
    ранжування сторінки «Образи» (feedback.py змінює лише порядок; модель C і правила - ні).

    Ідентичність - (user_id, identity_key): SHA-256 від нормалізованих умов рекомендації, стратегії й складу
    (ratings.identity_key). Умови, стратегія, позиція, оцінка моделі C і склад записуються під час першого
    збереження й далі не змінюються; змінюються лише бали за шкалами.
    None у rain і snow - опади не оцінювалися; strategy "" - образ без мітки стратегії (наприклад, режим legacy).
    weather_fit можливий лише за відомої температури (обмеження бази даних).
    """

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="outfit_ratings")
    identity_key = models.CharField(max_length=64)
    day = models.DateField("Дата рекомендації")
    event = models.CharField("Подія", max_length=40)
    venue_key = models.CharField("Місце", max_length=20, blank=True)
    formality = models.PositiveSmallIntegerField("Рівень формальності", null=True, blank=True)
    t_min = models.FloatField(null=True, blank=True)
    t_max = models.FloatField(null=True, blank=True)
    rain = models.BooleanField(null=True, blank=True)
    snow = models.BooleanField(null=True, blank=True)
    strategy = models.CharField("Стратегія", max_length=1, choices=STRATEGY_CHOICES, blank=True)
    position = models.PositiveSmallIntegerField(null=True, blank=True)
    rank = models.PositiveSmallIntegerField()        # місце в загальному списку; position - у блоці стратегії
    model_logit = models.FloatField("Оцінка моделі C на момент показу")
    overall = models.PositiveSmallIntegerField("Загальна оцінка")
    weather_fit = models.PositiveSmallIntegerField("Відповідність погоді", null=True, blank=True)
    occasion_fit = models.PositiveSmallIntegerField("Відповідність події", null=True, blank=True)
    look = models.PositiveSmallIntegerField("Поєднання речей", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Оцінка образу"
        verbose_name_plural = "Оцінки образів"
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["profile", "identity_key"], name="outfit_rating_identity_unique"),
            models.CheckConstraint(condition=models.Q(overall__gte=1, overall__lte=5), name="outfit_rating_overall_1_5"),
            models.CheckConstraint(condition=models.Q(weather_fit__isnull=True) | models.Q(weather_fit__gte=1, weather_fit__lte=5),
                                   name="outfit_rating_weather_1_5"),
            models.CheckConstraint(condition=models.Q(occasion_fit__isnull=True) | models.Q(occasion_fit__gte=1, occasion_fit__lte=5),
                                   name="outfit_rating_occasion_1_5"),
            models.CheckConstraint(condition=models.Q(look__isnull=True) | models.Q(look__gte=1, look__lte=5),
                                   name="outfit_rating_look_1_5"),
            models.CheckConstraint(condition=models.Q(weather_fit__isnull=True) | models.Q(t_min__isnull=False),
                                   name="outfit_rating_weather_needs_temperature"),
            models.CheckConstraint(condition=models.Q(strategy__in=["", "C", "P"]), name="outfit_rating_strategy_valid"),
        ]


class OutfitRatingItem(models.Model):
    """Історичний склад оціненого образу (OUTFIT_RATING_ITEM).

    Копія ідентифікатора, підкатегорії, кольору й ролі лишається й після видалення речі: item стає NULL
    (SET_NULL), тож оцінки не блокують видалення речей. ordinal - порядок речей на картці.
    """

    rating = models.ForeignKey(OutfitRating, on_delete=models.CASCADE, related_name="lines")
    ordinal = models.PositiveSmallIntegerField()
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True, related_name="rating_lines")
    item_ref = models.BigIntegerField("Ідентифікатор речі на момент оцінювання")
    role = models.CharField(max_length=20)
    subcategory_name = models.CharField(max_length=120)
    color_name = models.CharField(max_length=120, blank=True)

    class Meta:
        verbose_name = "Річ в оціненому образі"
        verbose_name_plural = "Речі в оцінених образах"
        ordering = ["rating", "ordinal"]
        constraints = [models.UniqueConstraint(fields=["rating", "ordinal"], name="outfit_rating_item_ordinal_unique")]
