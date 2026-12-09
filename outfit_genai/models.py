"""Моделі генеративної візуалізації та оцінювання образів і капсул.

- GeneratedOutfitImage - згенероване ШІ-зображення образу;
- GeneratedOutfitEvaluation - оцінка образу засобами ШІ;
- OutfitEvaluationComparison - пара оцінок образу користувачем та ШІ;
- CapsuleVisualization - колаж зображень вибраних комплектів капсули;
- CapsuleAIEvaluation - оцінка результату формування капсули засобами ШІ.

Спільні стани записів генерації та оцінювання:
- pending - спробу зарезервовано, повторний запит із тим самим ключем блокується;
- done - результат отримано та збережено;
- failed - помилка або непридатна відповідь сервісу;
- unknown - результат звернення та можливі витрати невідомі.

Повторна спроба після failed або unknown потребує окремого підтвердження користувача.
Записи належать профілю безпосередньо або через пов'язану оцінку користувача.
Зображення та колажі зберігаються у приватному медіасховищі.
Видалення відповідних файлів забезпечують сигнали post_delete.
"""
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver

from accounts.models import Profile

STATUS_PENDING, STATUS_DONE, STATUS_FAILED, STATUS_UNKNOWN = "pending", "done", "failed", "unknown"
STATUS_CHOICES = [
    (STATUS_PENDING, "генерується"),
    (STATUS_DONE, "готово"),
    (STATUS_FAILED, "помилка (відповідь сервісу отримано)"),
    (STATUS_UNKNOWN, "результат невідомий (тайм-аут або обрив зв'язку)"),
]


def image_path(instance, filename):
    return f"genai/{instance.profile_id}/{instance.cache_key}.png"


class GeneratedOutfitImage(models.Model):
    """GENERATED_OUTFIT_IMAGE: метадані згенерованого зображення образу.

        Унікальність пари (user_id, cache_key) забезпечує повторне використання готового результату.
        Стан pending запобігає одночасним запитам із тим самим ключем.

        attempts - загальна кількість зарезервованих спроб за ключем;
        attempts_on_day - кількість спроб за останній день звернення;
        last_attempt_on - дата останньої спроби.

        Лічильники збільшуються під час резервування, а не фактичного звернення до API.
        """

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="genai_images")
    cache_key = models.CharField(max_length=64)
    image = models.ImageField(upload_to=image_path, max_length=255, blank=True)
    model = models.CharField("Модель", max_length=80)
    prompt_version = models.CharField("Версія шаблону запиту", max_length=20)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    error = models.CharField(max_length=300, blank=True)
    requested_at = models.DateTimeField("Останній запит до API")
    finished_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    input_tokens = models.PositiveIntegerField(null=True, blank=True)
    output_tokens = models.PositiveIntegerField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_attempt_on = models.DateField(null=True, blank=True)
    attempts_on_day = models.PositiveSmallIntegerField(default=0)
    # Склад образу на момент генерації (для сторінки «Мої ШІ-зображення»): [{"pk", "role", "subcategory", "color"}]
    # у порядку колажу. Лише для показу; у запит до Gemini не входить. Порожній - склад не записано.
    items = models.JSONField(default=list, blank=True)

    class Meta:
        verbose_name = "Згенероване зображення образу"
        verbose_name_plural = "Згенеровані зображення образів"
        constraints = [
            models.UniqueConstraint(fields=["profile", "cache_key"], name="genai_image_profile_key_unique"),
            models.CheckConstraint(condition=models.Q(status__in=[s for s, _ in STATUS_CHOICES]),
                                   name="genai_image_status_valid"),
        ]


@receiver(post_delete, sender=GeneratedOutfitImage)
def _delete_file(sender, instance, **kwargs):
    if instance.image:
        instance.image.delete(save=False)


EVAL_CRITERIA = ("overall", "weather_fit", "occasion_fit", "look")


def _score_check(name, prefix):
    return models.CheckConstraint(condition=models.Q(**{f"{name}__isnull": True}) |
                                  models.Q(**{f"{name}__gte": 1, f"{name}__lte": 5}), name=f"{prefix}_{name}_1_5")


class GeneratedOutfitEvaluation(models.Model):
    """Допоміжна оцінка образу генеративною моделлю (Gemini) за шкалою 1-5 і чотирма критеріями.

    Одна відповідь на ключ: (user_id, eval_key) унікальні. eval_key - SHA-256 від фактичних вхідних даних запиту
    (пікселі колажу оригінальних фото, текст із характеристиками речей і умовами, системна інструкція зі шкалою,
    модель і версія промпту). Зміна фото, характеристик, умов або шкали дає новий ключ; за незмінних даних
    повторного платного запиту немає. Оцінки користувача, бал моделі C, добірка й позиція в запит не входять.
    Порожній бал - модель повідомила, що даних для висновку недостатньо (або погоду не оцінювали без температури).
    Статуси й лічильники спроб - як у GeneratedOutfitImage."""

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="genai_evaluations")
    eval_key = models.CharField(max_length=64)
    model = models.CharField("Модель", max_length=80)
    prompt_version = models.CharField("Версія шкали й промпту", max_length=20)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    overall = models.PositiveSmallIntegerField("Загальна оцінка", null=True, blank=True)
    weather_fit = models.PositiveSmallIntegerField("Відповідність погоді", null=True, blank=True)
    occasion_fit = models.PositiveSmallIntegerField("Відповідність події", null=True, blank=True)
    look = models.PositiveSmallIntegerField("Поєднання речей", null=True, blank=True)
    reasons = models.JSONField("Пояснення за критеріями", default=dict, blank=True)
    items = models.JSONField("Склад на момент запиту", default=list, blank=True)
    context = models.JSONField("Умови на момент запиту", default=dict, blank=True)
    error = models.CharField(max_length=300, blank=True)
    requested_at = models.DateTimeField("Останній запит до API")
    finished_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    input_tokens = models.PositiveIntegerField(null=True, blank=True)
    output_tokens = models.PositiveIntegerField("Вихідні токени (разом із роздумами)", null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_attempt_on = models.DateField(null=True, blank=True)
    attempts_on_day = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "Оцінка образу генеративною моделлю"
        verbose_name_plural = "Оцінки образів генеративною моделлю"
        constraints = [
            models.UniqueConstraint(fields=["profile", "eval_key"], name="genai_eval_profile_key_unique"),
            models.CheckConstraint(condition=models.Q(status__in=[s for s, _ in STATUS_CHOICES]),
                                   name="genai_eval_status_valid"),
            *[_score_check(n, "genai_eval") for n in EVAL_CRITERIA],
        ]


class OutfitEvaluationComparison(models.Model):
    """Пара «оцінка користувача - оцінка Gemini» 

    Створюється, коли користувач для своєї вже збереженої оцінки отримав оцінку Gemini. Бали користувача
    копіюються на момент запиту: подальше редагування оцінки користувача пару не змінює. Сама оцінка
    користувача (OutfitRating) не змінюється."""

    rating = models.OneToOneField("outfits.OutfitRating", on_delete=models.CASCADE, related_name="ai_comparison")
    evaluation = models.ForeignKey(GeneratedOutfitEvaluation, on_delete=models.CASCADE, related_name="comparisons")
    user_overall = models.PositiveSmallIntegerField("Загальна (користувач, на момент запиту)")
    user_weather_fit = models.PositiveSmallIntegerField(null=True, blank=True)
    user_occasion_fit = models.PositiveSmallIntegerField(null=True, blank=True)
    user_look = models.PositiveSmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Порівняння оцінок користувача й Gemini"
        verbose_name_plural = "Порівняння оцінок користувача й Gemini"
        ordering = ["-created_at", "-id"]
        constraints = [_score_check(f"user_{n}", "genai_cmp") for n in EVAL_CRITERIA]


def capsule_collage_path(instance, filename):
    return f"genai/{instance.profile_id}/capsules/{filename}"


class CapsuleVisualization(models.Model):
    """CAPSULE_VISUALIZATION: колаж ШІ-зображень вибраних комплектів збереженої капсули.

    Зберігає лише колаж, вибрані панелі та знімок їхніх підписів. Зображення окремих комплектів лишаються в
    GeneratedOutfitImage (тут - лише посилання на них у panels), тож дубльованого сховища немає.
    content_key - відбиток складу капсули на момент складання: після «Замінити збережену» колаж стає застарілим."""

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id",
                                related_name="capsule_visualizations")
    capsule = models.OneToOneField("capsules.Capsule", on_delete=models.CASCADE, related_name="ai_visualization")
    selection = models.JSONField("Номери комплектів у колажі", default=list, blank=True)
    # [{"kit", "outfit", "kit_no", "base", "label", "image_id", "cache_key",
    #   "items": [{"pk", "subcategory", "color", "role", "removable"}]}] - знімок на момент складання
    panels = models.JSONField("Панелі колажу й підписи", default=list, blank=True)
    content_key = models.CharField(max_length=64)
    collage = models.ImageField(upload_to=capsule_collage_path, max_length=255, blank=True)
    layout_version = models.CharField(max_length=20)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "ШІ-візуалізація капсули"
        verbose_name_plural = "ШІ-візуалізації капсул"


@receiver(post_delete, sender=CapsuleVisualization)
def _delete_collage(sender, instance, **kwargs):
    if instance.collage:
        instance.collage.delete(save=False)


CAPSULE_EVAL_CRITERIA = ("overall", "weather_fit", "purpose_fit", "combinability", "compactness", "sufficiency")


class CapsuleAIEvaluation(models.Model):
    """CAPSULE_AI_EVALUATION: допоміжна оцінка результату капсули (збереженої капсули або ще не збереженої чернетки
    конструктора) генеративною моделлю (Gemini) за шкалою 1-5.

    Критерії ті самі, що й в оцінці користувача (capsules.CapsuleRating, RATING_SCALE_FIELDS), із тим самим змістом.
    Загальна оцінка - окреме цілісне судження, а не середнє критеріїв. Порожній бал - модель повідомила, що даних
    для висновку недостатньо (це не низька оцінка).

    Одна відповідь на ключ: (user_id, eval_key) унікальні. eval_key - SHA-256 від фактичних вхідних даних запиту
    (пікселі колажу оригінальних фото речей, текст зі структурованим описом капсули, системна інструкція, схема,
    модель і версія інструкції). result_key - відбиток результату капсули (той самий, що в CapsuleRating): зв'язок
    з оцінкою користувача для статистики. Бали користувача копіюються на момент запиту (user_*), тож подальше
    редагування оцінки користувача після перегляду відповіді не змінює пари для порівняння. Самі фото не
    зберігаються - лише відбиток колажу в snapshot.

    Належність: profile (обов'язково) + result_key (результат) - для чернетки і для збереженої капсули однаково.
    capsule - необов'язковий зв'язок зі збереженою капсулою цього результату: для чернетки порожній (тимчасових
    капсул немає), після збереження встановлюється (capsule_eval.link_saved), після видалення капсули - SET_NULL
    (запис і знімок лишаються як історія, так само як CapsuleRating)."""

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id",
                                related_name="capsule_ai_evaluations")
    capsule = models.ForeignKey("capsules.Capsule", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="ai_evaluations")
    result_key = models.CharField(max_length=64)
    eval_key = models.CharField(max_length=64)
    model = models.CharField("Модель", max_length=80)
    prompt_version = models.CharField("Версія інструкції", max_length=20)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    overall = models.PositiveSmallIntegerField("Загальна оцінка", null=True, blank=True)
    weather_fit = models.PositiveSmallIntegerField("Погода / сезон", null=True, blank=True)
    purpose_fit = models.PositiveSmallIntegerField("Призначення", null=True, blank=True)
    combinability = models.PositiveSmallIntegerField("Поєднуваність", null=True, blank=True)
    compactness = models.PositiveSmallIntegerField("Компактність", null=True, blank=True)
    sufficiency = models.PositiveSmallIntegerField("Достатність", null=True, blank=True)
    reasons = models.JSONField("Пояснення за критеріями", default=dict, blank=True)
    summary = models.CharField("Коротке пояснення", max_length=400, blank=True)
    remarks = models.JSONField("Зауваження (до 3)", default=list, blank=True)
    snapshot = models.JSONField("Структуровані вхідні дані", default=dict, blank=True)
    # оцінка користувача на момент запиту (для незалежного порівняння)
    user_rating = models.ForeignKey("capsules.CapsuleRating", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="ai_evaluations")
    user_overall = models.PositiveSmallIntegerField(null=True, blank=True)
    user_weather_fit = models.PositiveSmallIntegerField(null=True, blank=True)
    user_purpose_fit = models.PositiveSmallIntegerField(null=True, blank=True)
    user_combinability = models.PositiveSmallIntegerField(null=True, blank=True)
    user_compactness = models.PositiveSmallIntegerField(null=True, blank=True)
    user_sufficiency = models.PositiveSmallIntegerField(null=True, blank=True)
    user_rated_at = models.DateTimeField("Оцінку користувача змінено востаннє (на момент запиту)", null=True,
                                         blank=True)
    # стан запиту й лічильники
    error = models.CharField(max_length=300, blank=True)
    requested_at = models.DateTimeField("Останній запит до API")
    finished_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    input_tokens = models.PositiveIntegerField(null=True, blank=True)
    output_tokens = models.PositiveIntegerField("Вихідні токени (разом із роздумами)", null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    failures = models.PositiveSmallIntegerField("Невдалі спроби (помилка або невідомий результат)", default=0)
    last_attempt_on = models.DateField(null=True, blank=True)
    attempts_on_day = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "Оцінка капсули генеративною моделлю"
        verbose_name_plural = "Оцінки капсул генеративною моделлю"
        ordering = ["-requested_at", "-id"]
        indexes = [models.Index(fields=["profile", "result_key"], name="genai_cap_eval_result")]
        constraints = [
            models.UniqueConstraint(fields=["profile", "eval_key"], name="genai_cap_eval_profile_key_unique"),
            models.CheckConstraint(condition=models.Q(status__in=[s for s, _ in STATUS_CHOICES]),
                                   name="genai_cap_eval_status_valid"),
            *[_score_check(n, "genai_cap_eval") for n in CAPSULE_EVAL_CRITERIA],
            *[_score_check(f"user_{n}", "genai_cap_eval") for n in CAPSULE_EVAL_CRITERIA],
        ]
