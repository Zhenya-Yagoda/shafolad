from django.apps import AppConfig


class OutfitVisualizationConfig(AppConfig):
    """Дошка образу: незалежний модуль показу рекомендованого образу з фото речей.

    Дошка будується в браузері
    з даних, які картка образу вже має; фото беруться з наявної адреси, доступної лише власнику, і нікуди не
    передаються. Вимкнення: OUTFIT_VISUALIZATION_ENABLED=0 у .env. 
    """
    default_auto_field = "django.db.models.BigAutoField"
    name = "outfit_visualization"
    verbose_name = "Візуалізація образів"
