"""NFR-05: відмова поштового сервісу під час відновлення пароля.

Лист надсилається справжнім SMTP-бекендом Django, але smtplib.SMTP підмінено так, що з'єднання завершується
винятком: мережевого звернення немає. Перевіряється, що запит не завершується аварійно (тестовий клієнт повторно
піднімає будь-який виняток представлення), користувач бачить звичайну сторінку «лист надіслано», а пароль і
пов'язані з обліковим записом збережені дані не змінюються.
"""
import smtplib
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.forms.models import model_to_dict
from django.test import override_settings
from django.urls import reverse

from wardrobe.tests import WardrobeTestBase    # базові довідники й допоміжне створення предмета (create_item_for)

User = get_user_model()


def snapshot(user):
    """Збережений стан облікового запису, профілю і гардероба з бази даних."""
    user = User.objects.get(pk=user.pk)
    profile = user.profile
    return {
        "user": model_to_dict(user),
        "profile": model_to_dict(profile),
        "items": sorted(profile.items.values_list("pk", "updated_at")),
    }


@override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
                   EMAIL_HOST="smtp.invalid", EMAIL_PORT=25)
class PasswordResetMailFailureTests(WardrobeTestBase):
    """Недоступний SMTP-сервер під час запиту на відновлення пароля (NFR-05)."""

    def test_smtp_failure_does_not_break_request_or_change_data(self):
        user = User.objects.create_user(email="mailfail@example.com", password="Old-pass-12345")
        self.create_item_for(user)
        before = snapshot(user)
        failure = smtplib.SMTPConnectError(421, "service not available")
        with mock.patch("smtplib.SMTP", side_effect=failure) as smtp, \
                self.assertLogs("django.contrib.auth", level="ERROR") as logs:
            response = self.client.post(reverse("accounts:password_reset"), {"email": "mailfail@example.com"})
        self.assertEqual(smtp.call_count, 1)                          # спроба надсилання була, мережі немає
        self.assertRedirects(response, reverse("accounts:password_reset_done"))   # без 500
        # Django перехоплює помилку надсилання листа й записує її в журнал django.contrib.auth.
        self.assertIn("Failed to send password reset email", logs.output[0])
        self.assertEqual(mail.outbox, [])
        after = snapshot(user)
        self.assertEqual(after, before)                               # пароль, профіль і речі без змін
        user.refresh_from_db()
        self.assertTrue(user.check_password("Old-pass-12345"))
        self.assertTrue(user.is_active)
