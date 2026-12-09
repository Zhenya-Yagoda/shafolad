"""Таблиці PROFILE_COLOR і PROFILE_SUBCATEGORY зі складеними первинними ключами.
"""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0002_role_and_profile"),
        ("wardrobe", "0005_reference_fields_constraints_preferences"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProfileColor",
            fields=[
                ("pk", models.CompositePrimaryKey("profile", "color", blank=True, editable=False,
                                                  primary_key=True, serialize=False)),
                ("profile", models.ForeignKey(db_column="user_id", on_delete=django.db.models.deletion.CASCADE,
                                              related_name="color_prefs", to="accounts.profile")),
                ("color", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                            related_name="profile_prefs", to="wardrobe.color")),
                ("preference", models.CharField(choices=[("preferred", "бажаний"), ("unpreferred", "небажаний")],
                                                max_length=12)),
            ],
            options={
                "verbose_name": "Вподобання щодо кольору",
                "verbose_name_plural": "Вподобання щодо кольорів",
                "constraints": [models.CheckConstraint(
                    condition=models.Q(("preference__in", ["preferred", "unpreferred"])),
                    name="profile_color_pref_valid")],
            },
        ),
        migrations.CreateModel(
            name="ProfileSubcategory",
            fields=[
                ("pk", models.CompositePrimaryKey("profile", "subcategory", blank=True, editable=False,
                                                  primary_key=True, serialize=False)),
                ("profile", models.ForeignKey(db_column="user_id", on_delete=django.db.models.deletion.CASCADE,
                                              related_name="subcategory_prefs", to="accounts.profile")),
                ("subcategory", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                  related_name="profile_prefs", to="wardrobe.subcategory")),
                ("preference", models.CharField(choices=[("preferred", "бажана"), ("excluded", "виключена")],
                                                max_length=12)),
            ],
            options={
                "verbose_name": "Вподобання щодо підкатегорії",
                "verbose_name_plural": "Вподобання щодо підкатегорій",
                "constraints": [models.CheckConstraint(
                    condition=models.Q(("preference__in", ["preferred", "excluded"])),
                    name="profile_subcat_pref_valid")],
            },
        ),
    ]
