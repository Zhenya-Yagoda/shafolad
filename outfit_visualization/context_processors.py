from .conf import enabled


def visualization(request):
    """Картка образу показує кнопку «Візуалізувати образ», лише коли модуль увімкнено."""
    return {"visualization_enabled": enabled()}
