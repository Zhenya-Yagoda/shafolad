"""Тести модуля accounts: реєстрація, вхід і вихід, ролі та профіль, відновлення пароля, команда create_admin_account.

Відмову поштового сервісу під час відновлення пароля перевіряє окремий файл tests_password_reset_mail.py.
"""
import io
import re
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from .models import ROLE_ADMIN, Profile

User = get_user_model()


class RegistrationLoginTests(TestCase):
    """Реєстрація з автоматичним входом, вхід за електронною адресою, вихід і захист сторінок гардероба."""

    def test_registration_creates_user_and_logs_in(self):
        response = self.client.post(reverse("accounts:register"), {
            "email": "user1@example.com",
            "password1": "S3cure-pass-123",
            "password2": "S3cure-pass-123",
        })
        self.assertRedirects(response, reverse("wardrobe:item_list"))
        user = User.objects.get(email="user1@example.com")
        self.assertTrue(user.check_password("S3cure-pass-123"))
        self.assertNotEqual(user.password, "S3cure-pass-123")  # пароль зберігається як хеш

    def test_duplicate_email_is_rejected(self):
        # Повторна реєстрація тієї самої адреси: форма повертається з помилкою (200), другий запис не створюється.
        User.objects.create_user(email="dup@example.com", password="S3cure-pass-123")
        response = self.client.post(reverse("accounts:register"), {
            "email": "dup@example.com",
            "password1": "Another-pass-456",
            "password2": "Another-pass-456",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.filter(email="dup@example.com").count(), 1)

    def test_login_with_email(self):
        # У стандартній формі входу Django поле називається username, але містить електронну адресу.
        User.objects.create_user(email="login@example.com", password="S3cure-pass-123")
        response = self.client.post(reverse("accounts:login"), {
            "username": "login@example.com",
            "password": "S3cure-pass-123",
        })
        self.assertRedirects(response, reverse("wardrobe:home"), fetch_redirect_response=False)

    def test_wrong_password_does_not_reveal_which_field(self):
        # Невдалий вхід показує загальне повідомлення: окремого тексту про відсутній обліковий запис немає,
        # тож сторінка не розкриває, чи зареєстровано адресу.
        User.objects.create_user(email="wrong@example.com", password="S3cure-pass-123")
        response = self.client.post(reverse("accounts:login"), {
            "username": "wrong@example.com",
            "password": "bad-password",
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Такого облікового запису не існує")

    def test_logout_requires_post(self):
        User.objects.create_user(email="out@example.com", password="S3cure-pass-123")
        self.client.login(email="out@example.com", password="S3cure-pass-123")
        self.assertEqual(self.client.get(reverse("accounts:logout")).status_code, 405)    # GET не дозволено
        self.assertEqual(self.client.post(reverse("accounts:logout")).status_code, 302)

    def test_wardrobe_requires_login(self):
        response = self.client.get(reverse("wardrobe:item_list"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])


class RoleAndProfileTests(TestCase):
    """Ролі системи: профіль має лише роль «користувач», адміністратор не має доступу до гардероба."""

    def test_registration_creates_user_role_and_profile(self):
        self.client.post(reverse("accounts:register"), {
            "email": "p@example.com", "password1": "S3cure-pass-123", "password2": "S3cure-pass-123",
        })
        user = User.objects.get(email="p@example.com")
        self.assertEqual(user.role, "user")
        self.assertTrue(Profile.objects.filter(user=user).exists())

    def test_registration_ignores_role_field(self):
        # Спроба передати роль «адміністратор» у запиті реєстрації: форма не має такого поля й ігнорує його.
        self.client.post(reverse("accounts:register"), {
            "email": "hack@example.com", "password1": "S3cure-pass-123", "password2": "S3cure-pass-123",
            "role": ROLE_ADMIN,
        })
        self.assertEqual(User.objects.get(email="hack@example.com").role, "user")

    def test_admin_role_has_no_profile_and_no_wardrobe_access(self):
        admin = User.objects.create_user(email="admin@example.com", password="S3cure-pass-123", role=ROLE_ADMIN)
        self.assertFalse(Profile.objects.filter(user=admin).exists())
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("wardrobe:item_list")).status_code, 403)
        # головна сторінка веде адміністратора на його панель (administration), а не до гардероба
        self.assertRedirects(self.client.get(reverse("wardrobe:home")), reverse("administration:statistics"))


class PasswordResetTests(TestCase):
    """Відновлення пароля і вхід заблокованого облікового запису.

    Пошта в тестах працює в пам'яті (locmem з config.settings_test): надіслані листи доступні в mail.outbox.
    """

    def setUp(self):
        self.user = User.objects.create_user(email="reset@example.com", password="Old-pass-12345")

    def test_link_lifetime_is_30_minutes(self):
        self.assertEqual(settings.PASSWORD_RESET_TIMEOUT, 1800)

    def test_known_and_unknown_email_get_same_response(self):
        known = self.client.post(reverse("accounts:password_reset"), {"email": "reset@example.com"})
        unknown = self.client.post(reverse("accounts:password_reset"), {"email": "nobody@example.com"})
        self.assertRedirects(known, reverse("accounts:password_reset_done"))
        self.assertRedirects(unknown, reverse("accounts:password_reset_done"))
        # Сторінка однакова для обох адрес, а лист отримує лише наявний обліковий запис.
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["reset@example.com"])

    def test_link_sets_new_password_and_cannot_be_reused(self):
        self.client.post(reverse("accounts:password_reset"), {"email": "reset@example.com"})
        link = re.search(r"https?://[^/]+(/accounts/reset/\S+/)", mail.outbox[0].body).group(1)
        # Django переносить токен із посилання в сесію й переспрямовує на адресу .../set-password/;
        # форму нового пароля надсилаємо на цю останню адресу ланцюжка переспрямувань.
        form_page = self.client.get(link, follow=True)
        set_url = form_page.redirect_chain[-1][0]
        done = self.client.post(set_url, {"new_password1": "New-pass-67890", "new_password2": "New-pass-67890"})
        self.assertRedirects(done, reverse("accounts:password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("New-pass-67890"))
        # Повторне відкриття того самого посилання: після зміни пароля токен недійсний.
        again = self.client.get(link, follow=True)
        self.assertFalse(again.context["validlink"])

    def test_email_subject(self):
        self.client.post(reverse("accounts:password_reset"), {"email": "reset@example.com"})
        self.assertEqual(mail.outbox[0].subject, "Відновлення пароля – ШафоЛад")

    def test_link_expires_after_30_minutes(self):
        """Фактична перевірка строку: годинник генератора токенів зсувається на межу 30 хв і за неї."""
        from django.contrib.auth.tokens import PasswordResetTokenGenerator
        # _now - внутрішній метод генератора токенів Django, що повертає поточний час. Його підміна задає момент
        # видачі токена й момент відкриття посилання без реального очікування.
        issued = PasswordResetTokenGenerator()._now()
        with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=issued):
            self.client.post(reverse("accounts:password_reset"), {"email": "reset@example.com"})
        link = re.search(r"https?://[^/]+(/accounts/reset/\S+/)", mail.outbox[0].body).group(1)
        for elapsed, valid in ((timedelta(minutes=29, seconds=59), True), (timedelta(minutes=30, seconds=1), False)):
            with self.subTest(elapsed=elapsed), \
                    mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=issued + elapsed):
                page = self.client.get(link, follow=True)
                self.assertEqual(page.context["validlink"], valid)
        # Через 31 хв сторінка показує повідомлення про недійсне посилання, а спроба надіслати новий пароль
        # нічого не змінює.
        with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=issued + timedelta(minutes=31)):
            page = self.client.get(link, follow=True)
            self.assertContains(page, "Посилання недійсне")
            set_url = page.redirect_chain[-1][0] if page.redirect_chain else link
            self.client.post(set_url, {"new_password1": "New-pass-67890", "new_password2": "New-pass-67890"})
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Old-pass-12345"))          # пароль не змінено простроченим посиланням

    def test_blocked_account_cannot_log_in(self):
        # is_active=False - стан «заблоковано»: форма входу повертається з помилкою, сесія не створюється.
        self.user.is_active = False
        self.user.save()
        response = self.client.post(reverse("accounts:login"), {
            "username": "reset@example.com", "password": "Old-pass-12345"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.wsgi_request.user.is_authenticated)


class CreateAdminAccountCommandTests(TestCase):
    """Команда create_admin_account. Введення пароля з клавіатури (getpass) підмінено заздалегідь заданими відповідями."""

    def run_command(self, email, *answers):
        with mock.patch("accounts.management.commands.create_admin_account.getpass.getpass", side_effect=answers):
            call_command("create_admin_account", email, stdout=io.StringIO())

    def test_creates_admin_without_profile_and_with_hashed_password(self):
        self.run_command("chief@example.com", "Adm1n-pass-2026", "Adm1n-pass-2026")
        admin = User.objects.get(email="chief@example.com")
        self.assertEqual(admin.role, ROLE_ADMIN)
        self.assertFalse(Profile.objects.filter(user=admin).exists())          # профілю й гардероба немає
        self.assertNotEqual(admin.password, "Adm1n-pass-2026")
        self.assertTrue(admin.check_password("Adm1n-pass-2026"))               # збережено хеш
        self.client.post(reverse("accounts:login"), {"username": "chief@example.com", "password": "Adm1n-pass-2026"})
        self.assertEqual(self.client.get(reverse("administration:statistics")).status_code, 200)

    def test_rejections_create_nothing(self):
        User.objects.create_user(email="taken@example.com", password="S3cure-pass-123")
        before = User.objects.count()
        cases = [("TAKEN@example.com", ()),                                    # адреса вже існує (інший регістр)
                 ("new@example.com", ("Adm1n-pass-2026", "Adm1n-pass-2027")),  # паролі не збігаються
                 ("new@example.com", ("12345678", "12345678"))]                # слабкий пароль (валідатори Django)
        for email, answers in cases:
            with self.subTest(email=email, answers=answers), self.assertRaises(CommandError):
                self.run_command(email, *answers)
        self.assertEqual(User.objects.count(), before)
