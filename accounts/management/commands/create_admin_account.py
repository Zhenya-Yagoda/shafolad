"""Службова команда створення облікового запису з роллю «адміністратор».

Через реєстрацію такі записи не створюються. Пароль вводиться двічі без відображення на екрані (getpass)
і перевіряється валідаторами Django; адреса перевіряється на унікальність без урахування регістру.
Профілю й гардероба адміністратор не має.

    python manage.py create_admin_account admin@example.com
"""
import getpass

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from accounts.models import ROLE_ADMIN, User


class Command(BaseCommand):
    help = "Створює обліковий запис з роллю «адміністратор»."

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, *args, email, **options):
        if User.objects.filter(email__iexact=email).exists():
            raise CommandError("Обліковий запис з такою адресою вже існує.")
        password = getpass.getpass("Пароль: ")
        if password != getpass.getpass("Пароль ще раз: "):
            raise CommandError("Паролі не збігаються.")
        try:
            validate_password(password)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages))
        User.objects.create_user(email=email, password=password, role=ROLE_ADMIN)
        self.stdout.write(self.style.SUCCESS(f"Створено адміністратора {email}."))
