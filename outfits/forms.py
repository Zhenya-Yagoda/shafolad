"""Форма умов підбору образів: подія, дата, температури, формальність і місце.

Варіанти подій і типові значення беруться з каталогу подій (event_options); перевірки форми узгоджені з правилами
каталогу: допустимі рівні формальності події й обов'язкове місце для подій без типового місця.
"""
from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.forms import apply_bootstrap

from .services.recommendation import VENUE_LABELS, event_options

# Код події -> назва іконки (templates/icons/<назва>.svg); для невідомого коду - calendar.
EVENT_ICONS = {"home": "home", "study": "book", "walk": "walk", "work": "briefcase", "meeting": "coffee",
               "dining": "tools-kitchen-2", "party": "confetti", "interview": "id-badge-2", "ceremony": "award",
               "other": "camera"}
FORMALITY_LABELS = {1: "повсякденний", 2: "напівформальний", 3: "формальний"}
KNOWN_VENUES = ("indoor", "indoor_commute", "outdoor")     # місця, з якими правила погоди й місця визначені


class RecommendationForm(forms.Form):
    """Параметри підбору. Обов'язкові лише подія й дата; решта береться з типу події."""

    event = forms.ChoiceField(label="Подія", widget=forms.RadioSelect)
    day = forms.DateField(label="Дата", widget=forms.DateInput(attrs={"type": "date"}))
    t_min = forms.FloatField(label="Мінімальна температура, °C", required=False, min_value=-60, max_value=60)
    t_max = forms.FloatField(label="Максимальна температура, °C", required=False, min_value=-60, max_value=60)
    formality = forms.TypedChoiceField(label="Рівень формальності", required=False, coerce=int, empty_value=None,
                                       choices=[("", "за замовчуванням події")] + list(FORMALITY_LABELS.items()))
    venue = forms.ChoiceField(label="Місце", required=False,
                              choices=[("", "за замовчуванням події")] + list(VENUE_LABELS.items()))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = event_options()
        for ev in self.events:
            ev["icon"] = f"icons/{EVENT_ICONS.get(ev['code'], 'calendar')}.svg"
            ev["formality_label"] = FORMALITY_LABELS[ev["formality"]]
            ev["venue_label"] = VENUE_LABELS[ev["venue"]]
        self.fields["event"].choices = [(ev["code"], ev["label"]) for ev in self.events]
        self.fields["day"].initial = timezone.localdate()
        apply_bootstrap(self)
        for name in ("t_min", "t_max"):
            self.fields[name].widget.attrs.update({"inputmode": "decimal", "step": "0.5"})

    def clean(self):
        cleaned = super().clean()
        t_min, t_max = cleaned.get("t_min"), cleaned.get("t_max")
        if t_min is not None and t_max is not None and t_min > t_max:
            raise ValidationError("Мінімальна температура не може перевищувати максимальну.")
        event = next((ev for ev in self.events if ev["code"] == cleaned.get("event")), None)
        formality = cleaned.get("formality")
        if event is not None and formality is not None and formality not in event["formality_options"]:
            allowed = ", ".join(FORMALITY_LABELS[x] for x in event["formality_options"])
            self.add_error("formality", f"Для події «{event['label']}» допустимо: {allowed}.")
        # Ситуація без типового місця («Зустріч, побачення», «Інша подія»): місце обов'язкове й перевіряється тут,
        # на сервері. Невідоме місце не замінюється жодним типовим (зокрема приміщенням без дороги).
        if event is not None and event["venue"] == "unknown" and cleaned.get("venue") not in KNOWN_VENUES:
            self.add_error("venue", f"Для події «{event['label']}» типового місця немає: оберіть, де вона буде – "
                                    "у приміщенні без дороги, у приміщенні з дорогою надворі або надворі.")
        return cleaned

    def selected_event(self):
        """Вибрана подія з каталогу (після перевірки - з cleaned_data, інакше з даних запиту) або None."""
        code = self.cleaned_data.get("event") if hasattr(self, "cleaned_data") else self.data.get("event")
        return next((ev for ev in self.events if ev["code"] == code), None)
