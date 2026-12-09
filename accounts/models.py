"""Обліковий запис і профіль користувача (таблиці accounts_user і accounts_profile).

User - обліковий запис: вхід за унікальною електронною адресою, пароль зберігається лише як хеш із сіллю,
роль системи (role: «користувач» або «адміністратор») і статус (is_active: True - активний, False -
заблокований без видалення даних).

Profile - профіль ролі «користувач» (зв'язок 1:0..1 з обліковим записом, первинний ключ user_id). До профілю
прив'язуються персональні дані: предмети гардероба, образи, капсули, події календаря, оцінки та персональні
параметри. Адміністратор профілю не має, тому не отримує доступу до персональних даних (accounts/permissions.py).
"""
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

ROLE_USER = "user"
ROLE_ADMIN = "admin"
ROLE_CHOICES = [
    (ROLE_USER, "користувач"),
    (ROLE_ADMIN, "адміністратор"),
]


class UserManager(BaseUserManager):
    """Створення облікових записів з електронною адресою замість імені користувача."""

    use_in_migrations = True

    def create_user(self, email, password=None, **extra_fields):
        """Створює обліковий запис із хешованим паролем; використовують службові команди й тести.

        Реєстрація через вебформу цей метод не викликає: обліковий запис зберігає RegistrationForm.
        """
        if not email:
            raise ValueError("Адреса електронної пошти є обов'язковою.")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        """Створює обліковий запис адміністратора через стандартну команду Django createsuperuser.

        У системі для створення облікових записів адміністраторів
        передбачено окрему команду create_admin_account.
        Доступ до адміністративних функцій визначається полем role.
        """
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("role", ROLE_ADMIN)
        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    """Обліковий запис системи: електронна адреса як ідентифікатор входу, роль і статус."""

    email = models.EmailField("Електронна пошта", unique=True)
    role = models.CharField("Роль", max_length=10, choices=ROLE_CHOICES, default=ROLE_USER)
    # False - обліковий запис заблоковано адміністратором: вхід неможливий, дані зберігаються.
    is_active = models.BooleanField("Активний", default=True)
    # Службова ознака Django; на ролі та доступ у системі не впливає.
    is_staff = models.BooleanField("Персонал", default=False)
    date_joined = models.DateTimeField("Дата реєстрації", default=timezone.now)

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        verbose_name = "Обліковий запис"
        verbose_name_plural = "Облікові записи"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=[ROLE_USER, ROLE_ADMIN]),
                name="user_role_valid",
            ),
        ]

    def __str__(self):
        return self.email

    @property
    def is_wardrobe_user(self):
        return self.role == ROLE_USER


class Profile(models.Model):
    """Профіль користувача: визначає належність персональних даних і зберігає базове місто та погодні параметри.

    Створюється автоматично лише для облікових записів з роллю «користувач» (accounts/signals.py).
    """

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, primary_key=True, related_name="profile", verbose_name="Обліковий запис"
    )
    base_location_name = models.CharField("Базова локація", max_length=150, blank=True, default="")
    # Координати базового міста: типове місце для прогнозу погоди (Open-Meteo) в «Образах», капсулах і календарі.
    base_lat = models.DecimalField(
        "Широта", max_digits=8, decimal_places=5, null=True, blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    base_lon = models.DecimalField(
        "Довгота", max_digits=8, decimal_places=5, null=True, blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )
    # Персональні погодні параметри: зберігаються лише значення, змінені користувачем, і режим
    # (формат - outfits/services/weather_settings.py). Порожній словник - діють запропоновані системою значення.
    weather_settings = models.JSONField("Погодні налаштування", default=dict, blank=True)

    class Meta:
        verbose_name = "Профіль"
        verbose_name_plural = "Профілі"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(base_lat__isnull=True) | models.Q(base_lat__gte=-90, base_lat__lte=90),
                name="profile_lat_range",
            ),
            models.CheckConstraint(
                condition=models.Q(base_lon__isnull=True) | models.Q(base_lon__gte=-180, base_lon__lte=180),
                name="profile_lon_range",
            ),
        ]

    def __str__(self):
        return f"Профіль {self.user_id}"
