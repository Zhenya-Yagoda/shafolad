"""П'ять підкатегорій прикрас для аксесуарів (з таблиці ролей дослідного модуля, type_status = proposed).

Додаються лише якщо є категорія «Аксесуари» і підкатегорії з такою назвою ще немає. Без описів clip_prompts
(лише ручний вибір). Наявні записи не змінюються. 
"""
from django.db import migrations

NAMES = ["Сережки", "Намисто", "Браслет", "Каблучка", "Годинник"]


def add(apps, schema_editor):
    Category = apps.get_model("wardrobe", "Category")
    Subcategory = apps.get_model("wardrobe", "Subcategory")
    category = Category.objects.filter(name="Аксесуари").first()
    if category is None:
        print("\n  [УВАГА] Категорії «Аксесуари» немає: підкатегорії прикрас не додано. "
              "Завантажте довідники й виконайте python manage.py ensure_jewellery_subcategories.")
        return
    for name in NAMES:
        Subcategory.objects.get_or_create(name=name, defaults={"category": category})


def remove(apps, schema_editor):
    Subcategory = apps.get_model("wardrobe", "Subcategory")
    Subcategory.objects.filter(name__in=NAMES, items__isnull=True, profile_prefs__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("wardrobe", "0008_item_origin_optional_attributes"),
    ]

    operations = [
        migrations.RunPython(add, remove),
    ]
