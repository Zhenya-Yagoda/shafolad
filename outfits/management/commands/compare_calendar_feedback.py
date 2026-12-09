"""Контрольне порівняння календарного підбору з урахуванням оцінок та без нього.

Для кожного дня й кожної групи подій умови формуються один раз. Той самий набір подій
передається в run_group двічі: use_feedback=False та use_feedback=True.
Фіксований seed забезпечує детермінованість генерації. Збіг кандидатів перевіряється
через same_candidates. Значення rating_feedback.calendar не впливає на порівняння.

Результати порівняння:
- режим зворотного зв'язку (single / multi);
- зміна першого рекомендованого образу;
- позиції шести рекомендованих образів в обох режимах та категорії зворотного зв'язку;
- тривалість читання оцінок, ранжування та підбору образів для групи.

Операції виконуються в транзакції з примусовим відкатом. Додатково порівнюються кількість
та максимальні ідентифікатори записів відповідних таблиць до і після виконання команди.
У разі розбіжностей команда завершується помилкою.

Прогноз погоди кешується в пам'яті процесу без запису в БД. CSV створюється лише за наявності
параметра --csv. Текст консольного звіту перевіряється автоматизованими тестами.

Приклади запуску (CMD):
    python manage.py compare_calendar_feedback --email you@example.com --day 2026-11-24
    python manage.py compare_calendar_feedback --email you@example.com --days 7 --csv calendar_feedback.csv
"""
import csv
from datetime import date, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone


def _watched():
    from outfit_genai.models import GeneratedOutfitImage
    from outfits.models import ItemEmbedding, OutfitRating, OutfitRatingItem, WearRecord, WearRecordItem
    from planner.models import PlannedOutfit, PlannedOutfitEvent, PlannedOutfitItem, PlannerEvent
    from wardrobe.models import Item
    return [PlannerEvent, PlannedOutfit, PlannedOutfitItem, PlannedOutfitEvent, OutfitRating, OutfitRatingItem, Item,
            ItemEmbedding, WearRecord, WearRecordItem, GeneratedOutfitImage]


UPDATED = ("PlannerEvent", "PlannedOutfit", "OutfitRating", "Item")     # моделі з updated_at (auto_now)


def snapshot():
    """Кількість, найбільший номер і (де є) найпізніше updated_at записів - для перевірки, що нічого не записано."""
    out = {}
    for model in _watched():
        fields = {}
        if not getattr(model._meta, "is_composite_pk", False):     # складений ключ: лише кількість
            fields["m"] = Max("pk")
        if model.__name__ in UPDATED:
            fields["u"] = Max("updated_at")
        agg = model.objects.aggregate(**fields) if fields else {}
        out[model.__name__] = (model.objects.count(), agg.get("m"), agg.get("u"))
    return out


def _label(view) -> str:
    """Підпис образу для звіту: підкатегорії речей із кольором."""
    return ", ".join(f"{p.item.subcategory.name}" + (f" ({p.item.color.name})" if p.item.color else "")
                     for p in view.items)


class Command(BaseCommand):
    help = "Порівнює календарний підбір з адаптацією за оцінками й без неї на тих самих кандидатах (лише читання)."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="пошта користувача, чий календар порівнюється")
        parser.add_argument("--day", action="append", help="YYYY-MM-DD; можна вказати кілька разів")
        parser.add_argument("--days", type=int, default=7, help="якщо --day не задано: стільки днів від сьогодні")
        parser.add_argument("--csv", dest="csv_path", help="необов'язковий шлях до CSV з результатами")

    def handle(self, *args, email, day, days, csv_path=None, **options):
        from outfits.management.demo import demo_profile
        from outfits.services.day_outfits import run_group
        from outfits.services.recommendation import event_options
        from planner.models import PlannerEvent
        from planner.services import context as ctx_service
        from planner.services.planning import slot_for, split_groups

        profile = demo_profile(email)
        try:
            dates = [date.fromisoformat(d) for d in day] if day else \
                [timezone.localdate() + timedelta(days=k) for k in range(max(1, days))]
        except ValueError:
            raise CommandError("--day: формат YYYY-MM-DD")

        before = snapshot()
        rows = []
        by_code = {e["code"]: e for e in event_options()}
        with transaction.atomic():
            for d in dates:
                events = list(PlannerEvent.objects.filter(profile=profile, day=d).order_by("start_time", "pk"))
                for members, separate in split_groups(events):
                    slot = slot_for(members, separate)
                    names = "; ".join(e.title for e in members)
                    contexts = [ctx_service.build(e, profile, by_code) for e in members]   # один раз для обох режимів
                    blocked = [f"«{c.event.title}»: {c.problem}" for c in contexts if c.group_event is None]
                    head = f"{d.isoformat()} · {'окремий' if separate else 'основний'} ({slot}) · {names}"
                    if blocked:
                        self.stdout.write(f"{head}\n  пропущено: {' '.join(blocked)}")
                        continue
                    group_events = [c.group_event for c in contexts]
                    cand_off, cand_on = [], []
                    off = run_group(profile, group_events, use_feedback=False, capture=cand_off)
                    on = run_group(profile, group_events, use_feedback=True, capture=cand_on)
                    same = set(cand_off) == set(cand_on) and len(cand_off) == len(cand_on)
                    sig = lambda o: frozenset((p.item.pk, p.role) for p in o.items)
                    off_sigs = [sig(o) for o in off.outfits]
                    first_changed = bool(off.outfits and on.outfits and off_sigs[0] != sig(on.outfits[0]))
                    self.stdout.write(
                        f"{head}\n  відгук: {on.feedback or 'немає оцінок'}; кандидатів: {len(cand_on)}; "
                        f"однакові кандидати: {'так' if same else 'НІ'}; перший образ змінився: "
                        f"{'так' if first_changed else 'ні'}\n"
                        f"  час, с: без відгуку {off.seconds:.2f} (ранжування {off.rank_seconds:.3f}); "
                        f"з відгуком {on.seconds:.2f} (оцінки {on.feedback_seconds:.3f}, ранжування "
                        f"{on.rank_seconds:.3f})")
                    for pos, o in enumerate(on.outfits, start=1):
                        was = off_sigs.index(sig(o)) + 1 if sig(o) in off_sigs else None
                        cat = o.keys.get("feedback", "")
                        self.stdout.write(f"    {pos}. (без відгуку: {was or '-'}) [{cat or '-'}] {_label(o)}")
                        rows.append({"day": d.isoformat(), "slot": slot, "events": names, "feedback": on.feedback,
                                     "same_candidates": same, "first_changed": first_changed, "position_on": pos,
                                     "position_off": was or "", "category": cat, "stream_on": o.keys.get("stream", ""),
                                     "outfit": _label(o), "seconds_off": round(off.seconds, 3),
                                     "seconds_on": round(on.seconds, 3),
                                     "rank_seconds_off": round(off.rank_seconds, 4),
                                     "rank_seconds_on": round(on.rank_seconds, 4),
                                     "feedback_seconds": round(on.feedback_seconds, 4)})
                    if off.status != "ok" or on.status != "ok":
                        self.stdout.write(f"  стан: без відгуку {off.status}, з відгуком {on.status}")
            transaction.set_rollback(True)          # запобіжник: навіть випадковий запис не зберігається
        after = snapshot()
        if after != before:
            raise CommandError(f"Записи бази змінилися під час порівняння: {before} -> {after}")
        if csv_path:
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else ["day"])
                writer.writeheader()
                writer.writerows(rows)
            self.stdout.write(f"CSV: {csv_path}")
        self.stdout.write("Записи бази не змінено.")

