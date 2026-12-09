"""Форми цифрового гардероба: перевірка фото, додавання й редагування предмета, фільтр переліку,
персональні параметри та погодні налаштування профілю."""
import io
import uuid

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, F, Q
from PIL import Image, ImageOps, UnidentifiedImageError

from accounts.forms import apply_bootstrap

from .models import (
    COLOR_SOURCE_USER,
    FORMALITY_CHOICES,
    PREF_EXCLUDED,
    PREF_PREFERRED,
    PREF_UNPREFERRED,
    SEASON_FIELDS,
    STATUS_CHOICES,
    WARMTH_CHOICES,
    Category,
    Color,
    Item,
    ProfileColor,
    ProfileSubcategory,
    Subcategory,
)

# HEIC/HEIF (фото iPhone) відкриваються через pillow-heif; на сервері конвертуються в JPEG.
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:  # бібліотеку не встановлено: HEIC просто не приймається
    HEIF_SUPPORTED = False

# Формат визначається за вмістом файлу (Pillow), а не за розширенням чи заявленим типом.
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"} | ({"HEIF"} if HEIF_SUPPORTED else set())
FORMATS_TEXT = "JPEG, PNG, WEBP" + (" або HEIC (iPhone)" if HEIF_SUPPORTED else "")
SEASON_FIELD_NAMES = [f for f, _ in SEASON_FIELDS]
# Відповідність полів сезонів предмета кодам сезонів у довіднику правил формування образів.
SEASON_CODE = {"season_spring": "spring", "season_summer": "summer", "season_autumn": "autumn",
               "season_winter": "winter"}


def sanitize_image(uploaded):
    """Перевіряє завантажене фото й повертає його перезаписану копію без метаданих.

    Кроки: обмеження розміру файлу (10 МБ), перевірка цілісності й формату (JPEG, PNG, WEBP, HEIC за наявності
    pillow-heif), поворот за орієнтацією EXIF, зменшення до WARDROBE_MAX_IMAGE_SIDE (6000 пікселів) за довшою
    стороною, збереження як PNG (якщо є прозорість) або JPEG. Під час перезапису EXIF та інші метадані
    (наприклад, координати зйомки) не переносяться. Ім'я файлу генерується випадково. Використовують форма
    додавання предмета й аналіз фото.
    """
    if uploaded.size > settings.WARDROBE_MAX_UPLOAD_BYTES:
        raise ValidationError("Файл завеликий. Максимальний розмір - 10 МБ.")
    try:
        # verify() перевіряє цілісність файлу, але після нього зображення не можна використовувати,
        # тому файл відкривається повторно. DecompressionBombError - захист Pillow від надто великих зображень.
        probe = Image.open(uploaded)
        probe.verify()
        uploaded.seek(0)
        image = Image.open(uploaded)
        image.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValidationError("Файл пошкоджено або це не зображення.")

    if image.format not in ALLOWED_IMAGE_FORMATS:
        raise ValidationError(f"Підтримувані формати: {FORMATS_TEXT}.")
    # Поворот за EXIF (фото з телефона), до видалення метаданих.
    image = ImageOps.exif_transpose(image)
    # Великі фото (наприклад, 48 Мп з iPhone) зменшуються, а не відхиляються.
    side = settings.WARDROBE_MAX_IMAGE_SIDE
    if max(image.size) > side:
        image.thumbnail((side, side), Image.LANCZOS)

    buffer = io.BytesIO()
    has_alpha = image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)
    if has_alpha:
        out_format, ext = "PNG", "png"
        image = image.convert("RGBA")
    else:
        out_format, ext = "JPEG", "jpg"
        image = image.convert("RGB")
    image.save(buffer, format=out_format, quality=92)          # quality діє лише для JPEG
    return ContentFile(buffer.getvalue(), name=f"{uuid.uuid4().hex}.{ext}")


class ItemBaseForm(forms.ModelForm):
    """Спільна частина форм додавання й редагування: характеристики предмета, які користувач підтверджує збереженням.

    Для предметів користувача обов'язкові колір, щонайменше один сезон і обидві межі формальності (min ≤ max);
    утеплення й вартість необов'язкові. Порожнє утеплення означає «типове для підкатегорії».
    """

    formality_min = forms.TypedChoiceField(label="Мінімальний рівень формальності", choices=FORMALITY_CHOICES, coerce=int)
    formality_max = forms.TypedChoiceField(label="Максимальний рівень формальності", choices=FORMALITY_CHOICES, coerce=int)
    warmth = forms.TypedChoiceField(label="Рівень утеплення (необов'язково)", required=False, coerce=int,
                                    empty_value=None,
                                    choices=[("", "типовий для підкатегорії")] + list(WARMTH_CHOICES))
    cost = forms.DecimalField(label="Вартість, грн (необов'язково)", min_value=0, max_digits=10,
                              decimal_places=2, required=False)

    class Meta:
        model = Item
        fields = ["subcategory", "color", *SEASON_FIELD_NAMES, "formality_min", "formality_max", "warmth", "cost"]
        labels = {"color": "Основний колір"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["subcategory"].queryset = Subcategory.objects.select_related("category")
        self.fields["subcategory"].label_from_instance = lambda s: f"{s.name} ({s.category.name})"
        # Колір обов'язковий для предметів користувача (обмеження item_user_attributes_required);
        # ItemEditForm знімає вимогу для імпортованих предметів після цього рядка.
        self.fields["color"].required = True
        apply_bootstrap(self)
        for name in SEASON_FIELD_NAMES:
            self.fields[name].widget.attrs["class"] = "form-check-input"

    @property
    def season_fields(self):
        """Поля сезонів для показу групою в шаблоні."""
        return [self[name] for name in SEASON_FIELD_NAMES]

    # Для імпортованих предметів (Polyvore) характеристики можна підтверджувати поступово: порожнє = не підтверджено.
    partial_allowed = False

    def clean(self):
        cleaned = super().clean()
        fmin, fmax = cleaned.get("formality_min"), cleaned.get("formality_max")
        if fmin and fmax and fmin > fmax:
            raise ValidationError("Мінімальний рівень формальності не може бути більшим за максимальний.")
        if self.partial_allowed:
            if (fmin is None) != (fmax is None):
                raise ValidationError("Задайте обидві межі формальності або залиште обидві порожніми.")
            return cleaned
        if not any(cleaned.get(name) for name in SEASON_FIELD_NAMES):
            raise ValidationError("Оберіть щонайменше один сезон.")
        return cleaned


class ItemCreateForm(ItemBaseForm):
    """Створення предмета вручну або за результатами автоматичного аналізу фото.

    Якщо передано analysis_token, зображення беруться з тимчасових результатів аналізу цього самого профілю, і
    повторне завантаження файлу не потрібне. use_processed визначає, чи зберегти разом із початковим фото
    зображення без фону.
    """

    original_image = forms.FileField(label="Фотографія предмета", help_text=f"{FORMATS_TEXT}, до 10 МБ",
                                     required=False)
    analysis_token = forms.CharField(required=False, widget=forms.HiddenInput)
    use_processed = forms.BooleanField(label="Використати зображення без фону", required=False)

    class Meta(ItemBaseForm.Meta):
        fields = ["original_image", *ItemBaseForm.Meta.fields]

    def __init__(self, *args, profile=None, **kwargs):
        self.profile = profile
        super().__init__(*args, **kwargs)
        # На телефоні поле пропонує камеру або галерею.
        self.fields["original_image"].widget.attrs.update(
            {"accept": "image/jpeg,image/png,image/webp,image/heic,image/heif,.heic,.heif", "capture": "environment"}
        )
        self.fields["use_processed"].widget.attrs["class"] = "form-check-input"

    def clean_original_image(self):
        """Перевіряє завантажений файл; якщо фото вже проаналізовано (є токен), файл з форми не використовується."""
        uploaded = self.cleaned_data.get("original_image")
        if not uploaded or self.data.get("analysis_token"):
            return None
        return sanitize_image(uploaded)

    def clean_analysis_token(self):
        """Токен приймається, лише якщо файли аналізу ще існують у папці поточного профілю."""
        from .digitization import service
        token = (self.cleaned_data.get("analysis_token") or "").strip()
        if not token:
            return ""
        if self.profile is None or service.find_file(self.profile.pk, token, "original") is None:
            raise ValidationError("Результати аналізу фотографії застаріли. Завантажте фотографію ще раз.")
        return token

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("analysis_token") and not cleaned.get("original_image") \
                and "original_image" not in self.errors and "analysis_token" not in self.errors:
            self.add_error("original_image", "Додайте фотографію предмета.")
        return cleaned

    def save(self, profile, commit=True):
        """Зберігає предмет у профілі; за наявності токена копіює фото з тимчасових результатів аналізу.

        Після збереження тимчасова папка аналізу видаляється. Векторне представлення предмета форма не обчислює:
        це робить представлення після збереження.
        """
        from .digitization import service
        item = super().save(commit=False)
        item.profile = profile
        token = self.cleaned_data.get("analysis_token")
        if token:
            original_path = service.find_file(profile.pk, token, "original")
            item.original_image.save(f"{uuid.uuid4().hex}{original_path.suffix}",
                                     ContentFile(original_path.read_bytes()), save=False)
            processed_path = service.find_file(profile.pk, token, "processed")
            if self.cleaned_data.get("use_processed") and processed_path is not None:
                item.processed_image.save(f"{uuid.uuid4().hex}.png",
                                          ContentFile(processed_path.read_bytes()), save=False)
        if commit:
            item.save()
            if token:
                service.discard(profile.pk, token)
        return item


class ItemEditForm(ItemBaseForm):
    """Редагування характеристик, вартості та статусу предмета; зображення ця форма не змінює.

    Для імпортованих предметів Polyvore характеристики можна підтверджувати поступово: колір і формальність
    можуть лишатися порожніми («не підтверджено»), а для непідтверджених сезонів форма пропонує типові сезони
    підкатегорії. Якщо користувач не змінив ці пропозиції, сезони так і лишаються непідтвердженими.
    """

    class Meta(ItemBaseForm.Meta):
        fields = [*ItemBaseForm.Meta.fields, "status"]
        labels = {"color": "Основний колір", "status": "Статус доступності"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._had_confirmed_seasons = any(getattr(self.instance, f) for f in SEASON_FIELD_NAMES)
        self._initial_subcategory = self.instance.subcategory_id
        self.typical_codes = frozenset()
        if self.instance.pk and self.instance.is_imported:
            # Імпортований предмет: незаповнене поле означає «не підтверджено» (діє типове значення підкатегорії).
            self.partial_allowed = True
            empty = [("", "не підтверджено")]
            self.fields["color"].required = False
            self.fields["color"].empty_label = "не підтверджено"
            for name, choices in (("formality_min", FORMALITY_CHOICES), ("formality_max", FORMALITY_CHOICES)):
                field = self.fields[name]
                field.required = False
                field.empty_value = None
                field.choices = empty + list(choices)
            # Непідтверджені сезони: форма показує типові сезони підкатегорії як початкову пропозицію.
            self.typical_codes = self._typical_codes()
            if not any(getattr(self.instance, f) for f in SEASON_FIELD_NAMES) and not self.is_bound:
                for field_name, code in SEASON_CODE.items():
                    self.initial[field_name] = code in self.typical_codes

    def _typical_codes(self):
        """Типові сезони підкатегорії з довідника правил формування образів; за помилки - порожня множина."""
        try:
            from outfits.services.items import typical_seasons
            return typical_seasons(self.instance.subcategory)
        except Exception:  # noqa: BLE001
            return frozenset()

    def save(self, commit=True):
        """Зберігає зміни; змінений вручну колір позначається як підтверджений користувачем."""
        item = super().save(commit=False)
        if "color" in self.changed_data:
            item.color_source = COLOR_SOURCE_USER
        if self.partial_allowed and not self._had_confirmed_seasons:
            chosen = {code for field_name, code in SEASON_CODE.items() if getattr(item, field_name)}
            if item.subcategory_id == self._initial_subcategory and chosen == set(self.typical_codes):
                # Користувач не змінив запропоновані типові сезони: вони лишаються непідтвердженими.
                for field_name in SEASON_CODE:
                    setattr(item, field_name, False)
        if commit:
            item.save()
        return item


class ItemStatusForm(forms.Form):
    """Швидка зміна статусу доступності на сторінці предмета."""

    status = forms.ChoiceField(label="Статус доступності", choices=STATUS_CHOICES)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_bootstrap(self)


class ItemFilterForm(forms.Form):
    """Фільтр і сортування переліку предметів; категорія, підкатегорія, колір і сезон - кілька значень одразу.

    Усі поля необов'язкові. Значення одного поля поєднуються через «або», різні поля - через «і».
    """

    category = forms.ModelMultipleChoiceField(label="Категорія", queryset=Category.objects.all(), required=False,
                                              widget=forms.CheckboxSelectMultiple)
    subcategory = forms.ModelMultipleChoiceField(label="Підкатегорія", required=False, widget=forms.CheckboxSelectMultiple,
                                                 queryset=Subcategory.objects.select_related("category")
                                                 .order_by("category__name", "name"))
    color = forms.ModelMultipleChoiceField(label="Колір", queryset=Color.objects.all(), required=False,
                                           widget=forms.CheckboxSelectMultiple)
    season = forms.MultipleChoiceField(label="Сезон", choices=SEASON_FIELDS, required=False,
                                       widget=forms.CheckboxSelectMultiple)
    formality = forms.TypedChoiceField(label="Формальність", choices=[("", "усі"), *FORMALITY_CHOICES],
                                       coerce=int, empty_value=None, required=False)
    warmth = forms.TypedChoiceField(label="Утеплення", choices=[("", "усі"), *WARMTH_CHOICES],
                                    coerce=int, empty_value=None, required=False)
    status = forms.ChoiceField(label="Статус", choices=[("", "усі"), *STATUS_CHOICES], required=False)
    sort = forms.ChoiceField(label="Сортування", required=False, choices=[
        ("", "спочатку нові"), ("oldest", "спочатку старі"),
        ("cost_asc", "вартість: за зростанням"), ("cost_desc", "вартість: за спаданням"),
        ("wear_desc", "найчастіше використовувані"), ("wear_asc", "найрідше використовувані")])

    MULTI = ("category", "subcategory", "color", "season")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name not in self.MULTI:
                field.widget.attrs["class"] = "form-select form-select-sm"
            else:
                field.widget.attrs["class"] = ""

    @property
    def multi_fields(self):
        """Поля з кількома значеннями (показуються як списки позначок)."""
        return [self[name] for name in self.MULTI]

    @property
    def single_fields(self):
        """Поля з одним значенням (показуються як випадні списки)."""
        return [self[name] for name in ("formality", "warmth", "status")]

    def apply(self, queryset):
        """Застосовує вибрані умови й сортування до переліку предметів; некоректний запит лишає перелік без змін."""
        if not self.is_valid():
            return queryset
        data = self.cleaned_data
        if data.get("category"):
            queryset = queryset.filter(subcategory__category__in=data["category"])
        if data.get("subcategory"):
            queryset = queryset.filter(subcategory__in=data["subcategory"])
        if data.get("color"):
            queryset = queryset.filter(color__in=data["color"])
        if data.get("season"):
            # Ефективні сезони: підтверджені значення предмета, а якщо їх немає - типові сезони підкатегорії.
            no_confirmed = Q(season_spring=False, season_summer=False, season_autumn=False, season_winter=False)
            cond = Q()
            for field in data["season"]:
                try:
                    from outfits.services.items import subcategory_ids_with_typical_season
                    typical_ids = subcategory_ids_with_typical_season(SEASON_CODE[field])
                except Exception:  # noqa: BLE001
                    typical_ids = []
                cond |= Q(**{field: True}) | (no_confirmed & Q(subcategory_id__in=typical_ids))
            queryset = queryset.filter(cond)
        if data.get("formality"):
            # Рівень f входить до діапазону [f_min, f_max] предмета.
            queryset = queryset.filter(formality_min__lte=data["formality"], formality_max__gte=data["formality"])
        if data.get("warmth"):
            queryset = queryset.filter(warmth=data["warmth"])
        if data.get("status"):
            queryset = queryset.filter(status=data["status"])
        order = {
            "oldest": [F("added_at").asc(), F("id").asc()],
            "cost_asc": [F("cost").asc(nulls_last=True), F("id").desc()],
            "cost_desc": [F("cost").desc(nulls_last=True), F("id").desc()],
        }.get(data.get("sort"))
        if data.get("sort") in ("wear_desc", "wear_asc"):
            # Кількість використань рахується з підтверджених записів історії використання, без окремого лічильника.
            queryset = queryset.annotate(wear_n=Count("wear_lines__record"))
            order = [F("wear_n").desc(), F("id").desc()] if data["sort"] == "wear_desc" else [F("wear_n").asc(), F("id").desc()]
        if order:
            queryset = queryset.order_by(*order)
        return queryset

    @property
    def is_active(self):
        """Чи задано хоча б одну умову відбору (сортування не враховується)."""
        return self.is_bound and self.is_valid() and any(v for k, v in self.cleaned_data.items() if k != "sort")

    def selected_count(self, name):
        """Кількість вибраних значень поля з кількома значеннями."""
        return len(self.cleaned_data.get(name) or []) if self.is_bound and self.is_valid() else 0


class ProfileParametersForm(forms.Form):
    """Персональні параметри профілю: базове місто й уподобання щодо кольорів і підкатегорій.

    Уподобання: бажані (C⁺) і небажані (C⁻) кольори, бажані (S⁺) і виключені (S⁻) підкатегорії. Погодні
    параметри редагує окрема форма WeatherSettingsForm на тій самій сторінці.
    """

    base_location_name = forms.CharField(label="Базова локація", max_length=150, required=False,
                                         help_text="Назва населеного пункту.")
    # Вибране користувачем місто з геокодування (заповнює сторінка). Координати зберігаються лише тоді, коли назва
    # в полі збігається з вибраним містом; інакше при зміні назви координати попереднього міста очищаються.
    geo_label = forms.CharField(required=False, widget=forms.HiddenInput)
    geo_lat = forms.FloatField(required=False, min_value=-90, max_value=90, widget=forms.HiddenInput)
    geo_lon = forms.FloatField(required=False, min_value=-180, max_value=180, widget=forms.HiddenInput)
    preferred_colors = forms.ModelMultipleChoiceField(label="Бажані кольори", queryset=Color.objects.all(),
                                                      required=False, widget=forms.CheckboxSelectMultiple)
    unpreferred_colors = forms.ModelMultipleChoiceField(label="Небажані кольори", queryset=Color.objects.all(),
                                                        required=False, widget=forms.CheckboxSelectMultiple)
    preferred_subcategories = forms.ModelMultipleChoiceField(label="Бажані підкатегорії",
                                                             queryset=Subcategory.objects.all(), required=False,
                                                             widget=forms.CheckboxSelectMultiple)
    excluded_subcategories = forms.ModelMultipleChoiceField(label="Виключені підкатегорії",
                                                            queryset=Subcategory.objects.all(), required=False,
                                                            widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, profile, **kwargs):
        self.profile = profile
        if "data" not in kwargs and not args:
            colors = ProfileColor.objects.filter(profile=profile)
            subcats = ProfileSubcategory.objects.filter(profile=profile)
            kwargs["initial"] = {
                "base_location_name": profile.base_location_name,
                "has_coords": profile.base_lat is not None and profile.base_lon is not None,
                "preferred_colors": [p.color_id for p in colors if p.preference == PREF_PREFERRED],
                "unpreferred_colors": [p.color_id for p in colors if p.preference == PREF_UNPREFERRED],
                "preferred_subcategories": [p.subcategory_id for p in subcats if p.preference == PREF_PREFERRED],
                "excluded_subcategories": [p.subcategory_id for p in subcats if p.preference == PREF_EXCLUDED],
            }
        super().__init__(*args, **kwargs)
        self.fields["base_location_name"].widget.attrs["class"] = "form-control"
        for name in ("preferred_subcategories", "excluded_subcategories"):
            self.fields[name].queryset = Subcategory.objects.select_related("category").order_by("category__name", "name")

    def clean(self):
        """Не допускає одночасно бажаного й небажаного кольору або бажаної й виключеної підкатегорії."""
        cleaned = super().clean()
        both_colors = set(cleaned.get("preferred_colors") or []) & set(cleaned.get("unpreferred_colors") or [])
        if both_colors:
            names = ", ".join(sorted(c.name for c in both_colors))
            raise ValidationError(f"Колір не може бути одночасно бажаним і небажаним: {names}.")
        both_subcats = set(cleaned.get("preferred_subcategories") or []) & set(cleaned.get("excluded_subcategories") or [])
        if both_subcats:
            names = ", ".join(sorted(s.name for s in both_subcats))
            raise ValidationError(f"Підкатегорія не може бути одночасно бажаною і виключеною: {names}.")
        return cleaned

    @transaction.atomic
    def save(self):
        """Зберігає місто й повністю замінює уподобання профілю вибраними значеннями (в одній транзакції)."""
        data = self.cleaned_data
        profile = self.profile
        name = data["base_location_name"].strip()
        label = (data.get("geo_label") or "").strip()
        if label and label == name and data.get("geo_lat") is not None and data.get("geo_lon") is not None:
            profile.base_lat, profile.base_lon = round(data["geo_lat"], 5), round(data["geo_lon"], 5)
        elif name != (profile.base_location_name or "").strip():
            profile.base_lat = profile.base_lon = None        # не залишаємо координати попереднього міста
        profile.base_location_name = name
        profile.save(update_fields=["base_location_name", "base_lat", "base_lon"])

        ProfileColor.objects.filter(profile=profile).delete()
        ProfileColor.objects.bulk_create(
            [ProfileColor(profile=profile, color=c, preference=PREF_PREFERRED) for c in data["preferred_colors"]]
            + [ProfileColor(profile=profile, color=c, preference=PREF_UNPREFERRED) for c in data["unpreferred_colors"]]
        )
        ProfileSubcategory.objects.filter(profile=profile).delete()
        ProfileSubcategory.objects.bulk_create(
            [ProfileSubcategory(profile=profile, subcategory=s, preference=PREF_PREFERRED)
             for s in data["preferred_subcategories"]]
            + [ProfileSubcategory(profile=profile, subcategory=s, preference=PREF_EXCLUDED)
               for s in data["excluded_subcategories"]]
        )
        return profile


# id окремої HTML-форми погодних налаштувань: її поля пов'язуються з нею атрибутом form.
WEATHER_FORM_ID = "sl-weather-form"


def _plural(n, one, few, many):
    """Українська форма слова для числа n: «1 параметр», «2 параметри», «5 параметрів»."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


class WeatherSettingsForm(forms.Form):
    """Погодні налаштування профілю: одне поле на кожен параметр, заповнене значенням, що діє зараз.

    Під час збереження в БД потрапляють лише відмінності від запропонованих системою значень; порожнє поле
    означає запропоноване значення. Перемикача режимів немає: режим (власні чи запропоновані значення)
    визначається за наявністю відмінностей. Перевірку й збереження виконує сервіс погодних налаштувань модуля
    outfits. Поля належать окремій HTML-формі (атрибут form), тому блок можна розмістити серед секцій основної
    форми параметрів.
    """

    def __init__(self, *args, profile=None, **kwargs):
        from outfits.services import weather_settings as ws
        self.ws, self.profile = ws, profile
        self.suggested = ws.system_values()
        effective = ws.effective_values(profile)          # лише перевірені значення (некоректні JSON не показуються)
        self.effective = effective
        self.changed_count = len(ws.differences(effective, self.suggested))
        self.inactive = ws.inactive_count(profile) if profile is not None else 0
        initial = kwargs.setdefault("initial", {})
        for p in ws.PARAMS:
            initial.setdefault(self.field_name(p.key), ws.format_value(effective[p.key]))
        super().__init__(*args, **kwargs)
        for p in ws.PARAMS:
            self.fields[self.field_name(p.key)] = forms.CharField(
                label=p.title, required=False, max_length=12,
                widget=forms.TextInput(attrs={
                    "form": WEATHER_FORM_ID, "inputmode": "decimal", "autocomplete": "off",
                    "class": "form-control form-control-sm sl-weather-input",
                    "aria-label": f"{p.title}, {p.unit}",
                    "data-suggested": ws.format_value(self.suggested[p.key])}))

    @staticmethod
    def field_name(key):
        """Ім'я поля форми для ключа параметра."""
        return f"w_{key}"

    def clean(self):
        """Перевіряє кожне поле окремо (число, діапазон, точність), а потім узгодженість значень між собою."""
        data = super().clean()
        values = {}
        for p in self.ws.PARAMS:
            name = self.field_name(p.key)
            try:
                value = self.ws.parse_input(data.get(name))
            except ValueError as exc:
                self.add_error(name, str(exc))
                continue
            if value is None:                                  # порожнє поле - запропоноване значення
                continue
            problem = self.ws.check_value(p.key, value)        # діапазон і точність - для кожного поля одразу
            if problem:
                self.add_error(name, problem)
            else:
                values[p.key] = value
        if self.errors:
            return data
        try:
            self.cleaned_values = self.ws.validate_values(values)
        except self.ws.WeatherSettingsError as exc:
            for key, text in exc.errors.items():
                self.add_error(self.field_name(key) if key in self.ws.BY_KEY else None, text)
        return data

    def save(self):
        """Зберігає перевірені значення в профілі."""
        return self.ws.save_settings(self.profile, self.cleaned_values)

    def _changed(self, p, field):
        """Чи відрізняється значення поля (введене або чинне) від запропонованого."""
        try:
            value = self.ws.parse_input(field.value())
        except ValueError:
            return True
        return value is not None and abs(value - self.suggested[p.key]) > 1e-9

    def groups(self):
        """Структура блоку для шаблону: групи параметрів із підгрупами й полями.

        Повертає [(група, підказка, [(підзаголовок, [(параметр, поле, змінено, запропоновано, пояснення)])],
        є помилки, фактичні межі взуття або None)]. Пояснення й межі - для чинних (збережених) значень.
        """
        out = []
        for group in self.ws.GROUPS:
            subgroups, errors = [], False
            for p in (q for q in self.ws.PARAMS if q.group == group):
                field = self[self.field_name(p.key)]
                errors = errors or bool(field.errors)
                if not subgroups or subgroups[-1][0] != p.subgroup:
                    subgroups.append((p.subgroup, []))
                subgroups[-1][1].append((p, field, self._changed(p, field),
                                         f"{self.ws.format_value(self.suggested[p.key])} {p.unit}",
                                         self.ws.param_note(p.key, self.effective)))
            limits = self.shoe_limits() if group == self.ws.GROUP_CLOTHING else None
            out.append((group, self.ws.GROUP_HINTS.get(group, ""), subgroups, errors, limits))
        return out

    @property
    def effective_text(self):
        """Чинні значення у форматі інтерфейсу (для пояснень під таблицею меж)."""
        return {k: self.ws.format_value(v) for k, v in self.effective.items()}

    def shoe_limits(self):
        """Таблиця фактичних температурних меж взуття за утепленням - лише для показу.

        Межі рахуються для збережених ефективних значень профілю, а не для введених у формі:
        [(назва, [рядки клітинки для кожного рівня утеплення])].
        """
        from outfits.services import weather_limits as wl
        rules = self.ws.rules_for(self.profile)
        def marked(lines):            # короткі рядки меж не переносяться всередині, пояснення - переносяться
            return [(line, line.startswith(("мін.", "макс."))) for line in lines]
        return [(name, [marked(wl.cell_lines(c)) for c in cells])
                for _, name, cells in wl.shoe_table(rules, self.effective)]

    @property
    def status(self):
        """Короткий підпис стану налаштувань для заголовка блоку."""
        n = self.changed_count
        if not n:
            return "використовуються запропоновані значення"
        return f"змінено {n} {_plural(n, 'параметр', 'параметри', 'параметрів')}"
