"""Крок 2: перенесення даних без втрат.

- item.profile = профіль власника (PROFILE.user_id = USER_ACCOUNT.id);
- рядок сезонів "spring,summer" -> чотири логічні поля.
Предметам без жодного сезону встановлюються всі
чотири сезони, щоб виконувалося обмеження Q_i ≠ ∅. Їхні ідентифікатори
виводяться в консоль для ручної перевірки.
"""
from django.db import migrations

CODE_TO_FIELD = {
    "spring": "season_spring",
    "summer": "season_summer",
    "autumn": "season_autumn",
    "winter": "season_winter",
}


def forward(apps, schema_editor):
    Item = apps.get_model("wardrobe", "Item")
    Profile = apps.get_model("accounts", "Profile")
    filled = []
    for item in Item.objects.all():
        profile, _ = Profile.objects.get_or_create(user_id=item.owner_id)
        item.profile_id = profile.pk
        codes = [c.strip() for c in (item.seasons or "").split(",") if c.strip() in CODE_TO_FIELD]
        if not codes:
            codes = list(CODE_TO_FIELD)
            filled.append(item.pk)
        for code in codes:
            setattr(item, CODE_TO_FIELD[code], True)
        item.save(update_fields=["profile", *CODE_TO_FIELD.values()])
    if filled:
        print(
            "\n  [УВАГА] Предмети без сезонів отримали всі чотири сезони: id = "
            + ", ".join(str(pk) for pk in filled)
            + ". Перевірте їх у вебінтерфейсі та виправте за потреби."
        )


def backward(apps, schema_editor):
    Item = apps.get_model("wardrobe", "Item")
    for item in Item.objects.all():
        item.owner_id = item.profile_id
        item.seasons = ",".join(code for code, field in CODE_TO_FIELD.items() if getattr(item, field))
        item.save(update_fields=["owner", "seasons"])


class Migration(migrations.Migration):

    dependencies = [
        ("wardrobe", "0002_item_profile_and_seasons_fields"),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
