"""Урахування оцінок користувача під час ранжування рекомендацій сторінки «Образи».

Модуль визначає категорію зворотного зв'язку для кожного кандидата. Вона включається
до ключів обох стратегій ранжування після погодних пріоритетів. Числові ваги не використовуються.
Генерація кандидатів, жорсткі правила та оцінювання моделлю C не змінюються.

Підпис образу - множина пар (id речі, роль) без ролі accessory.
Зворотний зв'язок застосовується лише за точного збігу підписів, без урахування часткових збігів.

Умови рекомендації: подія, формальність, venue_key, T_min і T_max (округлені до 0,1 °C),
дощ і сніг (None - опади не оцінювалися).

Погодний стан:
- indoor та unknown - погодні правила неактивні, температури не порівнюються;
- outdoor та indoor_commute без температурних даних - погодний стан невідомий;
- в інших випадках - місце, класи T_min і T_max, дощ і сніг.
Температурні класи визначаються за тими самими межами class_cuts, що й жорсткі правила.

Шкали оцінювання та області їх дії:
- overall: 1-2 негативна, 3 нейтральна, 4-5 позитивна оцінка.
  Область дії - подія, формальність і погодний стан;
- weather_fit: 1-2 негативна оцінка, 3-5 без сигналу.
  Область дії - погодний стан. Погодний контекст має бути активним як для оціненого образу,
  так і для поточної рекомендації;
- occasion_fit: 1-2 негативна оцінка, 3-5 без сигналу.
  Область дії - подія та формальність;
- look: 1-2 негативна оцінка, 3-5 без сигналу.
  Застосовується незалежно від умов рекомендації за збігу підпису образу.

Оброблення повторних оцінок:
Для кожної шкали використовується найновіше заповнене значення серед записів із відповідним
підписом та областю дії. Порядок визначається за updated_at та id.
Нове заповнене значення заміщує попереднє, порожнє поле сигналу не дає.
Очищення поля в одному записі не скасовує значень інших записів.
Видалені записи не враховуються.

Категорії зворотного зв'язку:
- NEGATIVE - лише негативні сигнали: зниження пріоритету в обох стратегіях;
- MIXED - позитивна загальна та хоча б одна негативна додаткова оцінка:
  нейтрально в базовій стратегії, зниження пріоритету в персоналізованій;
- POSITIVE - лише позитивна загальна оцінка: підвищення пріоритету в персоналізованій стратегії;
- NEUTRAL - відсутність активних сигналів: пріоритет за зворотним зв'язком не змінюється.
"""
from __future__ import annotations

from dataclasses import dataclass, field

NEGATIVE = "negative"
MIXED = "mixed"
POSITIVE = "positive"
NEUTRAL = "neutral"

C_KEY = {NEGATIVE: 1, MIXED: 0, POSITIVE: 0, NEUTRAL: 0}            # базова: лише негатив нижче
P_KEY = {POSITIVE: 0, NEUTRAL: 1, MIXED: 2, NEGATIVE: 2}            # персоналізована: позитив вище, негатив нижче

EXCLUDED_ROLES = frozenset({"accessory"})
INACTIVE_VENUES = ("indoor", "unknown", "")      # місця, де погодні правила не діють ("" - місце не збережено)
SCALES = ("overall", "weather_fit", "occasion_fit", "look")


@dataclass(frozen=True)
class Context:
    """Умови рекомендації в поданні збереженої оцінки (ratings.normalize)."""
    event: str
    formality: int | None
    venue_key: str
    t_min: float | None
    t_max: float | None
    rain: bool | None
    snow: bool | None


def context_of(*, event, formality, venue_key, t_min, t_max, rain, snow) -> Context:
    """Ті самі нормалізації, що й під час збереження оцінки (ratings._num, _int, _bool)."""
    from .ratings import _bool, _int, _num
    return Context(str(event).strip(), _int(formality), (venue_key or "").strip(), _num(t_min), _num(t_max),
                   _bool(rain), _bool(snow))


def weather_state(ctx: Context, cuts: dict) -> tuple:
    """Погодний стан для порівняння умов оцінки й поточної рекомендації."""
    from .engine.context_rules import weather_class
    if ctx.venue_key in INACTIVE_VENUES:
        return ("inactive", ctx.venue_key)
    if ctx.t_min is None or ctx.t_max is None:
        return ("unknown", ctx.venue_key)
    return (ctx.venue_key, weather_class(ctx.t_min, cuts), weather_class(ctx.t_max, cuts), ctx.rain, ctx.snow)


def weather_active(ctx: Context) -> bool:
    """Чи діють погодні правила: venue_key «outdoor» (ContextInput.weather_active) або «indoor_commute»
    (ContextInput.travel_active), і відомі обидві температури.

    venue_key_of дає «outdoor» лише для venue outdoor, «indoor_commute» - лише для venue indoor із дорогою,
    тож умови збігаються з умовами рушія правил.
    """
    return ctx.venue_key in ("outdoor", "indoor_commute") and ctx.t_min is not None and ctx.t_max is not None


def scope_matches(scale: str, rated: Context, current: Context, cuts: dict) -> bool:
    """Чи збігається область дії шкали оцінки з умовами поточної рекомендації."""
    if scale == "look":
        return True
    if scale == "occasion_fit":
        return (rated.event, rated.formality) == (current.event, current.formality)
    same_weather = weather_state(rated, cuts) == weather_state(current, cuts)
    if scale == "weather_fit":
        return same_weather and weather_active(rated) and weather_active(current)
    return same_weather and (rated.event, rated.formality) == (current.event, current.formality)   # overall


def signature(pairs) -> frozenset:
    """pairs - (id речі в БД, роль). Аксесуари не входять; ролі решти речей зберігаються."""
    return frozenset((int(pk), str(role)) for pk, role in pairs if str(role) not in EXCLUDED_ROLES)


def category(values: dict) -> str:
    """values - чинні значення шкал (None - сигналу немає) для одного підпису в поточному контексті."""
    overall = values.get("overall")
    extra_negative = any((values.get(s) or 99) <= 2 for s in ("weather_fit", "occasion_fit", "look"))
    if overall is not None and overall >= 4:
        return MIXED if extra_negative else POSITIVE
    if (overall is not None and overall <= 2) or extra_negative:
        return NEGATIVE
    return NEUTRAL


@dataclass
class Feedback:
    """Категорії зворотного зв'язку для поточної рекомендації: підпис -> категорія (лише не нейтральні)."""
    by_signature: dict = field(default_factory=dict)
    pk_of: dict = field(default_factory=dict)              # id речі ядра (рядок) -> pk у БД
    ratings: int = 0                                       # скільки оцінок профілю прочитано

    def category_of(self, candidate) -> str:
        """Категорія кандидата за точним підписом (основні речі з ролями); без збігу - нейтрально."""
        if not self.by_signature:
            return NEUTRAL
        sig = signature((self.pk_of.get(i.id, -1), role) for i, role in zip(candidate.items, candidate.roles))
        return self.by_signature.get(sig, NEUTRAL)


def resolve(rows, current: Context, cuts: dict) -> dict:
    """rows - [(підпис, Context оцінки, updated_at, id, {шкала: значення})]. Повертає {підпис: категорія}."""
    latest = {}                                   # (підпис, шкала) -> ((updated_at, id), значення)
    for sig, rated, updated_at, pk, scores in rows:
        order = (updated_at, pk)
        for scale in SCALES:
            value = scores.get(scale)
            if value is None or not scope_matches(scale, rated, current, cuts):
                continue
            key = (sig, scale)
            if key not in latest or order > latest[key][0]:
                latest[key] = (order, value)
    values = {}
    for (sig, scale), (_, value) in latest.items():
        values.setdefault(sig, {})[scale] = value
    out = {}
    for sig, vals in values.items():
        cat = category(vals)
        if cat != NEUTRAL:
            out[sig] = cat
    return out


def build(profile, current: Context, cuts: dict, pk_of: dict) -> Feedback:
    """Оцінки лише цього профілю: два запити до БД (оцінки й склад), далі - без звернень до БД."""
    from .models import OutfitRating
    qs = (OutfitRating.objects.filter(profile=profile)
          .only("id", "event", "formality", "venue_key", "t_min", "t_max", "rain", "snow", "updated_at",
                *SCALES)
          .prefetch_related("lines"))
    rows = []
    for r in qs:
        sig = signature((line.item_ref, line.role) for line in r.lines.all())
        if not sig:
            continue
        rated = Context(r.event, r.formality, r.venue_key or "", r.t_min, r.t_max, r.rain, r.snow)
        rows.append((sig, rated, r.updated_at, r.pk, {s: getattr(r, s) for s in SCALES}))
    return Feedback(resolve(rows, current, cuts), pk_of, len(rows))
