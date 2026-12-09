"""Форми календаря: подія, внесена вручну, і період перегляду."""
from datetime import date, timedelta
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.forms import apply_bootstrap
from outfits.forms import FORMALITY_LABELS
from outfits.services.recommendation import event_options

from .models import VENUES, PlannerEvent

MAX_EVENTS_PER_DAY = 10
PERIOD_MAX_DAYS = 14


class PlannerEventForm(forms.ModelForm):
    """Подія вручну. Тип - з каталогу; формальність - з рівнів, допустимих для типу; місце обов'язкове, якщо типового
    немає; час - обидва поля або жодного (завершення пізніше за початок); температури - обидві або жодної;
    на день - не більше MAX_EVENTS_PER_DAY подій.

    Координати міста заповнює скрипт сторінки з підказок геокодування (зміна назви їх скидає). Сервер не перевіряє
    їх походження: за непорожньої назви вимагає обидві координати в допустимих межах, без назви їх не зберігає.
    Координати впливають лише на запит прогнозу для події.
    """

    all_day = forms.BooleanField(label="На весь день", required=False)
    formality = forms.TypedChoiceField(label="Формальність", required=False, coerce=int, empty_value=None,
                                       choices=[("", "типова для ситуації")] +
                                       [(k, v.capitalize()) for k, v in FORMALITY_LABELS.items()])
    venue = forms.ChoiceField(label="Місце", required=False,
                              choices=[("", "типове для ситуації")] + [(k, v.capitalize()) for k, v in VENUES])
    place_lat = forms.FloatField(required=False, widget=forms.HiddenInput, min_value=-90, max_value=90)
    place_lon = forms.FloatField(required=False, widget=forms.HiddenInput, min_value=-180, max_value=180)
    t_min = forms.FloatField(label="Мінімальна температура, °C", required=False, min_value=-60, max_value=60)
    t_max = forms.FloatField(label="Максимальна температура, °C", required=False, min_value=-60, max_value=60)

    class Meta:
        model = PlannerEvent
        fields = ["title", "day", "start_time", "end_time", "event_type", "formality", "venue", "place_name",
                  "place_lat", "place_lon", "t_min", "t_max", "included", "separate_outfit"]
        widgets = {"day": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "start_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
                   "end_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
                   "place_name": forms.TextInput(attrs={"autocomplete": "off"})}
        labels = {"place_name": "Місто"}
        help_texts = {"place_name": "Почніть вводити й виберіть місто зі списку. Порожньо - місто з параметрів профілю."}

    def __init__(self, *args, profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.profile = profile
        self.events = event_options()
        self.fields["event_type"] = forms.ChoiceField(label="Тип ситуації",
                                                      choices=[(e["code"], e["label"]) for e in self.events])
        self.fields["all_day"].initial = self.instance.pk is None or self.instance.start_time is None
        if self.instance.pk is None and not self.is_bound:
            self.fields["day"].initial = timezone.localdate()
        apply_bootstrap(self)
        for name in ("t_min", "t_max"):
            self.fields[name].widget.attrs.update({"inputmode": "decimal", "step": "0.5"})

    def clean(self):
        data = super().clean()
        event = next((e for e in self.events if e["code"] == data.get("event_type")), None)
        if event is not None and event["venue"] == "unknown" and not data.get("venue"):
            self.add_error("venue", f"Для ситуації «{event['label']}» типового місця немає: оберіть місце події.")
        formality = data.get("formality")
        if event is not None and formality is not None and formality not in event["formality_options"]:
            allowed = ", ".join(FORMALITY_LABELS[x] for x in event["formality_options"])
            self.add_error("formality", f"Для ситуації «{event['label']}» допустимо: {allowed}.")
        if data.get("all_day"):
            data["start_time"] = data["end_time"] = None
        else:
            start, end = data.get("start_time"), data.get("end_time")
            if start is None or end is None:
                self.add_error("end_time", "Вкажіть час початку й завершення або позначте «На весь день».")
            elif end <= start:
                self.add_error("end_time", "Завершення має бути пізніше за початок того самого дня. Події через "
                                           "північ поки не підтримуються: розділіть подію на два дні.")
        t_min, t_max = data.get("t_min"), data.get("t_max")
        if (t_min is None) != (t_max is None):
            self.add_error("t_max", "Вкажіть обидві температури або залиште обидва поля порожніми.")
        elif t_min is not None and t_min > t_max:
            self.add_error("t_max", "Мінімальна температура не може перевищувати максимальну.")
        name, lat, lon = (data.get("place_name") or "").strip(), data.get("place_lat"), data.get("place_lon")
        if not name:
            data["place_lat"] = data["place_lon"] = None
            data["place_name"] = ""
        elif lat is None or lon is None:
            self.add_error("place_name", "Виберіть місто зі списку підказок або залиште поле порожнім.")
        else:
            data["place_lat"], data["place_lon"] = Decimal(f"{lat:.5f}"), Decimal(f"{lon:.5f}")
        for name in ("t_min", "t_max"):
            if data.get(name) is not None:
                data[name] = Decimal(f"{data[name]:.1f}")
        day = data.get("day")
        if day is not None and self.profile is not None:
            others = PlannerEvent.objects.filter(profile=self.profile, day=day)
            if self.instance.pk:
                others = others.exclude(pk=self.instance.pk)
            if others.count() >= MAX_EVENTS_PER_DAY:
                self.add_error("day", f"На один день можна додати до {MAX_EVENTS_PER_DAY} подій.")
        return data


class PeriodForm(forms.Form):
    """Початок і тривалість перегляду; за некоректних даних - сьогодні й 7 днів, не більше PERIOD_MAX_DAYS."""
    start = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    days = forms.TypedChoiceField(required=False, coerce=int, choices=[(7, "7 днів"), (14, "14 днів")], empty_value=7)

    def period(self) -> tuple[date, int]:
        start, days = timezone.localdate(), 7
        if self.is_valid():
            start = self.cleaned_data.get("start") or start
            days = self.cleaned_data.get("days") or days
        return start, min(max(days, 1), PERIOD_MAX_DAYS)


def period_dates(start: date, days: int) -> list[date]:
    return [start + timedelta(days=k) for k in range(days)]
