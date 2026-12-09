from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"
    verbose_name = "Облікові записи"

    def ready(self):
        # Імпорт реєструє обробник post_save, що створює профіль для ролі «користувач» (accounts/signals.py).
        from . import signals  # noqa: F401
