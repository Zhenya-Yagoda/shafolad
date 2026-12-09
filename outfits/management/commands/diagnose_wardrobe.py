"""Діагностика гардероба профілю (база лише читається): походження характеристик речей і узгодженість типів Polyvore.

Для кожної речі показує, які характеристики підтверджені (збережені в речі), які типові (з довідника підкатегорій
модуля), а які невідомі; наявність вектора FashionCLIP, збережений і очікуваний тип Polyvore.
Результати: results\\wardrobe_diagnostics\\<дата_час>\\items.csv і summary.json у папці проєкту (лише ці файли
записуються на диск). Поради в звіті підказують, які характеристики варто підтвердити для точніших перевірок правил.
"""
import csv
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from outfits.management.demo import demo_profile
from outfits.models import SOURCE_RESEARCH, ItemEmbedding
from outfits.services.items import describe, spec_for
from outfits.services.sync import expected_type
from wardrobe.models import Item

ATTRS = ("seasons", "formality", "warmth", "color")
WARMTH_SENSITIVE_ACCESSORIES = ("Шапка", "Шарф")    # аксесуари, для яких правила враховують підтверджене утеплення


class Command(BaseCommand):
    help = "Звіт про походження характеристик речей і узгодженість типів Polyvore (лише читання)."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)

    def handle(self, *args, email, **options):
        profile = demo_profile(email)
        items = list(Item.objects.filter(profile=profile).select_related("subcategory__category", "color",
                                                                         "external_ref").order_by("pk"))
        embeddings = {e.item_id: e for e in ItemEmbedding.objects.filter(item__profile=profile)}
        rows, sources = [], {a: Counter() for a in ATTRS}
        mismatches, no_vector, warmth_missing = [], 0, Counter()
        for item in items:
            spec = spec_for(item)
            attrs = describe(item)
            emb = embeddings.get(item.pk)
            stored = emb.polyvore_type if emb else ""
            expected = expected_type(item)
            mismatch = bool(emb and expected and stored != expected)
            if mismatch:
                mismatches.append(item.pk)
            if emb is None and spec is not None and spec.in_generation:
                no_vector += 1
            for a in ATTRS:
                sources[a][attrs[a].source] += 1
            if item.subcategory.name in WARMTH_SENSITIVE_ACCESSORIES and item.warmth is None:
                warmth_missing[item.subcategory.name] += 1
            ref = getattr(item, "external_ref", None)
            rows.append({
                "item_id": item.pk, "polyvore_id": ref.external_id if ref else "", "origin": item.origin,
                "category": item.subcategory.category.name, "subcategory": item.subcategory.name,
                "code": spec.code if spec else "", "in_generation": int(bool(spec and spec.in_generation)),
                "status": item.status,
                **{f"{a}_source": attrs[a].source for a in ATTRS},
                **{a: attrs[a].value for a in ATTRS},
                "vector": emb.source if emb else "", "stored_type": stored, "expected_type": expected,
                "type_mismatch": int(mismatch),
            })
        imported = sum(1 for i in items if i.origin == "polyvore_import")
        advice = []
        if warmth_missing:
            advice.append("Задайте утеплення шапкам і шарфам (" + ", ".join(f"{k}: {v}" for k, v in warmth_missing.items())
                          + "): від нього залежатимуть нові правила для головних уборів і шарфів.")
        if sources["seasons"]["typical"]:
            advice.append(f"Сезони {sources['seasons']['typical']} речей типові для підкатегорії; для точних перевірок "
                          "сезонних правил підтвердьте сезони вручну.")
        if sources["warmth"]["typical"]:
            advice.append(f"Утеплення {sources['warmth']['typical']} речей - діапазон підкатегорії (діє «перевага сумніву»); "
                          "для перевірки температурних правил задайте точне утеплення верхнього одягу, светрів і взуття.")
        if mismatches:
            imported_mm = [pk for pk in mismatches if embeddings[pk].source == SOURCE_RESEARCH]
            advice.append(f"Тип Polyvore відрізняється від очікуваного для підкатегорії у {len(mismatches)} речей "
                          f"(з них імпортованих: {len(imported_mm)}). Імпортовані типи не змінюються автоматично: "
                          "перевірте, чи правильно вказано підкатегорію.")
        summary = {
            "profile": email, "items": len(items), "imported": imported, "user_added": len(items) - imported,
            "attribute_sources": {a: dict(c) for a, c in sources.items()},
            "hats_scarves_without_warmth": dict(warmth_missing), "type_mismatch_items": mismatches,
            "without_vector_in_generation": no_vector, "advice": advice,
        }
        out = Path(settings.BASE_DIR) / "results" / "wardrobe_diagnostics" / datetime.now().strftime("%Y%m%d_%H%M%S")
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "items.csv", "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["item_id"], delimiter=";")
            writer.writeheader()
            writer.writerows(rows)
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        self.stdout.write(f"Речей: {len(items)} (імпортованих {imported}); невідповідностей типу: {len(mismatches)}; "
                          f"без вектора: {no_vector}")
        for a in ATTRS:
            self.stdout.write(f"  {a}: " + ", ".join(f"{k} {v}" for k, v in sorted(sources[a].items())))
        for line in advice:
            self.stdout.write("- " + line)
        self.stdout.write(self.style.SUCCESS(f"Збережено: {out}"))
