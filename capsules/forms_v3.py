"""Форма капсули: два види капсул і одна постановка «N різних основних образів».

Подорож (місто, ділова поїздка) і сезонна капсула (повсякденна, робота / навчання) відрізняються лише ситуаціями
й видимими початковими значеннями. Погода, кількість образів і особливі події задає користувач; варіант не додає
прихованих потреб і не підставляє погоду. Сервер перевіряє всі значення; приховані поля не вважаються довіреними.

Варіанти «море / відпочинок» (sea) і «змішана» (mixed) не показуються у формі (HIDDEN_VARIANTS), але
перевірка форми їх приймає: ними користуються сценарії експериментів (S2, S4, S4L), а збережені
капсули цих видів зберігають свої параметри.
"""
import json
import math
from datetime import timedelta

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.forms import apply_bootstrap
from outfits.services.recommendation import event_options

from .engine.requirements import SEASON_LABELS
from .engine.universal import MAX_OUTFITS

# Групи аксесуарів, які можна зробити обов'язковими.
ACCESSORY_LABELS = {"bag": "Сумка", "headwear": "Головний убір", "scarf": "Шарф", "gloves": "Рукавички",
                    "eyewear": "Окуляри", "belt": "Ремінь", "earrings": "Сережки", "necklace": "Намисто",
                    "bracelet": "Браслет", "ring": "Каблучка", "watch": "Годинник"}

KINDS = (("travel", "Подорож"), ("seasonal", "Сезонна капсула"))
KIND_LABELS = dict(KINDS)
TRAVEL_VARIANTS = (("city", "Місто"), ("sea", "Море / відпочинок"), ("business", "Ділова поїздка"))
CHARACTERS = (("casual", "Повсякденна"), ("work", "Робота / навчання"), ("mixed", "Змішана"))
VARIANT_LABELS = dict(TRAVEL_VARIANTS + CHARACTERS)          # короткі назви - для назв капсул
# Підписи перемикача у формі (для змішаної капсули - зі складом ситуацій).
CHARACTER_CHOICES = (("casual", "Повсякденна"), ("work", "Робота / навчання"),
                     ("mixed", "Змішана (прогулянки + робота/навчання)"))
# Варіанти, яких немає у видимому виборі форми (перевірка їх приймає - див. опис модуля).
HIDDEN_VARIANTS = ("sea", "mixed")
# Особливі події, яких немає у видимому виборі. Перевірка їх приймає (раніше збережені капсули), а якщо таку подію
# вже вибрано у збережених параметрах, вона показується у списку, щоб повторне формування не змінило її непомітно.
HIDDEN_DRESSY_EVENTS = ("ceremony",)
UNSUPPORTED_VARIANT_NOTE = ("Цей варіант капсули більше не доступний для створення. Ви можете вибрати інший варіант "
                            "і сформувати нову капсулу.")
SEASONAL_FORECAST_NOTE = ("Прогноз для сезонних капсул більше недоступний, тому вибрано режим «За сезоном "
                          "(без прогнозу)». Збережену капсулу це не змінює.")
# Назви рівнів формальності - лише підписи до значень 1, 2, 3; самі значення не змінюються.
FORMALITY_LABELS = {1: "Повсякденний", 2: "Напівформальний", 3: "Формальний"}
# Підписи рівнів у списку дрескоду форми капсул: з поясненням, щоб «Формальний» не здавався кращим за замовчуванням.
DRESSCODE_CHOICE_LABELS = {1: "Повсякденний (casual)", 2: "Напівформальний (smart casual)",
                           3: "Формальний (діловий стиль)"}
# Ділова поїздка - лише робочі образи у вибраному дрескоді: без обов'язкової прогулянки й без особливих подій.
BUSINESS_SCOPE = "work"
BUSINESS_REFORM_NOTE = ("Ділова поїздка тепер формує лише робочі образи у вибраному дрескоді: прогулянки й особливі "
                        "події до неї не додаються. Збережену капсулу це не змінює.")
WORK_EVENTS = (("work", "Робота, офіс"), ("study", "Навчання"))
DRESSY_EVENTS = (("dining", "Ресторан, театр"), ("party", "Вечірка, святкування"), ("ceremony", "Урочиста подія"))
WEATHER_MODES = (
    ("season", "За сезоном (без прогнозу)"),
    ("manual", "Температура вручну"),
    ("forecast", "Прогноз для міста й дат"),
)
SEASONS = [(k, v.capitalize()) for k, v in SEASON_LABELS.items()]
MAX_MANUAL_CONDITIONS = 6

# Видимі початкові значення для кожного варіанта. Їх показує форма, і користувач може змінити будь-яке.
# Місто й море використовують однакові умови події «прогулянка»: різняться лише цими пропозиціями.
VARIANT_DEFAULTS = {
    "city": {"outfits": 5, "dressy": False, "dressy_event": "dining", "dressy_outfits": 1},
    "sea": {"outfits": 5, "dressy": False, "dressy_event": "dining", "dressy_outfits": 1},
    "business": {"outfits": 5, "dressy": False, "dressy_event": "dining", "dressy_outfits": 1},
    "casual": {"outfits": 6, "dressy": False, "dressy_event": "party", "dressy_outfits": 1},
    "work": {"outfits": 6, "dressy": False, "dressy_event": "party", "dressy_outfits": 1},
    "mixed": {"outfits": 6, "dressy": False, "dressy_event": "party", "dressy_outfits": 1},
}


def encode_json(value):
    """Компактний JSON для прихованих полів форми."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def season_of(day):
    """Сезон за місяцем дати (грудень-лютий - зима тощо) - початкове значення поля сезону."""
    return {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
            6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}[day.month]


class CapsuleV3Form(forms.Form):
    """Параметри капсули. Перевірка залежить від вибраного виду, варіанта й погодного режиму ."""
    kind = forms.ChoiceField(label="Вид капсули", choices=KINDS, widget=forms.RadioSelect)
    travel_variant = forms.ChoiceField(label="Тип подорожі", choices=TRAVEL_VARIANTS, required=False,
                                       widget=forms.RadioSelect)
    character = forms.ChoiceField(label="Характер", choices=CHARACTER_CHOICES, required=False, widget=forms.RadioSelect)
    work_event = forms.ChoiceField(label="Робота чи навчання?", choices=WORK_EVENTS, required=False)
    work_formality = forms.ChoiceField(label="Який дрескод для роботи чи навчання?", required=False, choices=[],
                                       help_text="За замовчуванням: для роботи – напівформальний стиль, "
                                                 "для навчання – повсякденний.")
    outfits = forms.IntegerField(label="Скільки різних образів потрібно?", min_value=1, max_value=MAX_OUTFITS)
    dressy = forms.BooleanField(label="Потрібні образи для особливих подій", required=False)
    dressy_event = forms.ChoiceField(label="Для якої події потрібні образи?", choices=DRESSY_EVENTS,
                                     required=False, help_text="Поки можна вибрати один тип події")
    dressy_outfits = forms.IntegerField(label="Скільки образів потрібно для цієї події?", required=False,
                                        min_value=1, max_value=MAX_OUTFITS,
                                        help_text="Ці образи входять до загальної кількості")
    weather_mode = forms.ChoiceField(label="Погода", choices=WEATHER_MODES, widget=forms.RadioSelect)
    season = forms.ChoiceField(label="Сезон", required=False, choices=[("", "Оберіть сезон")] + SEASONS)
    manual_conditions = forms.CharField(required=False, widget=forms.HiddenInput)
    city = forms.CharField(label="Місто", required=False, max_length=200)
    city_label = forms.CharField(required=False, widget=forms.HiddenInput)
    city_lat = forms.FloatField(required=False, min_value=-90, max_value=90, widget=forms.HiddenInput)
    city_lon = forms.FloatField(required=False, min_value=-180, max_value=180, widget=forms.HiddenInput)
    start = forms.DateField(label="Перший день", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    days = forms.IntegerField(label="Кількість днів", required=False, min_value=1, max_value=14)
    accessories = forms.MultipleChoiceField(label="Обов'язкові групи аксесуарів", required=False,
                                             choices=list(ACCESSORY_LABELS.items()),
                                             widget=forms.CheckboxSelectMultiple)
    max_items = forms.IntegerField(label="Не більше речей (необов'язково)", required=False, min_value=3, max_value=40)
    excluded = forms.CharField(required=False, widget=forms.HiddenInput)
    replace_id = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = {e["code"]: e for e in event_options()}
        options = sorted({n for code in ("work", "study") for n in self.events[code]["formality_options"]})
        self.fields["work_formality"].choices = [("", "Типова для ситуації")] + \
            [(str(n), DRESSCODE_CHOICE_LABELS.get(n, str(n))) for n in options]
        today = timezone.localdate()
        defaults = VARIANT_DEFAULTS["city"]
        for name, value in (("kind", "travel"), ("travel_variant", "city"), ("character", "casual"),
                            ("work_event", "work"), ("outfits", defaults["outfits"]), ("dressy", defaults["dressy"]),
                            ("dressy_event", defaults["dressy_event"]), ("dressy_outfits", defaults["dressy_outfits"]),
                            ("weather_mode", "season"), ("season", season_of(today)),
                            ("manual_conditions", encode_json([{"t_min": "", "t_max": ""}])),
                            ("start", today + timedelta(days=1)), ("days", 5)):
            self.fields[name].initial = value
        current = self.data.get("dressy_event") if self.is_bound else self.initial.get("dressy_event")
        self.fields["dressy_event"].widget.choices = [(code, label) for code, label in DRESSY_EVENTS
                                                      if code not in HIDDEN_DRESSY_EVENTS or code == current]
        self.fields["city"].widget.attrs.update({"id": "capsule-city", "placeholder": "Почніть вводити назву міста"})
        apply_bootstrap(self)

    # ------------------------------------------------------------------ видимий вибір
    def _visible(self, name):
        return [radio for radio in self[name] if radio.data["value"] not in HIDDEN_VARIANTS]

    @property
    def travel_radios(self):
        return self._visible("travel_variant")

    @property
    def character_radios(self):
        return self._visible("character")

    # ------------------------------------------------------------------ перевірка
    def excluded_ids(self):
        """Номери речей, вилучених користувачем із підбору (некоректні значення відкидаються)."""
        raw = (self.cleaned_data.get("excluded") or "").replace(" ", "")
        return sorted({int(x) for x in raw.split(",") if x.isdigit()})

    def _manual(self, raw):
        """Ручні погодні умови з JSON: від 1 до MAX_MANUAL_CONDITIONS різних діапазонів, -60 ≤ t_min ≤ t_max ≤ 60 °C."""
        try:
            entered = json.loads(raw or "[]")
        except (TypeError, ValueError):
            raise ValidationError("Погодні умови: некоректні дані. Оновіть сторінку.")
        if not isinstance(entered, list) or not 1 <= len(entered) <= MAX_MANUAL_CONDITIONS:
            raise ValidationError(f"Укажіть від 1 до {MAX_MANUAL_CONDITIONS} діапазонів температури.")
        checked, seen = [], set()
        for i, entry in enumerate(entered, 1):
            try:
                if not isinstance(entry, dict):
                    raise ValueError
                lo, hi = entry.get("t_min"), entry.get("t_max")
                if lo in (None, "") or hi in (None, "") or isinstance(lo, bool) or isinstance(hi, bool):
                    raise ValueError
                lo, hi = float(lo), float(hi)
                if not (math.isfinite(lo) and math.isfinite(hi) and -60 <= lo <= hi <= 60) or (lo, hi) in seen:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValidationError(f"Діапазон {i}: укажіть різні коректні температури від −60 до 60 °C "
                                      "(мінімальна не вища за максимальну).")
            seen.add((lo, hi))
            checked.append({"t_min": lo, "t_max": hi})
        return checked

    # Поля, що не стосуються вибраного режиму (приховані в інтерфейсі): їхні помилки не блокують формування.
    INACTIVE_DEFAULTS = {"travel_variant": "", "character": "", "work_event": "", "work_formality": "",
                         "dressy_event": "", "dressy_outfits": 0, "city": "", "city_label": "", "city_lat": None,
                         "city_lon": None, "start": None, "days": None, "manual_conditions": ""}

    def inactive_fields(self, data):
        """Поля, які не стосуються вибраного виду, варіанта, особливих подій і погодного режиму."""
        kind, mode = data.get("kind"), data.get("weather_mode")
        character, variant = data.get("character") or "casual", data.get("travel_variant") or "city"
        work_needed = (kind == "travel" and variant == "business") or (kind == "seasonal" and character in ("work", "mixed"))
        out = set()
        out |= {"character"} if kind == "travel" else {"travel_variant"} if kind == "seasonal" else set()
        if not work_needed:
            out |= {"work_event", "work_formality"}
        if not data.get("dressy") or (kind == "travel" and variant == "business"):
            out |= {"dressy_event", "dressy_outfits"}
        if mode != "forecast":
            out |= {"city", "city_label", "city_lat", "city_lon", "start", "days"}
        if mode != "manual":
            out |= {"manual_conditions"}
        return out

    def clean(self):
        """Узгоджує поля з видом і варіантом та перевіряє погодний режим.

        Помилка в неактивному полі вилучається, а поле отримує типове значення. Для ділової поїздки ситуація -
        лише робота без особливих подій. Кількість образів для особливих подій не перевищує загальної N.
        Сезонна капсула не приймає прогнозу; прогноз потребує міста зі списку, першого дня (не в минулому)
        і періоду в межах горизонту прогнозу.
        """
        data = super().clean()
        for name in self.inactive_fields(data):
            if name in self._errors:
                del self._errors[name]
                data[name] = self.INACTIVE_DEFAULTS.get(name)
        kind = data.get("kind")
        if kind == "travel":
            data["travel_variant"] = data.get("travel_variant") or "city"
            data["character"] = ""
        elif kind == "seasonal":
            data["character"] = data.get("character") or "casual"
            data["travel_variant"] = ""
        work_needed = (kind == "travel" and data.get("travel_variant") == "business") or \
            (kind == "seasonal" and data.get("character") in ("work", "mixed"))
        if work_needed:
            event = "work" if kind == "travel" else (data.get("work_event") or "work")
            data["work_event"] = event
            formal = data.get("work_formality") or ""
            if formal and formal not in {str(n) for n in self.events[event]["formality_options"]}:
                self.add_error("work_formality", "Ця формальність недоступна для вибраної ситуації.")
            data["work_formality"] = int(formal) if formal else None
        else:
            data["work_event"], data["work_formality"] = "", None
        if kind == "travel" and data.get("travel_variant") == "business":
            data["dressy"] = False            # ділова поїздка без особливих подій, навіть якщо їх надіслано
        n = data.get("outfits")
        if data.get("dressy"):
            if not data.get("dressy_event"):
                self.add_error("dressy_event", "Оберіть особливу подію.")
            k = data.get("dressy_outfits")
            if not k:
                self.add_error("dressy_outfits", "Укажіть, скільки образів потрібно для особливої події.")
            elif n and k > n:
                self.add_error("dressy_outfits", "Образи для особливих подій входять до загальної кількості, "
                                                 "тому їх не може бути більше.")
        else:
            data["dressy_event"], data["dressy_outfits"] = "", 0
        mode = data.get("weather_mode")
        if kind == "seasonal" and mode == "forecast":
            self.add_error("weather_mode", "Для сезонної капсули прогноз недоступний: оберіть «За сезоном "
                                           "(без прогнозу)» або «Температура вручну».")
        if mode in ("season", "manual") and not data.get("season"):
            self.add_error("season", "Оберіть сезон.")
        if mode == "manual":
            try:
                data["manual_conditions"] = self._manual(data.get("manual_conditions"))
            except ValidationError as exc:
                self.add_error("manual_conditions", exc)
        else:
            data["manual_conditions"] = []
        if mode == "forecast":
            start, days = data.get("start"), data.get("days")
            if start is None:
                self.add_error("start", "Укажіть перший день.")
            if days is None:
                self.add_error("days", "Укажіть кількість днів.")
            if data.get("city_lat") is None or data.get("city_lon") is None or not data.get("city_label"):
                self.add_error("city", "Оберіть місто із запропонованого списку.")
            from outfits.weather import FORECAST_DAYS_MAX
            today = timezone.localdate()
            if start and start < today:
                self.add_error("start", "Прогноз для минулих дат недоступний.")
            elif start and days and start + timedelta(days=days - 1) > today + timedelta(days=FORECAST_DAYS_MAX - 1):
                self.add_error("days", "Увесь період має входити в доступний горизонт прогнозу. "
                                       "Зменште період або задайте температуру вручну.")
        return data

    # ------------------------------------------------------------------ подання
    def occasion_codes(self):
        """[(подія, формальність)] основного характеру; перша - головна (≥ 1 образ у кожній погодній умові)."""
        d = self.cleaned_data
        return occasions_of(d)


def occasions_of(d):
    """[(подія, формальність)] за видом і варіантом: місто - прогулянка, ділова поїздка - робота, сезонна - за
    характером (повсякденна, робота / навчання або обидві)."""
    work = (d.get("work_event") or "work", d.get("work_formality"))
    if d.get("kind") == "travel":
        return [work] if d.get("travel_variant") == "business" else [("walk", None)]
    return {"casual": [("walk", None)], "work": [work], "mixed": [("walk", None), work]}[d.get("character") or "casual"]


def form_params(data):
    """Очищені дані форми -> JSON для Capsule.params (відновлення форми й «Сформувати знову»)."""
    out = {}
    for key, value in data.items():
        if key in ("replace_id",):
            continue
        out[key] = value.isoformat() if hasattr(value, "isoformat") else value
    out["version"] = 3
    if data.get("kind") == "travel" and data.get("travel_variant") == "business":
        out["business_scope"] = BUSINESS_SCOPE        # позначка постановки «лише робота» (для пояснення при повторі)
    return out


def initial_from_params(params):
    """Збережені параметри -> початкові значення форми (службові ключі version і result вилучаються)."""
    data = dict(params)
    data.pop("version", None)
    data.pop("result", None)
    if not data.get("dressy"):
        # Особливі виходи вимкнено: у прихованих полях - значення за замовчуванням варіанта (а не збережений 0,
        # який не проходить перевірку мінімуму). Вимоги особливого виходу це не створює: прапорець лишається вимкненим.
        defaults = VARIANT_DEFAULTS.get(data.get("travel_variant") or data.get("character") or "city",
                                        VARIANT_DEFAULTS["city"])
        data["dressy_outfits"] = data.get("dressy_outfits") or defaults["dressy_outfits"]
        data["dressy_event"] = data.get("dressy_event") or defaults["dressy_event"]
    if isinstance(data.get("manual_conditions"), list):
        data["manual_conditions"] = encode_json(data["manual_conditions"] or [{"t_min": "", "t_max": ""}])
    if data.get("work_formality") is None:
        data["work_formality"] = ""
    return data


def unsupported_variant(params) -> bool:
    """Чи збережено капсулу виду, якого вже немає у видимому виборі форми (море / відпочинок, змішана)."""
    kind = params.get("kind")
    variant = params.get("travel_variant") if kind == "travel" else params.get("character")
    return variant in HIDDEN_VARIANTS


def reform_initial(params):
    """Початкові значення форми для «Сформувати знову»: (initial, пояснення або None).

    Збережені параметри не змінюються: змінюється лише те, що буде показано у формі.
    """
    initial = initial_from_params(params)
    if params.get("kind") == "seasonal" and params.get("weather_mode") == "forecast":
        initial["weather_mode"] = "season"
        if not initial.get("season"):
            from datetime import date
            try:
                start = date.fromisoformat(params.get("start") or "")
            except (TypeError, ValueError):
                start = timezone.localdate()
            initial["season"] = season_of(start)
        return initial, SEASONAL_FORECAST_NOTE
    if params.get("kind") == "travel" and params.get("travel_variant") == "business" and \
            params.get("business_scope") != BUSINESS_SCOPE:
        initial["dressy"] = False
        return initial, BUSINESS_REFORM_NOTE
    return initial, None
