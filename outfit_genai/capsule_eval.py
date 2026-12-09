"""Допоміжне незалежне оцінювання результату формування капсули засобами Gemini.

Оцінюється збережена капсула або чернетка (Target) відповідно до заданих вимог,
без повторного комбінаторного пошуку. Позначки виконання вимог визначаються алгоритмом.

Критерії відповідають критеріям оцінювання користувачем (capsules.ratings.SCALES), шкала від 1 до 5.
Загальна оцінка є окремим судженням, а не середнім балом за критеріями.
None означає недостатність даних для оцінювання.

До Gemini передаються пронумерований колаж фотографій, вимоги до капсули, позначки їх виконання,
характеристики речей, склад образів і комплектів, ролі речей, знімність шарів та умови використання.
Назва капсули, місто, точні дати, інші речі гардероба, події календаря, оцінки користувача,
службові ключі та оцінки моделі C не передаються.

Новий запит виконується після збереження оцінки користувача та підтвердження передачі фотографій.
Готова відповідь за тим самим eval_key використовується без звернення до API.
Повтор після помилки або невідомого результату потребує окремого підтвердження.
Для оцінювання капсул передбачено окремий денний ліміт зарезервованих спроб.

Оцінка ШІ має допоміжний характер, не є еталоном якості та не впливає на формування капсули,
ранжування й оцінку користувача. Відповідність JSON-схемі не гарантує достовірності оцінки.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Sum
from django.utils import timezone
from PIL import Image

from accounts.models import Profile

from . import client, collage, conf
from .models import (CAPSULE_EVAL_CRITERIA, STATUS_DONE, STATUS_FAILED, STATUS_PENDING, STATUS_UNKNOWN,
                     CapsuleAIEvaluation)
from .services import GenaiError

EMPTY_CAPSULE = "Капсула не містить жодного образу, тому оцінка ШІ недоступна."

log = logging.getLogger(__name__)

USER_FAILED = "Не вдалося отримати оцінку ШІ. Капсулу й вашу оцінку не змінено. Спробуйте пізніше."
USER_UNKNOWN = ("Сервіс не відповів вчасно: невідомо, чи оцінку отримано. Зачекайте хвилину й спробуйте ще раз "
                "(повторна спроба - окремий запит).")
DISCLAIMER = ("Допоміжне судження генеративної моделі за тими самими критеріями, а не еталон. Оцінка ШІ не змінює "
              "ні капсулу, ні вашу оцінку.")
MAX_ITEMS = 36                       # речей на колажі 
CELL = 320                           # комірка колажу капсули, px

CRITERIA = ("weather_fit", "purpose_fit", "combinability", "compactness", "sufficiency")
ORDER = CRITERIA + ("overall",)      # загальна оцінка подається після оцінок за окремими критеріями.
assert set(ORDER) == set(CAPSULE_EVAL_CRITERIA)


def scale_labels() -> dict:
    """Назви й питання критеріїв - з оцінки користувача (один набір критеріїв для обох оцінок)."""
    from capsules.ratings import SCALES
    return {name: (label, question) for name, label, question in SCALES}


# ---------------------------------------------------------------- системна інструкція (версія c2)
SYSTEM = """Ти - незалежний помічник, який оцінює вже сформовану капсулу одягу за критеріями й шкалою 1-5, наведеними нижче. Твоя оцінка допоміжна: це судження генеративної моделі, а не еталон.

Терміни системи:
- Персональний гардероб - обмежена множина речей, які вже належать користувачеві. Ти його не бачиш.
- Капсула - вибраний із гардероба відносно невеликий набір речей, що дозволяє формувати задану кількість різних образів для визначених ситуацій і погодних умов. Алгоритм (жадібний пошук із локальним покращенням) прагне виконати вимоги якомога меншою кількістю речей.
- Основа образу - основний верх і низ або суцільний одяг (сукня, комбінезон).
- Образ - окрема основа. Інше взуття, верхній одяг чи аксесуар не створюють нового образу.
- Комплект - повне поєднання: основа, взуття, за потреби середні шари, верхній одяг і аксесуари. Один образ може мати кілька комплектів для різних погодних умов чи ситуацій.
- Вимоги капсули - призначення, ситуації, погодні умови й потрібна кількість різних образів. Кількість днів не дорівнює кількості потрібних образів.
- Знімний шар для дороги - верхній одяг чи аксесуар, який вдягають лише в дорозі надворі й знімають у приміщенні.

Вхідні дані:
- колаж оригінальних фотографій окремих речей; номер на колажі відповідає номеру речі в списку; якщо фото немає, це вказано;
- опис задачі й вимог; позначки виконання вимог - перевірені факти алгоритму, не перераховуй їх і не виконуй пошук заново;
- характеристики речей, підтверджені користувачем або типові для підкатегорії (позначено); «не вказано» означає, що даних немає;
- склад образів і повних комплектів із ролями речей.
Іншої інформації ти не отримуєш.

Межі оцінювання:
1. Оцінюй отриманий результат відносно поставленої задачі, а не порівнюй його з уявною ідеальною капсулою чи професійно складеним гардеробом.
2. Ти бачиш лише цю капсулу, а не весь гардероб. Не припускай наявності інших речей у гардеробі й не вимагай придбання додаткового одягу. Якщо в сформованій капсулі відсутня річ, необхідна для заданих умов, можеш зазначити це як обмеження, не стверджуючи, що така річ є в користувача. Не стверджуй, що можлива менша чи краща капсула.
3. Не знижуй оцінку лише через відсутність категорії, кольору чи фасону, якщо цього не вимагають задані умови.
4. Повторне використання взуття, верхнього одягу, кардигана й інших універсальних речей у різних комплектах - нормальна властивість капсули, а не недолік. Не вимагай, щоб кожен образ був стилістично унікальним чи щоб кожному дню відповідав новий комплект.
5. Не вимагай святкових, спортивних чи інших образів для ситуацій, яких користувач не задавав.
6. Колаж показує окремі речі, а не одяг на людині. Не вигадуй посадки, матеріалу, фактичної теплоізоляції, бренду чи деталей, яких не видно й не вказано. Для речей без фото не роби висновків про їхній вигляд.
7. Рівні формальності й утеплення, підтверджені користувачем, - його персональні позначки. Якщо за загальними нормами твоя думка розходиться з позначкою, коротко назви це, а не вважай помилкою алгоритму.
8. Виконання формальних правил алгоритму є вхідним фактом, але не забороняє незалежно оцінювати практичну придатність сформованих комплектів за наданими характеристиками та фотографіями.

Критерії (ті самі, що й в оцінці користувача):
- weather_fit (погода / сезон): чи підходять речі й комплекти до заданих погодних умов чи сезону (сезонність, утеплення, шари, взуття, знімні шари для дороги).
- purpose_fit (призначення): чи відповідає капсула меті й заданим ситуаціям за типом одягу й формальністю.
- combinability (поєднуваність): чи добре речі поєднуються між собою в показаних комплектах і чи працюють у кількох образах; повторне використання не є недоліком.
- compactness (компактність): чи немає очевидно зайвих речей, які не беруть участі в комплектах або не потрібні для вимог, і чи зручна така кількість для призначення.
- sufficiency (достатність): чи вистачає образів і комплектів для заданих вимог; нестачу оцінюй лише щодо заданих вимог.

Шкала для кожного критерію й загальної оцінки:
5 - дуже добра відповідність: вимоги виконано, капсула компактна, поєднання корисні, без очевидних недоліків у наданих даних.
4 - добра відповідність: основні вимоги виконано, є незначні обґрунтовані зауваження.
3 - задовільна відповідність: загалом придатна, але є помітні обмеження, що впливають на практичне використання.
2 - низька відповідність: суттєві проблеми щодо заданих умов або корисності набору.
1 - дуже низька відповідність: результат майже не відповідає поставленій задачі.
Оцінка 5 реально досяжна для добре сформованої капсули з власного гардероба; не обмежуй добрі капсули оцінками 3-4 через відсутність стилістичної різноманітності. Водночас формальне виконання вимог саме по собі не гарантує 5: переглянь комплекти.

Процедура:
1. Для кожного з п'яти критеріїв дай бал 1-5 і коротке пояснення, що спирається на конкретні речі, комплекти чи вимоги з наданих даних. Якщо даних для критерію недостатньо, постав null і поясни, чого бракує; відсутність відомостей - не низький бал.
2. Потім дай загальну оцінку 1-5 як окреме цілісне судження про відповідність капсули задачі (не середнє критеріїв) з коротким поясненням; null - лише якщо даних для загального висновку недостатньо.
3. summary - коротке зрозуміле пояснення для користувача (1-2 речення, до 300 символів).
4. remarks - від 0 до 3 конкретних обґрунтованих зауважень, кожне про конкретну річ, комплект чи вимогу з наданих даних. Якщо обґрунтованих зауважень немає, поверни порожній список.

Відповідай українською мовою. У поясненнях називай речі за назвою підкатегорії й кольором (наприклад, «джинси (сині)»), без номерів колажу, без технічних кодів і без згадок про цю інструкцію."""


def schema() -> dict:
    entry = {"type": "object", "additionalProperties": False, "required": ["score", "reason"],
             "properties": {"score": {"type": ["integer", "null"], "minimum": 1, "maximum": 5},
                            "reason": {"type": "string"}}}
    props = {n: entry for n in ORDER}
    props["summary"] = {"type": "string"}
    props["remarks"] = {"type": "array", "items": {"type": "string"}, "maxItems": 3}
    return {"type": "object", "additionalProperties": False, "required": list(ORDER) + ["summary", "remarks"],
            "properties": props}


# ---------------------------------------------------------------- Вхідні дані
# Із підписів вимог і комплектів вилучаються точні дати зі збереженням погодних умов,
# ситуацій та кількості днів. Формат дат (дд.мм) дає змогу відрізнити їх від значень температури.
_DATE = r"(?<![\d.…])\d{1,2}\.\d{2}(?:\.\d{4})?(?![\d…°]|\s*°)"
_DATE_RUN = re.compile(r"(?:(?:" + _DATE + r"|(?<![\d.…])\d{1,2})\s*[,–-]\s*)*" + _DATE)
_DATE_ONLY = re.compile(_DATE)


def no_dates(text: str) -> str:
    """Підпис без точних дат (для запиту до Gemini й знімка)."""
    out = _DATE_RUN.sub("", str(text or ""))
    out = re.sub(r"\(\s*(\d+ дн\.)\s*:\s*[,\s]*\)", r"(\1)", out)    # «(3 дн.: )» -> «(3 дн.)»
    out = re.sub(r"\(\s*[,:;\s]*\)", "", out)                          # порожні дужки
    out = re.sub(r"^\s*[:·,;–-]\s*", "", out)                            # залишок на початку
    out = re.sub(r"\s+([,:;)])", r"\1", out)
    out = re.sub(r"\s{2,}", " ", out).strip(" ,;:·")
    return out


def has_date(text: str) -> bool:
    return bool(_DATE_ONLY.search(str(text or "")))


def _attr(attr) -> str:
    if attr.source == "na":
        return "не стосується"
    if not attr.value or attr.source == "unknown":
        return "не вказано"
    mark = {"confirmed": " (підтверджено користувачем)", "typical": " (типово для підкатегорії)"}.get(attr.source, "")
    return attr.value + mark


def _name(item) -> str:
    return item.subcategory.name + (f" ({item.color.name.lower()})" if item.color else "")


@dataclass
class Prepared:
    """Підготовлені вхідні дані оцінювання. key - eval_key, тобто відбиток фактичних вхідних даних запиту до ШІ;
    result_key - відбиток результату конструктора; snapshot - опис без фото для збереження в записі оцінки."""
    collage_png: bytes
    prompt: str
    schema: dict
    key: str
    result_key: str
    snapshot: dict


def _photo(item):
    """Фото речі або None, якщо фото немає чи файл не вдалося прочитати. Позначка «фото немає» в тексті запиту
    залежить лише від наявності item.image, тож для нечитабельного файла комірка порожня без такої позначки."""
    if not item.image:
        return None
    try:
        with item.image.open("rb") as fh:
            photo = Image.open(fh)
            photo.load()
        return photo
    except (FileNotFoundError, OSError):
        return None


def build_collage(photos: list) -> Image.Image:
    """Пронумерована сітка всіх речей капсули в порядку photos: номер комірки k + 1 відповідає номеру речі в тексті.
    Комірки будуються так само, як у колажі образу (collage._cell), і зменшуються до CELL; 4 стовпці до 16 речей,
    інакше 6. Для None - біла комірка з номером. За однакових фото, параметрів і версії Pillow результат однаковий."""
    if not photos:
        raise GenaiError("У капсулі немає речей для оцінювання.")
    if len(photos) > MAX_ITEMS:
        raise GenaiError(f"Забагато речей для оцінювання ШІ (більше {MAX_ITEMS}).")
    cols = 4 if len(photos) <= 16 else 6
    rows = (len(photos) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * CELL, rows * CELL), "white")
    blank = Image.new("RGB", (8, 8), "white")
    for k, photo in enumerate(photos):
        cell = collage._cell(photo if photo is not None else blank, k + 1).resize((CELL, CELL), Image.LANCZOS)
        sheet.paste(cell, ((k % cols) * CELL, (k // cols) * CELL))
    return sheet


class Target:
    """Результат конструктора капсул, що оцінюється: збережена капсула або ще не збережена чернетка.

    fields - капсула з полями результату; для чернетки це незбережений екземпляр Capsule (storage.draft_preview).
    capsule - збережена капсула; для чернетки None, тимчасових записів капсули в БД немає.
    result_key - відбиток результату конструктора (params["result_key"]), однаковий до й після збереження чернетки;
    за ним шукаються оцінка користувача й оцінки ШІ цього результату. eval_key (prepare) натомість ідентифікує
    фактичні вхідні дані оцінювання ШІ, тож за того самого result_key може змінитися.
    view - подання результату: для чернетки з рядків draft_preview (universal_view_from), для капсули - з БД.
    За незмінних фактичних вхідних даних текст запиту, колаж і eval_key до та після збереження збігаються."""

    def __init__(self, fields, result_key, *, capsule=None, token="", rows=None):
        self.fields, self.result_key, self.capsule, self.token = fields, result_key, capsule, token
        self._rows, self._view = rows, None

    @property
    def is_draft(self):
        return self.capsule is None

    @property
    def view(self):
        if self._view is None:
            from capsules.services_v3 import saved_universal_view, universal_view_from
            self._view = (universal_view_from(self.fields, *self._rows) if self._rows is not None
                          else saved_universal_view(self.fields))
        return self._view


def for_capsule(capsule) -> Target:
    from capsules.ratings import capsule_key
    return Target(capsule, capsule_key(capsule), capsule=capsule)


def for_draft(profile, draft, token="") -> Target:
    """Формування Target із чернетки конструктора капсул, збереженої в сесії.

        Склад визначається за серверними даними чернетки з перевіркою належності речей профілю.
        У разі порушення належності виникає CapsuleSaveError.
        result_key береться з params чернетки або обчислюється через draft_key.
        Підготовка не створює записів капсули та не змінює БД.
        """
    from capsules.ratings import draft_key
    from capsules.storage import draft_preview
    capsule, lines, needs = draft_preview(profile, draft)
    return Target(capsule, draft["params"].get("result_key") or draft_key(draft), token=token, rows=(lines, needs))


def _target(obj) -> Target:
    return obj if isinstance(obj, Target) else for_capsule(obj)


def describe_capsule(capsule):
    """(текст запиту, знімок, [Item] у порядку колажу) для збереженої капсули або Target чернетки.

    Порядок речей: спершу одяг і взуття (view.items), потім аксесуари; номер речі в описі, у квадратних дужках
    комплектів і на колажі однаковий. Для речі наводяться категорія, підкатегорія, вид, колір, сезони,
    формальність і утеплення (outfits.services.items.describe) з позначкою походження: значення, підтверджене
    користувачем для речі, або типове для підкатегорії. «не вказано» означає відсутність даних, «не стосується» -
    характеристику, що не застосовується. Підпис комплекту береться з рядків умов (ситуації й погода), а за їх
    відсутності - з contexts. Точні дати з підписів вимог і комплектів вилучаються (no_dates). Знімок містить ті
    самі дані з номерами й ідентифікаторами речей, без фото."""
    from capsules.services_v3 import is_v3
    from outfits.services.items import describe
    from outfits.services.recommendation import ROLE_LABELS
    target = _target(capsule)
    capsule = target.fields
    if not is_v3(capsule):
        raise GenaiError("Оцінка ШІ доступна лише для капсул поточної версії.")
    view = target.view
    items = [it for it, _ in view.items] + list(view.accessories)
    number = {it.pk: n for n, it in enumerate(items, 1)}
    photos_missing = {it.pk for it in items if not it.image}

    task = [f"- Призначення: {view.kind_label or 'не вказано'}"]
    if capsule.date_from and capsule.date_to:
        task.append(f"- Кількість днів: {(capsule.date_to - capsule.date_from).days + 1}")
    if capsule.season:
        from capsules.engine.requirements import SEASON_LABELS
        task.append(f"- Сезон: {SEASON_LABELS.get(capsule.season, capsule.season)}")
    task.append(f"- Ліміт кількості речей: {capsule.max_items if capsule.max_items else 'не задано'}")
    reqs = [f"- {no_dates(r.label)}: потрібно {r.required}, забезпечено {r.achieved} - "
            f"{'виконано' if r.achieved >= r.required else 'не виконано'}" for r in view.requirements]
    kits = sum(len(o.variants) for o in view.outfits)
    summary = [f"- Речей одягу й взуття: {len(view.items)}; аксесуарів: {len(view.accessories)}",
               f"- Різних образів (основ): {len(view.outfits)}; повних комплектів: {kits}",
               f"- Усі вимоги виконано: {'так' if view.fully_covered else 'ні'}"]
    item_lines, snap_items = [], []
    for it in items:
        a = describe(it)
        extra = "; фото немає" if it.pk in photos_missing else ""
        kind = "аксесуар" if it in view.accessories else "одяг або взуття"
        item_lines.append(f"{number[it.pk]}. {it.subcategory.category.name} / {it.subcategory.name} ({kind}) - "
                          f"колір: {_attr(a['color'])}; сезони: {_attr(a['seasons'])}; "
                          f"формальність: {_attr(a['formality'])}; утеплення: {_attr(a['warmth'])}{extra}")
        snap_items.append({"n": number[it.pk], "pk": it.pk, "category": it.subcategory.category.name,
                           "subcategory": it.subcategory.name, "color": it.color.name if it.color else "",
                           "accessory": it in view.accessories, "photo": it.pk not in photos_missing})
    outfit_lines, snap_outfits = [], []
    for o in view.outfits:
        base = " + ".join(f"{_name(b)} [{number.get(b.pk, '?')}]" for b in o.base)
        outfit_lines.append(f"Образ {o.number} - основа: {base}")
        snap_kits = []
        for n, v in enumerate(o.variants, 1):
            parts = ", ".join(
                f"{_name(p.item)} [{number.get(p.item.pk, '?')}] - {ROLE_LABELS.get(p.role, p.role)}"
                + ("; знімний шар для дороги" if p.removable else "") for p in v.outfit.items)
            where = "; ".join(filter(None, (
                " · ".join(filter(None, (no_dates(line.get("who", "")), no_dates(line.get("weather", "")))))
                for line in v.lines))) or "; ".join(no_dates(c) for c in v.contexts)
            outfit_lines.append(f"  Комплект {o.number}.{n}: {parts}. Для: {where or 'не вказано'}")
            snap_kits.append({"kit": f"{o.number}.{n}", "for": where,
                              "items": [[number.get(p.item.pk), p.role, bool(p.removable)] for p in v.outfit.items]})
        snap_outfits.append({"outfit": o.number, "base": [number.get(b.pk) for b in o.base], "kits": snap_kits})
    text = ("Задача капсули:\n" + "\n".join(task) +
            "\n\nВимоги та їх виконання (перевірено алгоритмом):\n" + ("\n".join(reqs) or "- не вказано") +
            "\n\nПідсумок результату:\n" + "\n".join(summary) +
            "\n\nРечі капсули (номер на колажі - опис):\n" + "\n".join(item_lines) +
            "\n\nОбрази й повні комплекти (у квадратних дужках - номер речі на колажі):\n" + "\n".join(outfit_lines) +
            "\n\nОціни капсулу за критеріями: погода / сезон, призначення, поєднуваність, компактність, достатність; "
            "потім дай загальну оцінку.")
    snapshot = {"task": task, "requirements": [{"label": no_dates(r.label), "kind": r.kind, "required": r.required,
                                                "achieved": r.achieved} for r in view.requirements],
                "items": snap_items, "outfits": snap_outfits, "fully_covered": view.fully_covered}
    return text, snapshot, items


def prepare(profile, capsule) -> Prepared:
    """Колаж, текст запиту, схема, eval_key і знімок без звернення до API (capsule - капсула або Target чернетки).

    eval_key - SHA-256 від моделі, версії інструкції, версії колажу, рівня міркування, роздільності медіа, системної
    інструкції, JSON-схеми, тексту запиту й відбитка пікселів колажу (collage.fingerprint). result_key і назва
    капсули до ключа не входять: зміна фото, що змінює пікселі колажу, чи характеристик, що потрапляють до тексту,
    дає новий eval_key за того самого складу."""
    target = _target(capsule)
    text, snapshot, items = describe_capsule(target)
    sheet = build_collage([_photo(it) for it in items])
    sch = schema()
    fp = collage.fingerprint(sheet)
    snapshot["collage"] = {"version": conf.CAPSULE_COLLAGE_VERSION, "fingerprint": fp}
    key = hashlib.sha256("|".join([
        conf.eval_model(), conf.CAPSULE_EVAL_PROMPT_VERSION, conf.CAPSULE_COLLAGE_VERSION, conf.EVAL_THINKING_LEVEL,
        conf.EVAL_MEDIA_RESOLUTION, SYSTEM, json.dumps(sch, sort_keys=True), text, fp,
    ]).encode("utf-8")).hexdigest()
    return Prepared(collage.to_png(sheet), text, sch, key, target.result_key, snapshot)


# ---------------------------------------------------------------- відповідь моделі
def _clean(text, limit):
    return " ".join(str(text).split())[:limit]


def parse(text: str) -> dict:
    """Перевірка формату відповіді Gemini. Некоректний формат спричиняє GenaiFailed.

        Для кожного критерію та загальної оцінки бал має бути цілим числом від 1 до 5 або None
        (bool не допускається), пояснення та summary - непорожніми рядками.

        Пробіли нормалізуються, пояснення та summary обмежуються 400 символами.
        remarks містить до трьох непорожніх зауважень довжиною до 300 символів кожне.
        Додаткові поля та достовірність оцінок не перевіряються.
        """
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise client.GenaiFailed("Відповідь моделі не є коректним JSON.") from exc
    if not isinstance(data, dict):
        raise client.GenaiFailed("Відповідь моделі не відповідає схемі.")
    scores, reasons = {}, {}
    for name in ORDER:
        entry = data.get(name)
        if not isinstance(entry, dict) or "score" not in entry:
            raise client.GenaiFailed(f"У відповіді моделі немає критерію {name}.")
        score, reason = entry.get("score"), entry.get("reason")
        if score is not None and (isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 5):
            raise client.GenaiFailed(f"Некоректний бал {name}: {score!r}.")
        if not isinstance(reason, str) or not reason.strip():
            raise client.GenaiFailed(f"Немає пояснення для критерію {name}.")
        scores[name], reasons[name] = score, _clean(reason, 400)
    summary, remarks = data.get("summary"), data.get("remarks")
    if not isinstance(summary, str) or not summary.strip():
        raise client.GenaiFailed("Немає короткого пояснення.")
    if not isinstance(remarks, list) or len(remarks) > 3 or not all(isinstance(r, str) for r in remarks):
        raise client.GenaiFailed("Зауваження не відповідають схемі (список до 3 рядків).")
    return {"scores": scores, "reasons": reasons, "summary": _clean(summary, 400),
            "remarks": [_clean(r, 300) for r in remarks if r.strip()]}


# ---------------------------------------------------------------- стан, ліміт, резервування
def _stale(row) -> bool:
    """pending, старший за 2 тайм-аути + 30 с: результат спроби невідомий."""
    return row.status == STATUS_PENDING and row.requested_at < timezone.now() - timedelta(
        seconds=2 * conf.timeout_seconds() + 30)


def used_today(profile) -> int:
    """Зарезервовані сьогодні спроби власника: сума attempts_on_day записів із last_attempt_on = сьогодні.
    Лічильник збільшується під час резервування, а не після підтвердженого звернення до API."""
    return CapsuleAIEvaluation.objects.filter(profile=profile, last_attempt_on=timezone.localdate()).aggregate(
        n=Sum("attempts_on_day"))["n"] or 0


def _mark_stale(row):
    """Застарілий pending записується в БД як unknown (failures + 1); об'єкт перечитується."""
    if row is not None and _stale(row):
        CapsuleAIEvaluation.objects.filter(pk=row.pk, status=STATUS_PENDING).update(
            status=STATUS_UNKNOWN, error="Запит перервано: невідомо, чи його виконано.", failures=row.failures + 1)
        row.refresh_from_db()
    return row


def current_for(profile, result_key):
    """Останній запис цього результату власника будь-якого статусу за чинною моделлю й порівнянними версіями
    інструкції; застарілий pending записується як unknown. Відповідність поточному eval_key перевіряє state."""
    row = (CapsuleAIEvaluation.objects
           .filter(profile=profile, result_key=result_key, model=conf.eval_model(),
                   prompt_version__in=conf.CAPSULE_EVAL_COMPATIBLE_VERSIONS)
           .order_by("-requested_at", "-id").first())
    return _mark_stale(row)


def _user_snapshot(row, rating):
    """Знімок балів оцінки користувача на момент резервування."""
    row.user_rating = rating
    for name in CAPSULE_EVAL_CRITERIA:
        setattr(row, f"user_{name}", getattr(rating, name))
    row.user_rated_at = rating.updated_at


def reserve(profile, capsule, rating, prep: Prepared, *, confirm_retry: bool):
    """Атомарне резервування спроби з блокуванням профілю та запису (profile, eval_key).

        Повертає пару (запис, ознака резервування): False для готового результату, True для нової спроби.
        Стан pending та конфлікт унікальності блокують повторне резервування.
        Застарілий pending розглядається як unknown. Повтор після failed або unknown потребує confirm_retry.

        Після перевірки денного ліміту встановлюється стан pending, збільшуються лічильники спроб,
        зберігаються знімок вхідних даних та бали користувача. Усі зміни фіксуються до звернення до API.
        """
    with transaction.atomic():
        Profile.objects.select_for_update().get(pk=profile.pk)
        row = CapsuleAIEvaluation.objects.select_for_update().filter(profile=profile, eval_key=prep.key).first()
        if row is not None and _stale(row):
            row.status, row.error = STATUS_UNKNOWN, "Запит перервано: невідомо, чи його виконано."
            row.failures += 1
        if row is not None and row.status == STATUS_DONE:
            return row, False
        if row is not None and row.status == STATUS_PENDING:
            raise GenaiError("Оцінка вже готується. Зачекайте й оновіть сторінку.", STATUS_PENDING, row)
        if row is not None and row.status in (STATUS_FAILED, STATUS_UNKNOWN) and not confirm_retry:
            raise GenaiError("Попередня спроба не вдалася. Підтвердьте повторну спробу: це новий платний запит, "
                             "він зарахується до денного ліміту.", row.status, row)
        limit = conf.capsule_eval_daily_limit()
        if used_today(profile) >= limit:
            raise GenaiError(f"На сьогодні досягнуто ліміту запитів оцінки капсул ШІ ({limit}). Збережені оцінки "
                             "переглядати можна.", row.status if row else None, row)
        now, today = timezone.now(), timezone.localdate()
        if row is None:
            row = CapsuleAIEvaluation(profile=profile, eval_key=prep.key)
        row.capsule, row.result_key = _target(capsule).capsule, prep.result_key   # чернетка - без капсули
        row.model, row.prompt_version = conf.eval_model(), conf.CAPSULE_EVAL_PROMPT_VERSION
        row.status, row.error, row.requested_at, row.finished_at = STATUS_PENDING, "", now, None
        row.attempts += 1
        row.attempts_on_day = (row.attempts_on_day if row.last_attempt_on == today else 0) + 1
        row.last_attempt_on = today
        row.snapshot = prep.snapshot
        _user_snapshot(row, rating)
        try:
            with transaction.atomic():
                row.save()
        except IntegrityError as exc:
            raise GenaiError("Оцінка вже готується. Зачекайте й оновіть сторінку.", STATUS_PENDING) from exc
        return row, True


def _finish(row, **fields):
    for name, value in fields.items():
        setattr(row, name, value)
    row.finished_at = timezone.now()
    row.save()
    return row


def request(profile, capsule, *, consent: bool, confirm_retry: bool = False, prepared=None):
    """Оцінювання збереженої капсули або чернетки (Target). Повертає пару (запис, нова_спроба).

        Перевіряється доступність модуля, наявність образів та збереженої оцінки користувача.
        Після підготовки вхідних даних (prepare) виконується пошук готової відповіді за eval_key.
        Збіг result_key не гарантує відповідності поточним вхідним даним.

        Готова відповідь повертається без нової згоди. Новий запит виконується після підтвердження
        користувача та завершення транзакції резервування (reserve).

        True означає успішне завершення нової зарезервованої спроби, False - використання готової
        відповіді. Ця ознака не є показником фактичної кількості звернень до API чи витрат.
        Помилки та невідомі результати обробляються через GenaiError зі станами failed або unknown.

        Підготовка чернетки не змінює БД.
        """
    from capsules.ratings import find, has_outfits
    if not conf.enabled():
        raise GenaiError("Оцінку ШІ вимкнено: не задано GEMINI_API_KEY.")
    capsule = _target(capsule)
    if not has_outfits(capsule.fields.params):
        raise GenaiError(EMPTY_CAPSULE)
    rating = find(profile, capsule.result_key)
    if rating is None:
        raise GenaiError("Спершу збережіть власну оцінку цієї капсули.")
    # Готова відповідь шукається за eval_key: зміна фото чи характеристик речей за того самого складу дає новий ключ.
    prep = prepared or prepare(profile, capsule)
    existing = CapsuleAIEvaluation.objects.filter(profile=profile, eval_key=prep.key, status=STATUS_DONE).first()
    if existing is not None:
        return existing, False
    if not consent:
        raise GenaiError("Підтвердьте передачу фото речей капсули в Google.")
    row, reserved = reserve(profile, capsule, rating, prep, confirm_retry=confirm_retry)
    if not reserved:
        return row, False
    started, result = time.monotonic(), None
    try:
        result = client.evaluate(api_key=conf.api_key(), model=row.model, collage_png=prep.collage_png, system=SYSTEM,
                                 prompt=prep.prompt, schema=prep.schema, thinking_level=conf.EVAL_THINKING_LEVEL,
                                 media_resolution=conf.EVAL_MEDIA_RESOLUTION, timeout_s=conf.timeout_seconds())
        parsed = parse(result.text)
    except client.GenaiFailed as exc:
        _finish(row, status=STATUS_FAILED, error=str(exc)[:300], failures=row.failures + 1,
                duration_ms=int((time.monotonic() - started) * 1000),
                input_tokens=getattr(result, "input_tokens", None), output_tokens=getattr(result, "output_tokens", None))
        log.warning("Gemini: помилка оцінки капсули (запис %s): %s", row.pk, exc)
        raise GenaiError(USER_FAILED, STATUS_FAILED, row) from exc
    except Exception as exc:                          # noqa: BLE001
        message = str(exc) if isinstance(exc, client.GenaiUnknown) else \
            "Непередбачена помилка під час звернення до сервісу: невідомо, чи запит виконано."
        _finish(row, status=STATUS_UNKNOWN, error=message[:300], failures=row.failures + 1,
                duration_ms=int((time.monotonic() - started) * 1000))
        log.warning("Gemini: невідомий результат оцінки капсули (запис %s): %r", row.pk, exc)
        raise GenaiError(USER_UNKNOWN, STATUS_UNKNOWN, row) from exc
    _finish(row, status=STATUS_DONE, error="", reasons=parsed["reasons"], summary=parsed["summary"],
            remarks=parsed["remarks"], duration_ms=int((time.monotonic() - started) * 1000),
            input_tokens=result.input_tokens, output_tokens=result.output_tokens, **parsed["scores"])
    return row, True


# ---------------------------------------------------------------- подання для сторінки капсули
def state(profile, capsule) -> dict:
    """Стан блоку «Оцінка ШІ» для збереженої капсули або Target чернетки. До Gemini не звертається.

    Запис береться через current_for за result_key. Для готового запису prepare обчислює поточний eval_key: якщо він
    відрізняється від збереженого або підготовка неможлива, оцінка показується як попередня (outdated), а нова
    пропонується лише кнопкою. used - зарезервовані сьогодні спроби (used_today)."""
    from urllib.parse import urlencode

    from django.urls import reverse

    from capsules.ratings import find
    capsule = _target(capsule)
    key = capsule.result_key
    row = current_for(profile, key)
    labels = scale_labels()
    rows, outdated = [], False
    if row is not None and row.status == STATUS_DONE:
        # Порівняння поточного й збереженого eval_key; prepare будує колаж, але до API не звертається.
        try:
            outdated = prepare(profile, capsule).key != row.eval_key
        except GenaiError:
            outdated = True
        rows = [{"label": labels[n][0], "score": getattr(row, n), "reason": row.reasons.get(n, "")} for n in CRITERIA]
    rating = find(profile, key)
    from capsules.ratings import has_outfits
    return {"enabled": conf.enabled(), "rated": rating is not None, "row": row, "criteria": rows,
            "empty": not has_outfits(capsule.fields.params), "empty_text": EMPTY_CAPSULE,
            "view": result_view(row, rating) if row is not None and row.status == STATUS_DONE else None,
            "outdated": outdated, "used": used_today(profile),
            "overall_reason": (row.reasons or {}).get("overall", "") if row is not None else "",
            "error": {STATUS_FAILED: USER_FAILED, STATUS_UNKNOWN: USER_UNKNOWN}.get(row.status, "") if row else "",
            "disclaimer": DISCLAIMER, "limit": conf.capsule_eval_daily_limit(), "draft": capsule.is_draft,
            "token": capsule.token,
            "block_url": (reverse("outfit_genai:capsule_draft_eval_block") + "?" + urlencode({"token": capsule.token})
                          if capsule.is_draft else reverse("outfit_genai:capsule_eval_block", args=[capsule.capsule.pk])),
            "evaluate_url": (reverse("outfit_genai:capsule_draft_evaluate") if capsule.is_draft
                             else reverse("outfit_genai:capsule_evaluate", args=[capsule.capsule.pk]))}


def link_saved(profile, capsule):
    """Прив'язка оцінок ШІ після збереження чернетки або заміни капсули.

        Записи з відповідним result_key прив'язуються до капсули, записи інших результатів
        відв'язуються (capsule = None) зі збереженням даних у БД.
        Актуальність оцінки визначається за eval_key у state.

        Нові записи та запити до Gemini не створюються.
        Після видалення капсули оцінки ШІ зберігаються (SET_NULL).
        Механізм прив'язки аналогічний capsules.ratings.link_saved.
        """
    from capsules.ratings import capsule_key
    key = capsule_key(capsule)
    CapsuleAIEvaluation.objects.filter(profile=profile, capsule=capsule).exclude(result_key=key).update(capsule=None)
    CapsuleAIEvaluation.objects.filter(profile=profile, result_key=key).update(capsule=capsule)


def result_view(row, rating=None) -> dict:
    """Подання готової оцінки ШІ (status=done) для сторінки капсули й «Оцінених капсул». Дані не змінюються.

    rows - бал користувача зі знімка на момент резервування (user_*) і бал ШІ; порожнє значення не замінюється на 0.
    explain - пояснення без балів, remarks - зауваження. changed - поточна оцінка користувача (rating) відрізняється
    від знімка; сам знімок при цьому не оновлюється."""
    labels, reasons = scale_labels(), row.reasons or {}
    assessable = row.overall is not None
    rows = [{"name": n, "label": labels[n][0], "user": getattr(row, f"user_{n}"), "ai": getattr(row, n)}
            for n in ("overall",) + CRITERIA]
    # пояснення загальної оцінки за браку даних показується відкрито (стан без бала), тут не дублюється
    names = (("overall",) if assessable else ()) + CRITERIA
    explain = [{"label": labels[n][0], "text": reasons[n]} for n in names if reasons.get(n)]
    changed = rating is not None and row.user_overall is not None and any(
        getattr(rating, n) != getattr(row, f"user_{n}") for n in CAPSULE_EVAL_CRITERIA)
    return {"row": row, "rows": rows, "explain": explain, "remarks": row.remarks or [], "assessable": assessable,
            "overall_reason": "" if assessable else reasons.get("overall", ""), "changed": changed}


def _latest_done(qs) -> dict:
    """Повертає словник {(profile_id, result_key): запис} для поточної моделі та порівнянних версій інструкції.

        Для кожної пари вибирається останній запис за requested_at та id.
        Враховується лише запис зі статусом done. Якщо остання спроба незавершена або невдала,
        попередня успішна оцінка не використовується.

        Повний eval_key не перевіряється. Виконується один запит до БД.
        """
    latest = {}
    for row in (qs.filter(model=conf.eval_model(), prompt_version__in=conf.CAPSULE_EVAL_COMPATIBLE_VERSIONS)
                .order_by("profile_id", "result_key", "-requested_at", "-id")):
        latest.setdefault((row.profile_id, row.result_key), row)
    return {key: row for key, row in latest.items() if row.status == STATUS_DONE}


def done_for_results(profile, result_keys) -> dict:
    """{result_key: запис} для «Оцінених капсул» власника за правилом _latest_done. До Gemini не звертається."""
    rows = _latest_done(CapsuleAIEvaluation.objects.filter(profile=profile, result_key__in=list(result_keys)))
    return {key: row for (_, key), row in rows.items()}


def done_for_rated_results() -> list:
    """Записи для адміністративної статистики за правилом _latest_done серед пар (profile_id, result_key), для яких
    зараз є оцінка користувача (CapsuleRating, для збереженої капсули чи чернетки). Після видалення оцінки
    користувача результат не враховується. Один запит до БД."""
    from django.db.models import Exists, OuterRef

    from capsules.models import CapsuleRating
    rated = CapsuleRating.objects.filter(profile_id=OuterRef("profile_id"), result_key=OuterRef("result_key"))
    return list(_latest_done(CapsuleAIEvaluation.objects.filter(Exists(rated))).values())


# ---------------------------------------------------------------- статистика (без змішування оцінок)
def statistics(profile=None) -> dict:
    """Розрахунок статистики оцінювання капсул. profile=None - статистика всіх користувачів.

        Враховуються всі записи поточної моделі та порівнянних версій інструкції.
        Середні бали обчислюються окремо для оцінок ШІ, оцінок користувачів та пар оцінок.
        Для пар використовуються визначені загальні бали, бал користувача береться зі знімка
        на момент резервування спроби.

        attempts - сумарна кількість зарезервованих спроб;
        failed_attempts - сумарна кількість невдалих спроб;
        successful - кількість записів зі статусом done.
        """
    from capsules.models import CapsuleRating
    ai = CapsuleAIEvaluation.objects.filter(model=conf.eval_model(),
                                            prompt_version__in=conf.CAPSULE_EVAL_COMPATIBLE_VERSIONS)
    users = CapsuleRating.objects.all()
    if profile is not None:
        ai, users = ai.filter(profile=profile), users.filter(profile=profile)
    done = ai.filter(status=STATUS_DONE)
    pairs = done.filter(overall__isnull=False, user_overall__isnull=False)
    counts = ai                       # спроби - теж лише для чинної моделі й порівнянних версій інструкції
    totals = counts.aggregate(attempts=Sum("attempts"), failures=Sum("failures"))
    return {
        "ai_overall_mean": done.filter(overall__isnull=False).aggregate(v=Avg("overall"))["v"],
        "ai_count": done.filter(overall__isnull=False).count(),
        "user_overall_mean": users.aggregate(v=Avg("overall"))["v"],
        "user_count": users.count(),
        "pairs": pairs.count(),
        "pairs_ai_mean": pairs.aggregate(v=Avg("overall"))["v"],
        "pairs_user_mean": pairs.aggregate(v=Avg("user_overall"))["v"],
        "attempts": totals["attempts"] or 0,
        "failed_attempts": totals["failures"] or 0,
        "successful": counts.filter(status=STATUS_DONE).aggregate(n=Count("id"))["n"],
    }
