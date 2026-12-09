"""Історія використання одягу: реєстрація, редагування, видалення й перегляд записів.

Записи створюються лише після явного підтвердження користувачем; генерація, перегляд чи вибір образу записів
не створюють. Кількість використань речей враховує персоналізована стратегія ранжування й аналітика гардероба.
"""
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max, Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.permissions import profile_required
from wardrobe.models import Item

from .models import WearRecord, WearRecordItem


WEAR_PREVIEW = 6          # скільки фото речей видно в згорнутому записі історії


class WearRecordForm(forms.Form):
    """Дата використання (не в майбутньому) і речі профілю, які фактично використано."""
    worn_on = forms.DateField(label="Дата використання", widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}))
    items = forms.ModelMultipleChoiceField(label="Фактично використані речі", queryset=Item.objects.none(),
                                           widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, profile, **kwargs):
        super().__init__(*args, **kwargs)
        # Лише речі цього профілю: чужі речі не можна ні вибрати, ні підставити в запит.
        self.fields["items"].queryset = (Item.objects.filter(profile=profile)
                                         .select_related("subcategory__category", "color")
                                         .order_by("subcategory__category__name", "subcategory__name", "pk"))
        self.fields["worn_on"].initial = timezone.localdate()

    def clean_worn_on(self):
        day = self.cleaned_data["worn_on"]
        if day > timezone.localdate():
            raise ValidationError("Дата використання не може бути в майбутньому.")
        return day


def wear_stats(profile):
    """Кількість використань і дата останнього використання - лише з підтверджених записів."""
    return {row["item_id"]: row for row in WearRecordItem.objects.filter(profile=profile).values("item_id")
            .annotate(count=Count("record"), last=Max("record__worn_on"))}


@transaction.atomic
def _save(profile, record, form):
    """Зберігає запис і повністю замінює його склад однією транзакцією."""
    record.worn_on = form.cleaned_data["worn_on"]
    record.save()
    WearRecordItem.objects.filter(record=record).delete()
    WearRecordItem.objects.bulk_create([WearRecordItem(record=record, item=i, profile=profile)
                                        for i in form.cleaned_data["items"]])


@profile_required
def wear_create(request):
    """Новий запис; речі й дату можна запропонувати параметрами item і day (наприклад, з картки образу)."""
    profile = request.profile
    if request.method == "POST":
        form = WearRecordForm(request.POST, profile=profile)
        if form.is_valid():
            _save(profile, WearRecord(profile=profile), form)
            # Подія журналу wear_recorded: лише створення нового запису (не редагування), після його збереження.
            from administration import journal
            from administration.models import WEAR_RECORDED
            journal.record(request.user, WEAR_RECORDED)
            messages.success(request, "Використання записано.")
            return redirect("outfits:wear_list")
    else:
        # Запропоновані речі відбираються лише серед речей профілю; запис створиться тільки після підтвердження.
        proposed = [int(x) for x in request.GET.getlist("item") if x.isdigit()]
        own = list(Item.objects.filter(profile=profile, pk__in=proposed).values_list("pk", flat=True))
        initial = {"items": own}
        if request.GET.get("day"):
            initial["worn_on"] = request.GET["day"]
        form = WearRecordForm(initial=initial, profile=profile)
        form.proposed = set(own)
    return render(request, "outfits/wear_form.html", {"form": form, "mode": "create",
                                                      "proposed": getattr(form, "proposed", set())})


@profile_required
def wear_edit(request, pk):
    record = get_object_or_404(WearRecord, pk=pk, profile=request.profile)
    if request.method == "POST":
        form = WearRecordForm(request.POST, profile=request.profile)
        if form.is_valid():
            _save(request.profile, record, form)
            messages.success(request, "Запис виправлено.")
            return redirect("outfits:wear_list")
    else:
        form = WearRecordForm(initial={"worn_on": record.worn_on,
                                       "items": list(record.lines.values_list("item_id", flat=True))},
                              profile=request.profile)
    return render(request, "outfits/wear_form.html", {"form": form, "mode": "edit", "record": record,
                                                      "proposed": set(record.lines.values_list("item_id", flat=True))})


@profile_required
@require_POST
def wear_delete(request, pk):
    record = get_object_or_404(WearRecord, pk=pk, profile=request.profile)
    record.delete()
    messages.success(request, "Запис видалено.")
    return redirect("outfits:wear_list")


@profile_required
def wear_list(request):
    """Лише подання: записи за датою (порядок моделі), речі кожного запису - одним запитом, упорядковано за
    категорією й назвою. Підсумки - кількість записів і використань речей (рядків WearRecordItem), як в аналітиці.
    """
    lines = (WearRecordItem.objects.select_related("item__subcategory", "item__color")
             .order_by("item__subcategory__category_id", "item__subcategory__name", "item_id"))
    records = list(WearRecord.objects.filter(profile=request.profile)
                   .prefetch_related(Prefetch("lines", queryset=lines)))
    uses = sum(len(r.lines.all()) for r in records)
    return render(request, "outfits/wear_list.html", {"records": records, "uses": uses, "preview": WEAR_PREVIEW,
                                                       "preview_slice": f":{WEAR_PREVIEW}", "preview_neg": -WEAR_PREVIEW})
