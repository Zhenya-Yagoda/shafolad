"""Спільне для пакетних команд демонстраційного гардероба: явний вибір профілю за e-mail.

Профіль ніколи не вибирається неявно: потрібні наявний обліковий запис із роллю «користувач» і його профіль, інакше
команда завершується CommandError ще до будь-яких змін.
"""
from django.core.management.base import CommandError

from accounts.models import ROLE_USER, Profile, User


def demo_profile(email):
    """Профіль облікового запису з указаною поштою (без урахування регістру)."""
    if not email:
        raise CommandError("Вкажіть профіль явно: --email polyvore@shafolad.local")
    user = User.objects.filter(email__iexact=email.strip()).first()
    if user is None:
        raise CommandError(f"Облікового запису {email} немає.")
    if user.role != ROLE_USER:
        raise CommandError(f"{email} має роль «{user.role}»: гардероб є лише в ролі «користувач».")
    profile = Profile.objects.filter(user=user).first()
    if profile is None:
        raise CommandError(f"{email} не має профілю.")
    return profile
