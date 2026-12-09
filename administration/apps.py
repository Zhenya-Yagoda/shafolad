from django.apps import AppConfig


class AdministrationConfig(AppConfig):
    """Адміністративна підсистема: облікові записи, агрегована статистика, журнал системних подій і аналіз рекомендацій.

    Статус облікового запису - наявне поле User.is_active; статистика рахується з наявних таблиць і журналу подій
    (власна модель SystemEvent, administration/models.py). Django Admin не використовується."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "administration"
    verbose_name = "Адміністрування"
