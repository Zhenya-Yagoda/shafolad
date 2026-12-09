"""Крок 3: видалення старих полів і перейменування відповідно до моделі ITEM.

photo -> original_image, price -> cost, primary_color -> color.
Дані та файли не змінюються: перейменовуються лише стовпці.
"""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("wardrobe", "0003_copy_owner_and_seasons"),
    ]

    operations = [
        migrations.RemoveConstraint(model_name="item", name="item_price_non_negative"),
        migrations.RemoveField(model_name="item", name="owner"),
        migrations.RemoveField(model_name="item", name="seasons"),
        migrations.AlterField(
            model_name="item",
            name="profile",
            field=models.ForeignKey(db_column="user_id", on_delete=django.db.models.deletion.CASCADE,
                                    related_name="items", to="accounts.profile", verbose_name="Профіль"),
        ),
        migrations.RenameField(model_name="item", old_name="photo", new_name="original_image"),
        migrations.RenameField(model_name="item", old_name="price", new_name="cost"),
        migrations.RenameField(model_name="item", old_name="primary_color", new_name="color"),
    ]
