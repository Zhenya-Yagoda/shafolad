"""Форми реєстрації, входу та відновлення пароля на основі стандартних форм Django.

Перевірки паролів (довжина, складність, схожість з атрибутами облікового запису) виконують валідатори
AUTH_PASSWORD_VALIDATORS із config/settings.py. Функцію apply_bootstrap використовують також форми інших модулів.
"""
from django import forms
from django.contrib.auth.forms import AuthenticationForm, PasswordResetForm, SetPasswordForm, UserCreationForm

from .models import User


def apply_bootstrap(form):
    """Додає CSS-класи Bootstrap до віджетів форми.

    Використовують форми модулів accounts, wardrobe, outfits, capsules і planner.
    """
    for field in form.fields.values():
        widget = field.widget
        if isinstance(widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple, forms.RadioSelect)):
            continue
        if isinstance(widget, forms.Select):
            widget.attrs.setdefault("class", "form-select")
        else:
            widget.attrs.setdefault("class", "form-control")
    return form


class RegistrationForm(UserCreationForm):
    """Реєстрація за електронною адресою та паролем (з підтвердженням).

    Форма містить лише поле email і пароль, тому роль задати не можна: обліковий запис отримує роль
    «користувач» за замовчуванням, а профіль створює сигнал post_save (accounts/signals.py).
    """

    class Meta:
        model = User
        fields = ("email",)
        labels = {"email": "Електронна пошта"}
        field_classes = {"email": forms.EmailField}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_bootstrap(self)


class BootstrapAuthenticationForm(AuthenticationForm):
    """Форма входу: поле username містить електронну адресу (User.USERNAME_FIELD = "email").

    Заблоковані облікові записи (is_active=False) стандартна форма Django не пропускає.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_bootstrap(self)


# Локальні демонстраційні облікові записи (наприклад, імітаційний гардероб Polyvore) не є справжніми поштовими адресами:
# листи відновлення пароля для них не формуються. Сторінка показує ту саму відповідь, що й для будь-якої адреси.
LOCAL_DEMO_DOMAIN = "shafolad.local"


class BootstrapPasswordResetForm(PasswordResetForm):
    """Запит на відновлення пароля за електронною адресою."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_bootstrap(self)

    def get_users(self, email):
        """Отримувачі листа: облікові записи, відібрані Django, без демонстраційних адрес домену LOCAL_DEMO_DOMAIN.

        Стандартний відбір Django: активні облікові записи з паролем, адреса порівнюється без урахування регістру.
        """
        return (u for u in super().get_users(email)
                if not u.email.lower().endswith("@" + LOCAL_DEMO_DOMAIN))


class BootstrapSetPasswordForm(SetPasswordForm):
    """Встановлення нового пароля за посиланням із листа відновлення."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_bootstrap(self)
