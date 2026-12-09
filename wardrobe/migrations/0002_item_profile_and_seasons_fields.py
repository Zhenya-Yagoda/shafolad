"""Крок 1 перенесення ITEM на PROFILE: нові поля (поки необов'язкові)."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0002_role_and_profile"),
        ("wardrobe", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="item",
            name="profile",
            field=models.ForeignKey(db_column="user_id", null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name="items", to="accounts.profile", verbose_name="Профіль"),
        ),
        migrations.AddField(model_name="item", name="season_spring", field=models.BooleanField(default=False, verbose_name="Весна")),
        migrations.AddField(model_name="item", name="season_summer", field=models.BooleanField(default=False, verbose_name="Літо")),
        migrations.AddField(model_name="item", name="season_autumn", field=models.BooleanField(default=False, verbose_name="Осінь")),
        migrations.AddField(model_name="item", name="season_winter", field=models.BooleanField(default=False, verbose_name="Зима")),
    ]
