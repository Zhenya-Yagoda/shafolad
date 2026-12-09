"""Діагностика допустимості образу для умов події (лише читання): формальність і порушення за чинними правилами.

Приклад: python manage.py capsule_check --email user@example.com --event ceremony --day 2026-11-16
         --t-min 12 --t-max 25 --venue indoor_commute --items 424,441,487

Для заданих речей (номери предметів у гардеробі) перебирає їхні структурно допустимі образи й для кожного показує
цільову формальність події, межі формальності речей (підтверджені користувачем чи довідникові), висновок правил і
причини відмови. Правила не змінює й нічого не записує.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Діагностика допустимості образу для контексту (формальність, порушення правил)."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--event", required=True)
        parser.add_argument("--day", default=None)
        parser.add_argument("--t-min", type=float, default=None)
        parser.add_argument("--t-max", type=float, default=None)
        parser.add_argument("--venue", default=None)
        parser.add_argument("--formality", type=int, default=None)
        parser.add_argument("--items", required=True, help="номери предметів через кому")

    def handle(self, *a, email, event, day, t_min, t_max, venue, formality, items, **o):
        from capsules.engine.model import Need
        from capsules.engine.problem import CapsuleProblem
        from outfits.management.demo import demo_profile
        from outfits.services.items import spec_for
        from wardrobe.models import Item

        profile = demo_profile(email)
        pks = [int(x) for x in items.split(",") if x.strip().isdigit()]
        found = {it.pk: it for it in Item.objects.filter(profile=profile, pk__in=pks).select_related("subcategory")}
        missing = [pk for pk in pks if pk not in found]
        if missing:
            raise CommandError(f"Не знайдено в гардеробі профілю: {missing}")
        d = date.fromisoformat(day) if day else date.today()
        need = Need(d, event, t_min, t_max, venue, formality)
        pr = CapsuleProblem(profile, [need])
        ctx = pr.ctx[0][0]
        con = pr.need_ctx[0].constraints
        self.stdout.write(f"Подія {event}: цільова формальність {ctx.formality}; місце {venue or 'за замовчуванням'}; "
                          f"погода {t_min}…{t_max}; режим погоди правил: {con.weather_mode}")
        gid = {it.pk: gid for gid, it in pr.wardrobe.by_id.items()}
        self.stdout.write("Речі:")
        for pk in pks:
            it, sp = found[pk], spec_for(found[pk])
            ref = pr.rules.reference.get(sp.code) if sp is not None else None
            ref_f = getattr(ref, "f_max", None)
            conf = (f"{it.formality_min}–{it.formality_max}" if it.formality_max is not None else "не підтверджено")
            eff = pr.wardrobe.overrides.get(gid.get(pk), {}).get("f_max")
            used = eff if eff is not None else ref_f
            self.stdout.write(f"  {pk} {it.subcategory.name}: ролі {list(sp.roles) if sp else '?'}; довідникова межа "
                              f"формальності {ref_f}; підтверджена користувачем {conf}; межа, яку беруть правила: {used}"
                              f"{' (підтверджена)' if eff is not None else ' (довідникова)'}")
        outs, exact = pr.outfits_of([gid[pk] for pk in pks if pk in gid])
        if not outs:
            self.stdout.write("Із цих речей не складається жодного структурно допустимого образу.")
        for o in outs:
            c = o.candidate
            names = " + ".join(f"{pr.wardrobe.by_id[i.id].subcategory.name} ({r})" for i, r in zip(c.items, c.roles))
            ok = pr._admissible(0, c)
            v = con.violations(c)
            self.stdout.write(f"- {names}: {'ДОПУСТИМИЙ' if ok else 'відхилено'}")
            for line in (con.passed(c) if (ok and con.passed) else v):
                self.stdout.write(f"    · {line}")
