"""Генеративна візуалізація комплектів збереженої капсули та формування їхнього колажу.

Перелік і склад комплектів визначаються на сервері за збереженою капсулою.
Браузер передає лише номери вибраних комплектів. Доступ до капсули перевіряється у views.

Генерація виконується через services.generate зі спільним для образів і капсул механізмом
кешування та денним лімітом спроб. За збігу ключа використовується готове зображення.

Колаж вибраних комплектів формується локально засобами Pillow без звернення до Gemini.
У CapsuleVisualization зберігаються колаж, вибрані панелі та знімок підписів,
а окремі згенеровані зображення залишаються в GeneratedOutfitImage.
"""
from __future__ import annotations

import hashlib
import io
import json
import uuid
from dataclasses import dataclass, field

from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, ImageDraw

from . import collage, conf, services
from .models import STATUS_DONE, CapsuleVisualization

COLLAGE_MAX = 10           # комплектів в одному колажі 
ROW_MAX = 5                # до 5 панелей - один ряд, більше - два ряди
LAYOUT_VERSION = "rows-v1"
PANEL_H = 768              # висота зображення панелі в колажі
LABEL_H = 64               # смуга підпису під зображенням, px
GAP = 16                   # проміжки між панелями й від країв, px


class CapsuleVizError(Exception):
    """Повідомлення для користувача."""


@dataclass
class Kit:
    """Комплект капсули: варіант основного образу (основи) з речами для певних умов. Образ може мати кілька
    комплектів; tag «образ.комплект» (outfit_no.kit_no) - підпис для користувача, id - наскрізний номер."""
    id: int                  # номер комплекту в капсулі (1..n) у порядку показу на сторінці
    outfit_no: int           # номер основного образу
    kit_no: int              # номер комплекту в межах образу
    base: str                # «Сорочка (коричневий) + Джинси (чорний)»
    label: str               # ситуації й погода комплекту
    parts: list = field(default_factory=list)       # [(Item, роль, знімний)]

    @property
    def tag(self) -> str:
        return f"{self.outfit_no}.{self.kit_no}"

    def payload(self, profile) -> dict:
        """Ті самі пари (річ, роль), що й у підписаних даних картки образу (outfits.ratings.card_payload)."""
        return {"u": profile.pk, "items": [[item.pk, role] for item, role, _ in self.parts]}


def _item_name(item):
    return item.subcategory.name + (f" ({item.color.name.lower()})" if item.color else "")


def capsule_kits(capsule) -> list[Kit]:
    """Комплекти збереженої капсули поточного формату (version = 3) у порядку показу; інша капсула - помилка."""
    from capsules.services_v3 import is_v3, saved_universal_view
    if not is_v3(capsule):
        raise CapsuleVizError("ШІ-візуалізація доступна лише для капсул поточної версії.")
    view = saved_universal_view(capsule)
    kits = []
    for o in view.outfits:
        base = " + ".join(_item_name(it) for it in o.base)
        for n, v in enumerate(o.variants, 1):
            label = "; ".join(line["who"] + (f" · {line['weather']}" if line.get("weather") else "")
                              for line in v.lines) or "; ".join(v.contexts)
            kits.append(Kit(len(kits) + 1, o.number, n, base, label,
                            [(p.item, p.role, bool(p.removable)) for p in v.outfit.items]))
    return kits


def content_key(kits) -> str:
    """Формування відбитка капсули для визначення актуальності колажу.

        Враховуються номери та порядок образів і комплектів, ідентифікатори речей та їхні ролі.
        Зміни погодних умов, ситуацій, підписів, знімності шарів і фотографій не впливають на відбиток.
        Підписи панелей зберігаються на момент формування колажу.

        Відбиток капсули не є ключем кешування окремого ШІ-зображення (services.prepare).
        """
    data = [[k.outfit_no, k.kit_no, sorted([item.pk, role] for item, role, _ in k.parts)] for k in kits]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode("utf-8")).hexdigest()


def _kit(kits, kit_id) -> Kit:
    try:
        kit_id = int(kit_id)
    except (TypeError, ValueError):
        raise CapsuleVizError("Комплект не знайдено.")
    for k in kits:
        if k.id == kit_id:
            return k
    raise CapsuleVizError("Комплект не знайдено.")


def kit_state(profile, kit):
    """(prepared або None, запис або None, повідомлення): підготовка комплекту й пошук збереженого зображення.
    До Gemini не звертається; неможлива підготовка (немає речі чи фото) - лише повідомлення."""
    try:
        prep = services.prepare(profile, kit.payload(profile))
    except services.GenaiError as exc:
        return None, None, str(exc)
    return prep, services.lookup(profile, prep), ""


def state(profile, capsule) -> dict:
    """Стан для вікна й перегляду без звернень до Gemini: комплекти зі станом (unavailable, none або стан запису),
    готові зображення, денний ліміт (used - зарезервовані спроби за сьогодні) і наявний колаж з ознакою stale."""
    from django.urls import reverse
    kits = capsule_kits(capsule)
    out = []
    for k in kits:
        _, row, problem = kit_state(profile, k)
        status = "unavailable" if problem else (row.status if row else "none")
        if status == STATUS_DONE and not (row and row.image):
            status = "none"
        out.append({
            "id": k.id, "tag": k.tag, "outfit": k.outfit_no, "kit": k.kit_no, "base": k.base, "label": k.label,
            "status": status, "problem": problem or services.user_error(row),
            "image_url": reverse("outfit_genai:image", args=[row.pk]) if status == STATUS_DONE else "",
            "items": [{"name": item.subcategory.name, "color": item.color.name if item.color else "",
                       "role": role, "removable": removable} for item, role, removable in k.parts],
        })
    used, limit = services.used_today(profile), conf.daily_limit()
    viz = CapsuleVisualization.objects.filter(capsule=capsule, profile=profile).first()
    collage_info = None
    if viz is not None and viz.collage:
        collage_info = {"url": reverse("outfit_genai:capsule_collage_file", args=[capsule.pk]),
                        "selection": viz.selection, "panels": viz.panels,
                        "stale": viz.content_key != content_key(kits),
                        "updated_at": viz.updated_at.isoformat()}
    return {"kits": out, "used": used, "limit": limit, "remaining": max(0, limit - used), "model": conf.model(),
            "collage": collage_info, "collage_max": COLLAGE_MAX}


def generate_kit(profile, capsule, kit_id, *, consent: bool, confirm_retry: bool = False):
    """Одне зображення комплекту через services.generate зі складом, узятим із капсули на сервері.
    Повертає (запис, згенеровано_зараз)."""
    kit = _kit(capsule_kits(capsule), kit_id)
    return services.generate(profile, kit.payload(profile), consent=consent, confirm_retry=confirm_retry)


# ------------------------------------------------------------------ колаж
def _panel(image: Image.Image, tag: str) -> Image.Image:
    """Зображення висотою PANEL_H зі збереженням пропорцій і смуга LABEL_H з підписом «образ.комплект» по центру."""
    img = image.convert("RGB")
    scale = PANEL_H / img.height
    img = img.resize((max(1, round(img.width * scale)), PANEL_H), Image.LANCZOS)
    panel = Image.new("RGB", (img.width, PANEL_H + LABEL_H), "white")
    panel.paste(img, (0, 0))
    draw = ImageDraw.Draw(panel)
    font = collage._font(36)            # підпис - лише цифри «образ.комплект» (вбудований шрифт має цифри)
    left, top, right, bottom = draw.textbbox((0, 0), tag, font=font)
    draw.text(((img.width - (right - left)) / 2 - left, PANEL_H + (LABEL_H - (bottom - top)) / 2 - top), tag,
              fill=(60, 45, 40), font=font)
    return panel


def compose(images: list[Image.Image], tags: list[str]) -> Image.Image:
    """До ROW_MAX панелей - один ряд, 6-10 - два ряди (у першому - половина з округленням угору). Ряди
    центруються; проміжки GAP між панелями й від країв."""
    if not images or len(images) > COLLAGE_MAX:
        raise CapsuleVizError(f"Колаж вміщує від 1 до {COLLAGE_MAX} комплектів.")
    panels = [_panel(img, tag) for img, tag in zip(images, tags)]
    per_row = len(panels) if len(panels) <= ROW_MAX else (len(panels) + 1) // 2
    rows = [panels[i:i + per_row] for i in range(0, len(panels), per_row)]
    width = max(sum(p.width for p in row) + GAP * (len(row) + 1) for row in rows)
    height = len(rows) * (PANEL_H + LABEL_H) + GAP * (len(rows) + 1)
    sheet = Image.new("RGB", (width, height), (255, 248, 240))
    y = GAP
    for row in rows:
        x = (width - (sum(p.width for p in row) + GAP * (len(row) - 1))) // 2
        for p in row:
            sheet.paste(p, (x, y))
            x += p.width + GAP
        y += PANEL_H + LABEL_H + GAP
    return sheet


def parse_selection(raw) -> list[int]:
    try:
        ids = [int(x) for x in str(raw or "").split(",") if x.strip()]
    except ValueError:
        raise CapsuleVizError("Некоректний вибір комплектів.")
    if len(set(ids)) != len(ids):
        raise CapsuleVizError("Комплект вибрано двічі.")
    return ids


def build_collage(profile, capsule, kit_ids) -> CapsuleVisualization:
    """Колаж із готових зображень вибраних комплектів (PNG). Без звернень до Gemini. Зберігаються вибір, знімки
    панелей (підписи й склад) і відбиток капсули. Старий файл колажу видаляється лише після збереження нового
    запису; транзакція БД не скасовує файлових операцій, тож за збою новий файл може лишитися в сховищі."""
    kits = capsule_kits(capsule)
    chosen = [_kit(kits, i) for i in kit_ids]
    if not chosen or len(chosen) > COLLAGE_MAX:
        raise CapsuleVizError(f"Для колажу виберіть від 1 до {COLLAGE_MAX} комплектів із готовими зображеннями.")
    images, panels = [], []
    for k in chosen:
        prep, row, problem = kit_state(profile, k)
        if problem or row is None or row.status != STATUS_DONE or not row.image:
            raise CapsuleVizError(f"Для комплекту {k.tag} ще немає зображення.")
        try:
            with row.image.open("rb") as fh:
                img = Image.open(fh)
                img.load()
        except (FileNotFoundError, OSError):
            raise CapsuleVizError(f"Не вдалося відкрити зображення комплекту {k.tag}.")
        images.append(img)
        panels.append({"kit": k.id, "tag": k.tag, "outfit": k.outfit_no, "kit_no": k.kit_no, "base": k.base,
                       "label": k.label, "image_id": row.pk, "cache_key": row.cache_key,
                       "items": [{"pk": item.pk, "subcategory": item.subcategory.name,
                                  "color": item.color.name if item.color else "", "role": role,
                                  "removable": removable} for item, role, removable in k.parts]})
    sheet = compose(images, [p["tag"] for p in panels])
    buf = io.BytesIO()
    sheet.save(buf, format="PNG", optimize=True)
    with transaction.atomic():
        viz = CapsuleVisualization.objects.select_for_update().filter(capsule=capsule, profile=profile).first()
        old = viz.collage.name if viz is not None and viz.collage else ""
        if viz is None:
            viz = CapsuleVisualization(capsule=capsule, profile=profile)
        viz.selection = [k.id for k in chosen]
        viz.panels = panels
        viz.content_key = content_key(kits)
        viz.layout_version = LAYOUT_VERSION
        viz.collage.save(f"{capsule.pk}-{uuid.uuid4().hex[:12]}.png", ContentFile(buf.getvalue()), save=False)
        viz.save()
    if old and old != viz.collage.name:
        viz.collage.storage.delete(old)
    return viz

