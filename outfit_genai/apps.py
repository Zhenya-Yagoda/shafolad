from django.apps import AppConfig


class OutfitGenaiConfig(AppConfig):
    """Генеративні функції Gemini : візуалізація образу, ШІ-оцінювання образів
    і капсул, колаж ШІ-зображень капсули.

    За натисканням і після явного підтвердження користувача формує колаж із фото речей образу, структурований
    текстовий запит за ролями й шарами та надсилає їх у Gemini API; зображення образу на манекені зберігається в
    приватному медіасховищі, метадані - у GENERATED_OUTFIT_IMAGE .
    """
    default_auto_field = "django.db.models.BigAutoField"
    name = "outfit_genai"
    verbose_name = "Генеративна візуалізація образу"

    def ready(self):
        from . import models  # noqa: F401  - сигнал видалення файлу
