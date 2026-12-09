"""Автоматичне створення профілю для нового облікового запису ролі «користувач»."""
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import ROLE_USER, Profile, User


@receiver(post_save, sender=User)
def create_profile_for_user_role(sender, instance, created, raw=False, **kwargs):
    """Створює профіль під час створення облікового запису користувача.

    Для адміністраторів профіль не створюється.
    Під час реєстрації обліковий запис і профіль створюються
    в межах однієї транзакції.
    Повторні збереження та завантаження даних із фікстур пропускаються.
    """
    if raw or not created:
        return
    if instance.role == ROLE_USER:
        Profile.objects.get_or_create(user=instance)
