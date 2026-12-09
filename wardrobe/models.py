"""Довідники, персональні параметри та предмет гардероба.

Таблиці модуля: wardrobe_category, wardrobe_subcategory, wardrobe_color (довідники категорій K, підкатегорій S
і кольорів C), wardrobe_profilecolor і wardrobe_profilesubcategory (уподобання користувача C⁺, C⁻, S⁺, S⁻),
wardrobe_item (предмет гардероба). Довідники заповнюються з reference_data/*.csv командою load_reference_data.

Обліковий запис і профіль описано в accounts, історію використання одягу, оцінки та векторні представлення
предметів - в outfits, капсули - в capsules, календарні події й плани - в planner.
"""
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from accounts.models import Profile

SEASON_FIELDS = [
    ("season_spring", "весна"),
    ("season_summer", "літо"),
    ("season_autumn", "осінь"),
    ("season_winter", "зима"),
]

# Дискретні шкали формальності F = {1, 2, 3} і утеплення W = {1, 2, 3}.
FORMALITY_CHOICES = [
    (1, "повсякденний"),
    (2, "напівформальний"),
    (3, "формальний"),
]
WARMTH_CHOICES = [
    (1, "легкий"),
    (2, "середній"),
    (3, "теплий"),
]
LEVEL_VALUES = [1, 2, 3]

STATUS_AVAILABLE = "available"
STATUS_TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
STATUS_RETIRED = "retired"
STATUS_CHOICES = [
    (STATUS_AVAILABLE, "доступний"),
    (STATUS_TEMPORARILY_UNAVAILABLE, "тимчасово недоступний"),
    (STATUS_RETIRED, "вибув з гардеробу"),
]
STATUS_VALUES = [code for code, _ in STATUS_CHOICES]

# Походження предмета: доданий користувачем або імпортований з імітаційного гардероба Polyvore. В імпортованих
# предметах характеристики, яких немає у вихідних даних, зберігаються порожніми: порожнє значення означає
# «не підтверджено», а не «невідомо назавжди».
ORIGIN_USER = "user"
ORIGIN_POLYVORE = "polyvore_import"
ORIGIN_CHOICES = [
    (ORIGIN_USER, "додано користувачем"),
    (ORIGIN_POLYVORE, "імпорт Polyvore"),
]

# Походження основного кольору: підтверджено користувачем або визначено автоматично (видалення фону U²-Net,
# k-середніх у CIELAB). Автоматичне значення не вважається підтвердженим: його може замінити повторне пакетне
# визначення кольору демонстраційного профілю (команда detect_demo_colors з параметром --refresh-auto).
COLOR_SOURCE_USER = "user"
COLOR_SOURCE_AUTO = "auto"
COLOR_SOURCE_CHOICES = [
    (COLOR_SOURCE_USER, "підтверджено користувачем"),
    (COLOR_SOURCE_AUTO, "визначено автоматично"),
]

# Види уподобань: для кольорів - бажаний / небажаний (C⁺, C⁻), для підкатегорій - бажана / виключена (S⁺, S⁻).
PREF_PREFERRED = "preferred"
PREF_UNPREFERRED = "unpreferred"
PREF_EXCLUDED = "excluded"
COLOR_PREFERENCE_CHOICES = [(PREF_PREFERRED, "бажаний"), (PREF_UNPREFERRED, "небажаний")]
SUBCATEGORY_PREFERENCE_CHOICES = [(PREF_PREFERRED, "бажана"), (PREF_EXCLUDED, "виключена")]

level_validators = [MinValueValidator(1), MaxValueValidator(3)]


def level_in_range(field, nullable=False):
    """Умова CHECK: значення поля належить шкалі {1, 2, 3}; за nullable=True допускається також NULL."""
    q = models.Q(**{f"{field}__in": LEVEL_VALUES})
    if nullable:
        q |= models.Q(**{f"{field}__isnull": True})
    return q


class Category(models.Model):
    """Довідник категорій предметів (множина K)."""

    name = models.CharField("Назва", max_length=80, unique=True)
    # Ознака участі категорії в рекомендаціях. Відбір підкатегорій для генерації образів модуль outfits виконує за
    # узгодженим з нею довідником правил (outfits/engine/configs/subcategory_roles.csv, стовпець in_generation);
    # саме поле читає перелік предметів для побажань до образу в календарі (planner/views._preference_items).
    used_in_outfits = models.BooleanField("Використовується в образах", default=True)

    class Meta:
        verbose_name = "Категорія"
        verbose_name_plural = "Категорії"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Subcategory(models.Model):
    """Довідник підкатегорій (множина S); поле category задає відображення φ_K : S → K.

    Поля def_* призначені для типових характеристик підкатегорії; у reference_data/subcategories.csv вони порожні.
    Довідкові характеристики φ_A(s) (типові сезони, верхня межа формальності, діапазон утеплення) задає
    конфігурація правил формування образів (outfits/engine/configs/subcategory_context.csv), а не ці поля.
    clip_prompts - текстові описи для визначення підкатегорії за фото моделлю FashionCLIP (кілька описів через «|»).
    """

    name = models.CharField("Назва", max_length=80, unique=True)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="subcategories", verbose_name="Категорія")
    clip_prompts = models.TextField("Текстові описи для FashionCLIP", blank=True, default="")
    def_spring = models.BooleanField("Попередньо: весна", default=False)
    def_summer = models.BooleanField("Попередньо: літо", default=False)
    def_autumn = models.BooleanField("Попередньо: осінь", default=False)
    def_winter = models.BooleanField("Попередньо: зима", default=False)
    # NULL - значення в довіднику не задано.
    def_formality_min = models.PositiveSmallIntegerField("Попередньо: мін. формальність", null=True, blank=True,
                                                         validators=level_validators)
    def_formality_max = models.PositiveSmallIntegerField("Попередньо: макс. формальність", null=True, blank=True,
                                                         validators=level_validators)
    def_warmth = models.PositiveSmallIntegerField("Попередньо: утеплення", null=True, blank=True,
                                                  validators=level_validators)

    class Meta:
        verbose_name = "Підкатегорія"
        verbose_name_plural = "Підкатегорії"
        ordering = ["category__name", "name"]
        constraints = [
            models.CheckConstraint(condition=level_in_range("def_formality_min", True), name="subcat_def_fmin_range"),
            models.CheckConstraint(condition=level_in_range("def_formality_max", True), name="subcat_def_fmax_range"),
            models.CheckConstraint(condition=level_in_range("def_warmth", True), name="subcat_def_warmth_range"),
            models.CheckConstraint(
                condition=models.Q(def_formality_min__isnull=True)
                | models.Q(def_formality_max__isnull=True)
                | models.Q(def_formality_min__lte=models.F("def_formality_max")),
                name="subcat_def_fmin_le_fmax",
            ),
        ]

    def __str__(self):
        return self.name

    def phi_a(self):
        """Значення полів def_* підкатегорії для попереднього заповнення форми предмета; None - значення не задано.

        Використовує wardrobe/views._phi_a_table: якщо сезони тут порожні, вона підставляє типові сезони
        з конфігурації правил формування образів.
        """
        seasons = [f for f, flag in zip(
            ["season_spring", "season_summer", "season_autumn", "season_winter"],
            [self.def_spring, self.def_summer, self.def_autumn, self.def_winter],
        ) if flag]
        return {
            "category": self.category.name,
            "seasons": seasons,
            "formality_min": self.def_formality_min,
            "formality_max": self.def_formality_max,
            "warmth": self.def_warmth,
        }


class Color(models.Model):
    """Довідник основних кольорів (множина C, палітра з 13 кольорів)."""

    name = models.CharField("Назва", max_length=40, unique=True)
    # Еталонні координати CIELAB для автоматичного визначення кольору; завантажуються командою
    # load_color_lab_reference з reference_data/color_lab_reference.csv.
    lab_l = models.FloatField("L*", null=True, blank=True)
    lab_a = models.FloatField("a*", null=True, blank=True)
    lab_b = models.FloatField("b*", null=True, blank=True)

    class Meta:
        verbose_name = "Колір"
        verbose_name_plural = "Кольори"
        ordering = ["name"]

    def __str__(self):
        return self.name


class ProfileColor(models.Model):
    """Уподобання користувача щодо кольорів: бажані (C⁺) і небажані (C⁻) кольори.

    Складений первинний ключ (user_id, color_id) допускає для кольору лише одне уподобання, тому колір не може
    бути одночасно бажаним і небажаним (C⁺ ∩ C⁻ = ∅). Колір, на який є уподобання, не можна видалити (PROTECT).
    """

    pk = models.CompositePrimaryKey("profile", "color")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="color_prefs")
    color = models.ForeignKey(Color, on_delete=models.PROTECT, related_name="profile_prefs")
    preference = models.CharField(max_length=12, choices=COLOR_PREFERENCE_CHOICES)

    class Meta:
        verbose_name = "Вподобання щодо кольору"
        verbose_name_plural = "Вподобання щодо кольорів"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(preference__in=[PREF_PREFERRED, PREF_UNPREFERRED]),
                name="profile_color_pref_valid",
            ),
        ]


class ProfileSubcategory(models.Model):
    """Уподобання користувача щодо підкатегорій: бажані (S⁺) і виключені (S⁻) підкатегорії.

    Складений первинний ключ (user_id, subcategory_id) гарантує S⁺ ∩ S⁻ = ∅. Предмети виключених підкатегорій
    не беруть участі у формуванні образів.
    """

    pk = models.CompositePrimaryKey("profile", "subcategory")
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id", related_name="subcategory_prefs")
    subcategory = models.ForeignKey(Subcategory, on_delete=models.PROTECT, related_name="profile_prefs")
    preference = models.CharField(max_length=12, choices=SUBCATEGORY_PREFERENCE_CHOICES)

    class Meta:
        verbose_name = "Вподобання щодо підкатегорії"
        verbose_name_plural = "Вподобання щодо підкатегорій"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(preference__in=[PREF_PREFERRED, PREF_EXCLUDED]),
                name="profile_subcat_pref_valid",
            ),
        ]


def item_photo_path(instance, filename):
    """Шлях до початкового зображення: MEDIA_ROOT/items/<id профілю>/ - окрема папка для кожного профілю."""
    return f"items/{instance.profile_id}/{filename}"


def item_processed_path(instance, filename):
    """Шлях до зображення без фону: підпапка nobg у папці профілю."""
    return f"items/{instance.profile_id}/nobg/{filename}"


class Item(models.Model):
    """Предмет гардероба, що належить одному профілю.

    Позначення характеристик предмета: a_i - властивість image, s_i - subcategory, k_i - властивість category,
    c_i - color, Q_i - поля season_*, f_i^min і f_i^max - formality_min і formality_max, w_i - warmth,
    p_i - cost, z_i - status, t_i - added_at.

    Для предметів, доданих користувачем (origin="user"), колір, сезонність і межі формальності обов'язкові
    (обмеження CHECK нижче). Для імпортованого імітаційного гардероба Polyvore вони можуть бути порожніми.
    """

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, db_column="user_id",
                                related_name="items", verbose_name="Профіль")
    original_image = models.ImageField("Початкове зображення", upload_to=item_photo_path, max_length=255)
    # Заповнюється, лише якщо користувач прийняв результат видалення фону; інакше використовується original_image.
    processed_image = models.ImageField("Зображення без фону", upload_to=item_processed_path,
                                        max_length=255, null=True, blank=True)
    subcategory = models.ForeignKey(Subcategory, on_delete=models.PROTECT, related_name="items", verbose_name="Підкатегорія")
    color = models.ForeignKey(Color, on_delete=models.PROTECT, related_name="items", verbose_name="Основний колір",
                              null=True, blank=True)
    color_source = models.CharField("Походження кольору", max_length=10, choices=COLOR_SOURCE_CHOICES,
                                    default=COLOR_SOURCE_USER)
    season_spring = models.BooleanField("Весна", default=False)
    season_summer = models.BooleanField("Літо", default=False)
    season_autumn = models.BooleanField("Осінь", default=False)
    season_winter = models.BooleanField("Зима", default=False)
    formality_min = models.PositiveSmallIntegerField("Мінімальний рівень формальності", null=True, blank=True,
                                                     choices=FORMALITY_CHOICES, validators=level_validators)
    formality_max = models.PositiveSmallIntegerField("Максимальний рівень формальності", null=True, blank=True,
                                                     choices=FORMALITY_CHOICES, validators=level_validators)
    warmth = models.PositiveSmallIntegerField("Рівень утеплення", choices=WARMTH_CHOICES, validators=level_validators,
                                              null=True, blank=True)
    cost = models.DecimalField("Вартість, грн", max_digits=10, decimal_places=2, null=True, blank=True)
    status = models.CharField("Статус доступності", max_length=30, choices=STATUS_CHOICES, default=STATUS_AVAILABLE)
    origin = models.CharField("Походження", max_length=20, choices=ORIGIN_CHOICES, default=ORIGIN_USER)
    added_at = models.DateField("Дата додавання", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Предмет гардероба"
        verbose_name_plural = "Предмети гардероба"
        ordering = ["-added_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=level_in_range("formality_min", True), name="item_fmin_range"),
            models.CheckConstraint(condition=level_in_range("formality_max", True), name="item_fmax_range"),
            models.CheckConstraint(condition=level_in_range("warmth", True), name="item_warmth_range"),
            models.CheckConstraint(
                condition=models.Q(formality_min__isnull=True, formality_max__isnull=True)
                | models.Q(formality_min__isnull=False, formality_max__isnull=False,
                           formality_min__lte=models.F("formality_max")),
                name="item_formality_min_le_max",
            ),
            models.CheckConstraint(
                condition=models.Q(cost__isnull=True) | models.Q(cost__gte=0),
                name="item_cost_non_negative",
            ),
            models.CheckConstraint(condition=models.Q(status__in=STATUS_VALUES), name="item_status_valid"),
            models.CheckConstraint(condition=models.Q(origin__in=[ORIGIN_USER, ORIGIN_POLYVORE]), name="item_origin_valid"),
            # Q_i ≠ ∅ для предметів користувача: потрібен хоча б один сезон.
            # Для імпортованих предметів порожні сезони означають «не підтверджено».
            models.CheckConstraint(
                condition=models.Q(origin=ORIGIN_POLYVORE)
                | models.Q(season_spring=True) | models.Q(season_summer=True)
                | models.Q(season_autumn=True) | models.Q(season_winter=True),
                name="item_at_least_one_season",
            ),
            # Для предметів користувача колір і формальність обов'язкові. Утеплення необов'язкове:
            # порожнє значення означає, що правила формування образів (outfits/engine/context_rules.py)
            # використовують довідковий діапазон утеплення підкатегорії.
            models.CheckConstraint(
                condition=models.Q(origin=ORIGIN_POLYVORE)
                | models.Q(color__isnull=False, formality_min__isnull=False, formality_max__isnull=False),
                name="item_user_attributes_required",
            ),
            models.CheckConstraint(condition=models.Q(color_source__in=[COLOR_SOURCE_USER, COLOR_SOURCE_AUTO]),
                                   name="item_color_source_valid"),
            # Ціль складених зовнішніх ключів (user_id, item_id) таблиць capsules_capsuleitem,
            # capsules_capsuleoutfititem і outfits_wearrecorditem (SQL у міграціях capsules 0001 і outfits 0002):
            # предмет у капсулі чи в записі історії використання належить тому самому профілю.
            models.UniqueConstraint(fields=["profile", "id"], name="item_owner_id_unique"),
        ]

    def __str__(self):
        return f"{self.subcategory} ({self.color})" if self.color_id else str(self.subcategory)

    @property
    def category(self):
        """Категорія предмета k_i = φ_K(s_i): визначається через підкатегорію."""
        return self.subcategory.category

    @property
    def is_imported(self):
        return self.origin == ORIGIN_POLYVORE

    @property
    def season_names(self):
        return [label for field, label in SEASON_FIELDS if getattr(self, field)]

    @property
    def image(self):
        """Зображення a_i: без фону, якщо користувач його прийняв, інакше початкове."""
        return self.processed_image if self.processed_image else self.original_image
