"""Роль облікового запису і таблиця PROFILE.

Для кожного наявного облікового запису з роллю «користувач» створюється
профіль, щоб на наступному кроці перенести на нього предмети гардероба.
"""
import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def create_profiles(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    Profile = apps.get_model("accounts", "Profile")
    for user in User.objects.filter(role="user"):
        Profile.objects.get_or_create(user=user)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="role",
            field=models.CharField(choices=[("user", "користувач"), ("admin", "адміністратор")],
                                   default="user", max_length=10, verbose_name="Роль"),
        ),
        migrations.AddConstraint(
            model_name="user",
            constraint=models.CheckConstraint(condition=models.Q(("role__in", ["user", "admin"])), name="user_role_valid"),
        ),
        migrations.CreateModel(
            name="Profile",
            fields=[
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                                              related_name="profile", serialize=False, to=settings.AUTH_USER_MODEL,
                                              verbose_name="Обліковий запис")),
                ("base_location_name", models.CharField(blank=True, default="", max_length=150, verbose_name="Базова локація")),
                ("base_lat", models.DecimalField(blank=True, decimal_places=5, max_digits=8, null=True, validators=[
                    django.core.validators.MinValueValidator(-90), django.core.validators.MaxValueValidator(90)],
                    verbose_name="Широта")),
                ("base_lon", models.DecimalField(blank=True, decimal_places=5, max_digits=8, null=True, validators=[
                    django.core.validators.MinValueValidator(-180), django.core.validators.MaxValueValidator(180)],
                    verbose_name="Довгота")),
            ],
            options={
                "verbose_name": "Профіль",
                "verbose_name_plural": "Профілі",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("base_lat__isnull", True), models.Q(("base_lat__gte", -90), ("base_lat__lte", 90)), _connector="OR"), name="profile_lat_range"),
                    models.CheckConstraint(condition=models.Q(("base_lon__isnull", True), models.Q(("base_lon__gte", -180), ("base_lon__lte", 180)), _connector="OR"), name="profile_lon_range"),
                ],
            },
        ),
        migrations.RunPython(create_profiles, migrations.RunPython.noop),
    ]
