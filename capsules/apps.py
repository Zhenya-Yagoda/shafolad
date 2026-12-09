from django.apps import AppConfig


class CapsulesConfig(AppConfig):
    """Капсульні набори: алгоритмічне ядро (capsules/engine), сторінка формування, збереження й оцінювання капсул,
    команди експериментів.

    Модуль використовує сервіси підбору (гардероб, правила за умовами використання одягу, генератор, модель C,
    м'які пріоритети ранжування) і не змінює їх.
    """
    default_auto_field = "django.db.models.BigAutoField"
    name = "capsules"
    verbose_name = "Капсульні набори"
