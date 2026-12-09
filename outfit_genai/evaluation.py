"""Допоміжне незалежне оцінювання образів засобами Gemini за критеріями оцінювання користувачем.

Модель отримує колаж оригінальних фотографій, характеристики речей та умови події.
Оцінки користувача, бал моделі C, спосіб добору, позиція образу та дата не передаються.

Оцінювання виконується за п'ятибальною шкалою з описом рівнів для кожного критерію (RUBRIC).
За недостатності даних модель повертає None та пояснення. За відсутності температури
критерій відповідності погоді не оцінюється, його бал зберігається як None.

Новий запит виконується після збереження оцінки користувача та підтвердження передачі фотографій.
Ключ кешування враховує колаж, текст запиту, шкалу оцінювання, модель та версію.
Готова відповідь повторно використовується без звернення до API та нової згоди.
Автоматичні повтори не передбачені, повторна спроба потребує окремого підтвердження.

Оцінка Gemini має допоміжний характер, не є еталоном якості та не впливає на формування
рекомендацій, модель C, персоналізацію чи оцінку користувача.
"""
from __future__ import annotations

import hashlib
import json
import re
import logging
import time
from dataclasses import dataclass
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from PIL import Image

from accounts.models import Profile
from wardrobe.models import Item

from . import client, collage, conf, prompt
from .models import (EVAL_CRITERIA, STATUS_DONE, STATUS_FAILED, STATUS_PENDING, STATUS_UNKNOWN,
                     GeneratedOutfitEvaluation, OutfitEvaluationComparison)
from .services import GenaiError

log = logging.getLogger(__name__)

USER_FAILED = "Не вдалося отримати оцінку ШІ. Спробуйте пізніше."
USER_UNKNOWN = "Сервіс не відповів вчасно. Зачекайте хвилину й натисніть «Перевірити ще раз»."
DISCLAIMER = ("Оцінка ШІ – допоміжне судження генеративної моделі Google Gemini, а не еталонна оцінка. "
              "Вона не змінює ні вашу оцінку, ні підбір образів.")

# ---------------------------------------------------------------- шкала (версія e3; бали порівнянні з e2)
# Порядок у відповіді: спершу окремі критерії, загальна оцінка – останньою (як підсумок).
ORDER = ("look", "occasion_fit", "weather_fit", "overall")
LABELS = {"look": "Поєднання речей", "occasion_fit": "Відповідність події", "weather_fit": "Відповідність погоді",
          "overall": "Загальна оцінка"}
RUBRIC = {
    "look": ("кольори, стиль, силуети й цілісність комплекту; підстава – фото й заданий колір", {
        5: "Кольори, стиль і силуети узгоджені; комплект цілісний, жодна річ не вирізняється недоречно.",
        4: "Комплект цілісний; є дрібне зауваження (відтінок, акцент), яке не порушує загального враження.",
        3: "Поєднання загалом допустиме, але цілісність слабша: одна річ помітно вирізняється за кольором або стилем.",
        2: "Кілька речей погано узгоджуються між собою або одна помітно суперечить решті; варто замінити якусь річ.",
        1: "Речі здебільшого не узгоджуються за стилем і кольором; цілісного образу не видно.",
    }),
    "occasion_fit": ("тип одягу й рівень формальності щодо події, заданого рівня формальності й місця", {
        5: "Усі речі відповідають характеру події й заданому рівню формальності.",
        4: "Загалом відповідає; одна річ на межі допустимої формальності, але доречності не порушує.",
        3: "Одна річ помітно не відповідає заданій формальності чи характеру події; образ доречний із застереженням.",
        2: "Кілька речей не відповідають події або заданій формальності; доречність образу сумнівна.",
        1: "Комплект за характеристиками розрахований на інший тип події чи рівень формальності.",
    }),
    "weather_fit": ("сезонність, рівень утеплення, шари й тип взуття щодо температури та опадів; фактичний тепловий "
                    "комфорт за фото не визначається", {
        5: "Шари, утеплення, сезонність і взуття за характеристиками узгоджуються з діапазоном температури та опадами.",
        4: "Загалом відповідає; є незначне зауваження (наприклад, на нижній межі діапазону комплект може бути "
           "дещо легким).",
        3: "Один елемент помітно не узгоджується з погодою (наприклад, бракує верхнього шару або взуття менш "
           "придатне для опадів).",
        2: "Кілька елементів погано узгоджуються з погодою; комплект, імовірно, недостатньо пристосований до цих умов.",
        1: "За характеристиками комплект розрахований на зовсім іншу погоду (наприклад, лише літні речі за "
           "мінусової температури).",
    }),
    "overall": ("цілісне судження про те, чи можна вдягти образ у цих умовах; не середнє арифметичне", {
        5: "Образ можна вдягти в цих умовах без змін.",
        4: "Образ можна вдягти; одна дрібна зміна могла б його покращити.",
        3: "Образ можна вдягти, але варто замінити одну річ.",
        2: "Образ, імовірно, потребує заміни кількох речей.",
        1: "Образ не варто вдягати в цих умовах.",
    }),
}


def rubric_text() -> str:
    lines = []
    for name in ORDER:
        what, levels = RUBRIC[name]
        lines.append(f"{LABELS[name]} ({name}) – {what}:")
        lines += [f"  {k} – {levels[k]}" for k in (5, 4, 3, 2, 1)]
    return "\n".join(lines)


SYSTEM = """Ти – незалежний помічник, який оцінює комплект одягу за критеріями й шкалою 1–5, наведеними нижче. Твоя оцінка допоміжна: це судження генеративної моделі, а не еталон і не вимірювання комфорту.

Вхідні дані:
- колаж оригінальних фотографій речей; номер на колажі відповідає номеру речі в списку;
- характеристики кожної речі, задані користувачем або типові для підкатегорії (позначено); «не вказано» означає, що даних немає;
- умови: подія, рівень формальності, місце, температура й опади або лише сезон.
Іншої інформації ти не отримуєш і не повинен про неї припускати.

Правила:
1. Оцінюй лише за наданими фото, характеристиками й умовами. Не вигадуй матеріалів, товщини тканини, бренду чи деталей, яких не видно й не вказано.
2. Для погоди спирайся на сезонність, рівень утеплення, шари, тип взуття, температуру та опади. Не роби висновків про фактичний тепловий комфорт лише за фотографією і не стверджуй, що людині точно буде тепло, холодно чи незручно.
3. Не вважай жоден вид одягу чи взуття недоречним завжди: зважай на конкретну подію й заданий рівень формальності.
4. Рівень формальності речей задає сам користувач за власним відчуттям: це персональні позначки, а не загальні правила. Відповідність події оцінюй за загальноприйнятими нормами, але якщо твоя думка розходиться з позначкою користувача, прямо назви це в поясненні (наприклад: «за загальними нормами кросівки – повсякденне взуття, хоча у вас вони позначені як напівформальні»).
5. Якщо подія поєднує кілька місць (наприклад, «Ресторан, театр»), оцінюй відповідність заданому рівню формальності, а не найсуворішому з місць.
6. Речі, позначені як «знімний шар для дороги надворі», вдягаються лише в дорозі. Якщо місце – «у приміщенні, з дорогою надворі», погоду оцінюй для дороги разом зі знімними шарами, а відповідність події й поєднання – насамперед для образу на місці без них.
7. Якщо для критерію бракує даних для змістовного висновку, поверни для нього score = null, а reason почни словами «Недостатньо даних:» і назви, чого бракує. Це стосується й загальної оцінки: якщо змістовний висновок неможливий, не вигадуй бал.
8. Загальна оцінка – цілісне судження, а не середнє. Серйозна невідповідність події чи погоді (1–2) зазвичай обмежує загальну оцінку до 3 і нижче.
9. До кожного критерію дай одне коротке речення пояснення українською (до 200 символів) з посиланням на конкретні речі за назвою з переліку (наприклад, «джинси», «піджак»), без номерів.
10. Відповідай лише JSON за заданою схемою.

Шкала:
""" + rubric_text()


def schema(has_temperature: bool) -> dict:
    names = [n for n in ORDER if has_temperature or n != "weather_fit"]
    entry = {"type": "object", "additionalProperties": False, "required": ["score", "reason"],
             "properties": {"score": {"type": ["integer", "null"], "minimum": 1, "maximum": 5},
                            "reason": {"type": "string"}}}
    return {"type": "object", "additionalProperties": False, "required": names,
            "properties": {n: entry for n in names}}


# ---------------------------------------------------------------- вхідні дані
def _num(x):
    return f"{x:g}" if x is not None else ""


def context_lines(payload) -> tuple[list, dict]:
    """Рядки умов для запиту й знімок умов. Дата в запит не входить; без температури – лише сезон дати."""
    from outfits.services.engine import get_rules
    from outfits.engine.context_rules import seasons_of
    from outfits.services.items import CODE_SEASON_LABELS, FORMALITY_LABELS
    from outfits.services.recommendation import VENUE_LABELS, event_options
    events = {e["code"]: e["label"] for e in event_options()}
    event = str(payload.get("event") or "")
    formality = payload.get("formality")
    venue = payload.get("venue_key") or ""
    t_min, t_max = payload.get("t_min"), payload.get("t_max")
    has_temp = t_min is not None and t_max is not None
    ctx = {"event": events.get(event, event), "formality": FORMALITY_LABELS.get(formality, "не вказано"),
           "venue": VENUE_LABELS.get(venue, "не вказано")}
    lines = [f"- Подія: {ctx['event']}",
             f"- Рівень формальності: {ctx['formality']} (можливі: повсякденний, напівформальний, формальний)",
             f"- Місце: {ctx['venue']}"]
    if has_temp:
        ctx["temperature"] = f"від {_num(float(t_min))} до {_num(float(t_max))} °C"
        lines.append(f"- Температура протягом дня: {ctx['temperature']}")
        rain, snow = payload.get("rain"), payload.get("snow")
        if rain is None and snow is None:
            ctx["precipitation"] = "даних немає"
        else:
            kinds = [w for w, flag in (("дощ", rain), ("сніг", snow)) if flag]
            ctx["precipitation"] = "очікується " + " і ".join(kinds) if kinds else "без опадів"
        lines.append(f"- Опади: {ctx['precipitation']}")
    else:
        day = date.fromisoformat(str(payload["day"]))
        order = ("winter", "spring", "summer", "autumn")
        codes = seasons_of(day, get_rules().cfg)
        ctx["season"] = ", ".join(CODE_SEASON_LABELS[c] for c in order if c in codes) or "не вказано"
        lines.append(f"- Температура: не задано; сезон: {ctx['season']}")
    return lines, ctx


def _formality(attr) -> str:
    """Підтверджена формальність - персональна позначка користувача (правило 4 системної інструкції)."""
    text = _attr(attr)
    return text + " (позначка користувача)" if attr.source == "confirmed" else text


def _attr(attr) -> str:
    if attr.source == "na":
        return "не стосується"
    if not attr.value or attr.source == "unknown":
        return "не вказано"
    return attr.value + (" (типово для підкатегорії)" if attr.source == "typical" else "")


def item_lines(ordered, removable: set) -> list:
    from outfits.services.items import describe
    from outfits.services.recommendation import ROLE_LABELS
    lines = []
    for n, (item, role) in enumerate(ordered, 1):
        a = describe(item)
        role_text = ROLE_LABELS.get(role, role) + ("; знімний шар для дороги надворі" if item.pk in removable else "")
        lines.append(f"{n}. {item.subcategory.name} – роль: {role_text}; колір: {_attr(a['color'])}; "
                     f"сезони: {_attr(a['seasons'])}; формальність: {_formality(a['formality'])}; "
                     f"утеплення: {_attr(a['warmth'])}")
    return lines


@dataclass
class Prepared:
    items: list            # [(Item, роль)] у порядку колажу
    removable: set
    collage_png: bytes
    prompt: str
    schema: dict
    has_temperature: bool
    context: dict
    key: str


def prepare(profile, payload) -> Prepared:
    """Колаж, текст запиту й ключ без звернення до API. Ключ – SHA-256 від пікселів колажу, тексту запиту
    (характеристики й умови), системної інструкції зі шкалою, схеми, моделі й параметрів запиту."""
    pairs = [(int(pk), str(role)) for pk, role in payload.get("items", [])]
    items = {i.pk: i for i in Item.objects.filter(profile=profile, pk__in=[pk for pk, _ in pairs])
             .select_related("subcategory", "color")}
    if not pairs or len(items) != len({pk for pk, _ in pairs}):
        raise GenaiError("Частини речей цього образу вже немає в гардеробі.")
    ordered = prompt.order_items([(items[pk], role) for pk, role in pairs])
    photos = []
    for item, _ in ordered:
        if not item.image:
            raise GenaiError(f"Немає фото речі «{item.subcategory.name}».")
        try:
            with item.image.open("rb") as fh:
                photo = Image.open(fh)
                photo.load()
        except (FileNotFoundError, OSError) as exc:
            raise GenaiError(f"Не вдалося відкрити фото речі «{item.subcategory.name}».") from exc
        photos.append(photo)
    sheet = collage.build(photos)
    removable = {int(pk) for pk in payload.get("removable") or []}
    ctx_lines, ctx = context_lines(payload)
    has_temp = "temperature" in ctx
    asked = ", ".join(LABELS[n].lower() for n in ORDER if has_temp or n != "weather_fit")
    text = ("Умови:\n" + "\n".join(ctx_lines) + "\n\nРечі (номер на колажі – опис):\n" +
            "\n".join(item_lines(ordered, removable)) + f"\n\nОціни комплект за критеріями: {asked}.")
    sch = schema(has_temp)
    key = hashlib.sha256("|".join([
        conf.eval_model(), conf.EVAL_PROMPT_VERSION, conf.COLLAGE_VERSION, conf.EVAL_THINKING_LEVEL,
        conf.EVAL_MEDIA_RESOLUTION, SYSTEM, json.dumps(sch, sort_keys=True), text, collage.fingerprint(sheet),
    ]).encode("utf-8")).hexdigest()
    return Prepared(ordered, removable, collage.to_png(sheet), text, sch, has_temp, ctx, key)


# ---------------------------------------------------------------- відповідь моделі
def parse(text: str, has_temperature: bool) -> dict:
    """Перевірка формату відповіді Gemini за кожним запитаним критерієм.

        Бал має бути цілим числом від 1 до 5 або None (bool не допускається).
        Пояснення має бути непорожнім рядком, нормалізується та обмежується 300 символами.
        За відсутності температури бал відповідності погоді зберігається як None, пояснення не зберігається.

        Некоректний формат відповіді спричиняє помилку. Достовірність оцінки не перевіряється.
        """
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise client.GenaiFailed("Відповідь моделі не є коректним JSON.") from exc
    if not isinstance(data, dict):
        raise client.GenaiFailed("Відповідь моделі не відповідає схемі.")
    scores, reasons = {}, {}
    for name in ORDER:
        if name == "weather_fit" and not has_temperature:
            scores[name] = None
            continue
        entry = data.get(name)
        if not isinstance(entry, dict) or "score" not in entry:
            raise client.GenaiFailed(f"У відповіді моделі немає критерію {name}.")
        score, reason = entry.get("score"), entry.get("reason")
        if score is not None and (isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 5):
            raise client.GenaiFailed(f"Некоректний бал {name}: {score!r}.")
        if not isinstance(reason, str) or not reason.strip():
            raise client.GenaiFailed(f"Немає пояснення для критерію {name}.")
        scores[name], reasons[name] = score, " ".join(reason.split())[:300]
    return {"scores": scores, "reasons": reasons}


# ---------------------------------------------------------------- стан, ліміт, резервування
def _stale(row) -> bool:
    return row.status == STATUS_PENDING and row.requested_at < timezone.now() - timedelta(
        seconds=2 * conf.timeout_seconds() + 30)


def used_today(profile) -> int:
    """Зарезервовані спроби оцінки за сьогодні (окремий ліміт від зображень)."""
    return GeneratedOutfitEvaluation.objects.filter(profile=profile, last_attempt_on=timezone.localdate()).aggregate(
        n=Sum("attempts_on_day"))["n"] or 0


def find_rating(profile, payload):
    from outfits.models import OutfitRating
    from outfits.ratings import RatingError, identity_key
    try:
        key = identity_key(payload)
    except RatingError as exc:
        raise GenaiError(str(exc)) from exc
    return OutfitRating.objects.filter(profile=profile, identity_key=key).first()


def lookup(profile, key):
    row = GeneratedOutfitEvaluation.objects.filter(profile=profile, eval_key=key).first()
    if row is not None and _stale(row):
        GeneratedOutfitEvaluation.objects.filter(pk=row.pk, status=STATUS_PENDING).update(
            status=STATUS_UNKNOWN, error="Запит перервано: невідомо, чи його виконано.")
        row.refresh_from_db()
    return row


def reserve(profile, prep: Prepared, *, confirm_retry: bool):
    """Атомарно: готова відповідь, незавершений запит, окремий денний ліміт; стан pending записується до звернення
    до API. Повертає (запис, зарезервовано). Pending, старший за 2 тайм-аути + 30 с, вважається unknown; повтор
    після failed чи unknown потребує confirm_retry. Лічильники attempts і attempts_on_day збільшуються тут, під час
    резервування, тож рахують зарезервовані спроби, а не підтверджені звернення до API."""
    with transaction.atomic():
        Profile.objects.select_for_update().get(pk=profile.pk)
        row = GeneratedOutfitEvaluation.objects.select_for_update().filter(profile=profile, eval_key=prep.key).first()
        if row is not None and _stale(row):
            row.status, row.error = STATUS_UNKNOWN, "Запит перервано: невідомо, чи його виконано."
        if row is not None and row.status == STATUS_DONE:
            return row, False
        if row is not None and row.status == STATUS_PENDING:
            raise GenaiError("Оцінка вже готується. Зачекайте й перевірте ще раз.", STATUS_PENDING, row)
        if row is not None and row.status in (STATUS_FAILED, STATUS_UNKNOWN) and not confirm_retry:
            raise GenaiError("Попередня спроба не вдалася. Підтвердьте повторну спробу: це новий платний запит, "
                             "він зарахується до денного ліміту.", row.status, row)
        limit = conf.eval_daily_limit()
        if used_today(profile) >= limit:
            raise GenaiError(f"На сьогодні досягнуто ліміту запитів оцінки ШІ ({limit}). Збережені оцінки "
                             "переглядати можна.", row.status if row else None, row)
        now, today = timezone.now(), timezone.localdate()
        if row is None:
            row = GeneratedOutfitEvaluation(profile=profile, eval_key=prep.key)
        row.model, row.prompt_version = conf.eval_model(), conf.EVAL_PROMPT_VERSION
        row.status, row.error, row.requested_at, row.finished_at = STATUS_PENDING, "", now, None
        row.attempts += 1
        row.attempts_on_day = (row.attempts_on_day if row.last_attempt_on == today else 0) + 1
        row.last_attempt_on = today
        row.items = [{"pk": i.pk, "role": r, "removable": i.pk in prep.removable, "subcategory": i.subcategory.name,
                      "color": i.color.name if i.color else ""} for i, r in prep.items]
        row.context = prep.context
        try:
            with transaction.atomic():
                row.save()
        except IntegrityError as exc:
            raise GenaiError("Оцінка вже готується. Зачекайте й перевірте ще раз.", STATUS_PENDING) from exc
        return row, True


def _finish(row, **fields):
    for name, value in fields.items():
        setattr(row, name, value)
    row.finished_at = timezone.now()
    row.save()
    return row


def is_current(comparison) -> bool:
    """Пара отримана за поточними або порівнянними правилами (conf.EVAL_COMPATIBLE_VERSIONS) і тією самою моделлю.
    Пари за непорівнянними правилами лишаються в базі й CSV-експорті, але не показуються й не входять до
    статистики, доки їх не замінено."""
    ev = comparison.evaluation
    return ev.prompt_version in conf.EVAL_COMPATIBLE_VERSIONS and ev.model == conf.eval_model()


def current_pairs():
    """Пари з порівнянною версією інструкції й поточною моделлю (для показу й статистики)."""
    return OutfitEvaluationComparison.objects.filter(evaluation__prompt_version__in=conf.EVAL_COMPATIBLE_VERSIONS,
                                                     evaluation__model=conf.eval_model())


def _attach(rating, row):
    """Формування пари оцінок користувача та ШІ для статистичного аналізу.

        Для кожної оцінки користувача створюється одна пара зі збереженням балів на момент запиту.
        Нова відповідь ШІ оновлює наявну пару та знімок балів, не змінюючи оцінку користувача.
        Відповідь ШІ зберігається окремо (GeneratedOutfitEvaluation) навіть після видалення пари.
        """
    cmp, _ = OutfitEvaluationComparison.objects.update_or_create(rating=rating, defaults={
        "evaluation": row, **{f"user_{n}": getattr(rating, n) for n in EVAL_CRITERIA}})
    return cmp


def request(profile, payload, *, consent: bool, confirm_retry: bool = False, prepared=None):
    """Повертає (порівняння, звернення_до_API_було). Порядок: модуль увімкнено; власна оцінка збережена; наявна
    порівнянна пара повертається без запиту; заміна непорівнянної пари - лише зі згодою; підготовка й готова
    відповідь за тим самим ключем (без нової згоди, фото не передаються); згода перед новою спробою;
    резервування; один запит до Gemini."""
    if not conf.enabled():
        raise GenaiError("Оцінку ШІ вимкнено: не задано GEMINI_API_KEY.")
    rating = find_rating(profile, payload)
    if rating is None:
        raise GenaiError("Спершу збережіть власну оцінку цього образу.")
    existing = OutfitEvaluationComparison.objects.filter(rating=rating).select_related("evaluation").first()
    if existing is not None and is_current(existing):
        return existing, False
    if existing is not None and not consent:          # пару за попередніми правилами замінюємо лише за згодою
        raise GenaiError("Підтвердьте передачу фото речей у Google.")
    prep = prepared or prepare(profile, payload)
    cached = lookup(profile, prep.key)
    if cached is not None and cached.status == STATUS_DONE:      # та сама відповідь уже є – нічого не передається
        return _attach(rating, cached), False
    if not consent:
        raise GenaiError("Підтвердьте передачу фото речей у Google.")
    row, reserved = reserve(profile, prep, confirm_retry=confirm_retry)
    if not reserved:
        return _attach(rating, row), False
    started, result = time.monotonic(), None
    try:
        result = client.evaluate(api_key=conf.api_key(), model=row.model, collage_png=prep.collage_png, system=SYSTEM,
                                 prompt=prep.prompt, schema=prep.schema, thinking_level=conf.EVAL_THINKING_LEVEL,
                                 media_resolution=conf.EVAL_MEDIA_RESOLUTION, timeout_s=conf.timeout_seconds())
        parsed = parse(result.text, prep.has_temperature)
    except client.GenaiFailed as exc:
        _finish(row, status=STATUS_FAILED, error=str(exc)[:300], duration_ms=int((time.monotonic() - started) * 1000),
                input_tokens=getattr(result, "input_tokens", None), output_tokens=getattr(result, "output_tokens", None))
        log.warning("Gemini: помилка оцінки (запис %s): %s", row.pk, exc)
        raise GenaiError(USER_FAILED, STATUS_FAILED, row) from exc
    except Exception as exc:                          # noqa: BLE001
        message = str(exc) if isinstance(exc, client.GenaiUnknown) else \
            "Непередбачена помилка під час звернення до сервісу: невідомо, чи запит виконано."
        _finish(row, status=STATUS_UNKNOWN, error=message[:300], duration_ms=int((time.monotonic() - started) * 1000))
        log.warning("Gemini: невідомий результат оцінки (запис %s): %r", row.pk, exc)
        raise GenaiError(USER_UNKNOWN, STATUS_UNKNOWN, row) from exc
    _finish(row, status=STATUS_DONE, error="", reasons=parsed["reasons"],
            duration_ms=int((time.monotonic() - started) * 1000),
            input_tokens=result.input_tokens, output_tokens=result.output_tokens, **parsed["scores"])
    return _attach(rating, row), True


def user_error(row) -> str:
    if row is None:
        return ""
    return {STATUS_FAILED: USER_FAILED, STATUS_UNKNOWN: USER_UNKNOWN}.get(row.status, "")


# ---------------------------------------------------------------- подання й статистика
def view_rows(comparison) -> list:
    """Рядки «критерій – ваша оцінка (на момент запиту) – оцінка ШІ – пояснення ШІ»."""
    ev = comparison.evaluation
    out = []
    for name in ("overall", "weather_fit", "occasion_fit", "look"):
        if name == "weather_fit" and "temperature" not in (ev.context or {}):
            continue
        out.append({"name": name, "label": LABELS[name], "user": getattr(comparison, f"user_{name}"),
                    "ai": getattr(ev, name), "reason": strip_numbers((ev.reasons or {}).get(name, ""))})
    return out


_NUMBERS = re.compile(r"\s*\((?:№\s*)?\d+(?:\s*(?:,|і|та|й|-|–)\s*\d+)*\)")


def strip_numbers(text: str) -> str:
    """Вилучає номери речей у колажі з пояснення перед відображенням користувачеві.
        Збережений текст відповіді ШІ не змінюється."""
    return " ".join(_NUMBERS.sub("", text or "").split()).replace(" ,", ",").replace(" .", ".")


def statistics(profile=None, *, since=None) -> dict:
    """Розрахунок показників узгодженості оцінок користувача та ШІ за наявними парами балів.

        Враховуються пари поточної моделі Gemini та сумісних версій інструкції (current_pairs).
        Бали користувача відповідають моменту формування пари. Формули визначено в outfits.rating_pairs.

        profile=None - статистика всіх користувачів, інакше - лише зазначеного профілю.
        since - нижня часова межа для додаткового підрахунку пар загальної оцінки.
        Час формування пари визначається як пізніший із часу її створення та часу запиту до ШІ.

        Виконується один запит до БД. Узгодженість оцінок не є доказом їхньої достовірності.
        """
    from django.db.models.functions import Greatest

    from outfits.rating_pairs import by_criteria
    qs = current_pairs()
    if profile is not None:
        qs = qs.filter(rating__profile=profile)
    names = ("overall", "weather_fit", "occasion_fit", "look")
    rows = list(qs.annotate(snapshot_at=Greatest("created_at", "evaluation__requested_at")).values(
        "rating__profile_id", "snapshot_at", *[f"user_{n}" for n in names], *[f"evaluation__{n}" for n in names]))
    criteria = by_criteria(rows, names, lambda r, n: r[f"user_{n}"], lambda r, n: r[f"evaluation__{n}"])
    paired = [r for r in rows if any(r[f"user_{n}"] is not None and r[f"evaluation__{n}"] is not None for n in names)]
    out = {"total": len(rows), "not_assessable": sum(r["evaluation__overall"] is None for r in rows),
           "criteria": [{"label": LABELS[c["name"]], **c} for c in criteria],
           "users": len({r["rating__profile_id"] for r in paired})}
    if since is not None:
        out["overall_since"] = sum(1 for r in rows if r["user_overall"] is not None
                                   and r["evaluation__overall"] is not None and r["snapshot_at"] >= since)
    return out


EXPORT_FIELDS = ["comparison_id", "rating_id", "requested_at", "day", "event", "venue", "formality", "t_min", "t_max",
                 "rain", "snow", "strategy", "position", "model_c_logit",
                 "user_overall", "user_weather_fit", "user_occasion_fit", "user_look",
                 "ai_overall", "ai_weather_fit", "ai_occasion_fit", "ai_look",
                 "ai_model", "ai_prompt_version", "input_tokens", "output_tokens", "items"]


def export_rows(profile=None):
    """Формування рядків CSV (EXPORT_FIELDS) для всіх пар оцінок або зазначеного профілю,
        включно з парами за непорівнянними версіями оцінювання.

        Умови події та model_c_logit відповідають моменту показу образу;
        user_* - бали користувача на момент запиту до ШІ;
        ai_* - результати оцінювання засобами ШІ;
        items - склад образу із зазначенням ролей речей та знімних шарів.
        """
    qs = OutfitEvaluationComparison.objects.select_related("rating", "evaluation").order_by("created_at", "pk")
    if profile is not None:
        qs = qs.filter(rating__profile=profile)
    for c in qs:
        r, e = c.rating, c.evaluation
        yield {
            "comparison_id": c.pk, "rating_id": r.pk, "requested_at": c.created_at.isoformat(), "day": r.day.isoformat(),
            "event": r.event, "venue": r.venue_key, "formality": r.formality, "t_min": r.t_min, "t_max": r.t_max,
            "rain": r.rain, "snow": r.snow, "strategy": r.strategy, "position": r.position,
            "model_c_logit": r.model_logit,
            **{f"user_{n}": getattr(c, f"user_{n}") for n in EVAL_CRITERIA},
            **{f"ai_{n}": getattr(e, n) for n in EVAL_CRITERIA},
            "ai_model": e.model, "ai_prompt_version": e.prompt_version, "input_tokens": e.input_tokens,
            "output_tokens": e.output_tokens,
            "items": "; ".join(f"{i.get('subcategory')} ({i.get('role')}{', знімний' if i.get('removable') else ''})"
                               for i in e.items or []),
        }
