from .conf import enabled


def genai(request):
    """Кнопка «ШІ-візуалізація» показується, лише коли задано GEMINI_API_KEY."""
    return {"genai_enabled": enabled()}
