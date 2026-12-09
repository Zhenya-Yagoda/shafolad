"""Розмежування доступу за ролями системи.

Роль «користувач» має профіль і працює з персональними даними. Роль «адміністратор» профілю не має й отримує
доступ лише до адміністративних сторінок. profile_required застосовують представлення wardrobe, outfits, capsules,
planner і outfit_genai, admin_required - представлення administration.
"""
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied

from .models import ROLE_ADMIN, Profile


def get_profile(user):
    """Повертає профіль користувача або відмовляє в доступі.

    Облікові записи без профілю (роль «адміністратор») не мають доступу до
    персональних даних гардероба.
    """
    try:
        return user.profile
    except Profile.DoesNotExist:
        raise PermissionDenied("Ця функція доступна лише ролі «користувач».") from None


def profile_required(view):
    """Декоратор сторінок з персональними даними: гість переходить на сторінку входу, роль без профілю отримує 403.

    Профіль поточного користувача передається в представлення як request.profile; за ним представлення
    відбирають лише власні записи користувача.
    """

    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        request.profile = get_profile(request.user)
        return view(request, *args, **kwargs)

    return wrapper


def is_system_admin(user):
    """Роль «адміністратор» системи: автентифікований активний обліковий запис з role="admin".

    Ознаки is_staff / is_superuser Django тут не враховуються: доступ визначає лише роль системи.
    Використовують admin_required і головна сторінка (wardrobe/views.home)."""
    return bool(user.is_authenticated and user.is_active and getattr(user, "role", None) == ROLE_ADMIN)


def admin_required(view):
    """Декоратор адміністративних сторінок: гість переходить на сторінку входу, інші ролі отримують 403."""

    @login_required
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_system_admin(request.user):
            raise PermissionDenied("Ця сторінка доступна лише ролі «адміністратор».")
        return view(request, *args, **kwargs)

    return wrapper
