"""Реєстрація, вхід, вихід і відновлення пароля.

Вхід, вихід і відновлення доступу - стандартні представлення Django з власними шаблонами й формами Bootstrap.
"""
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth import views as auth_views
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.decorators.http import require_http_methods

from .forms import (
    BootstrapAuthenticationForm,
    BootstrapPasswordResetForm,
    BootstrapSetPasswordForm,
    RegistrationForm,
)


@require_http_methods(["GET", "POST"])
def register(request):
    """Реєструє обліковий запис ролі «користувач» і одразу виконує вхід.

    Обліковий запис і профіль створюються в одній транзакції (профіль - обробником post_save з accounts/signals.py).
    Автентифікованого користувача сторінка реєстрації переспрямовує на головну.
    """
    if request.user.is_authenticated:
        return redirect("wardrobe:home")
    if request.method == "POST":
        form = RegistrationForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                user = form.save()  # профіль створює сигнал post_save
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            messages.success(request, "Обліковий запис створено. Ласкаво просимо!")
            return redirect("wardrobe:item_list")
    else:
        form = RegistrationForm()
    return render(request, "accounts/register.html", {"form": form})


class AccountLoginView(auth_views.LoginView):
    """Вхід за електронною адресою; після входу - сторінка з параметра next або головна (LOGIN_REDIRECT_URL)."""

    template_name = "accounts/login.html"
    authentication_form = BootstrapAuthenticationForm
    redirect_authenticated_user = True


class AccountLogoutView(auth_views.LogoutView):
    # Вихід лише методом POST: перехід за посиланням (GET) не завершує сесію.
    http_method_names = ["post", "options"]


class AccountPasswordResetView(auth_views.PasswordResetView):
    """Запит на відновлення пароля: стандартний механізм Django з одноразовим токеном у посиланні.

    Токен не зберігається в БД; він стає недійсним після зміни пароля або через PASSWORD_RESET_TIMEOUT (30 хв).
    Відповідь однакова для наявних і відсутніх адрес, тому не розкриває наявності облікового запису.
    """

    template_name = "accounts/password_reset_form.html"
    email_template_name = "accounts/password_reset_email.txt"
    subject_template_name = "accounts/password_reset_subject.txt"
    form_class = BootstrapPasswordResetForm
    success_url = reverse_lazy("accounts:password_reset_done")


class AccountPasswordResetDoneView(auth_views.PasswordResetDoneView):
    template_name = "accounts/password_reset_done.html"


class AccountPasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    template_name = "accounts/password_reset_confirm.html"
    form_class = BootstrapSetPasswordForm
    success_url = reverse_lazy("accounts:password_reset_complete")


class AccountPasswordResetCompleteView(auth_views.PasswordResetCompleteView):
    template_name = "accounts/password_reset_complete.html"
