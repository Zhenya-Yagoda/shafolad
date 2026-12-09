"""Формування універсальної капсули з речей гардероба профілю. БД використовується лише для читання.

Приклади запуску:
    python manage.py capsule_universal --email user@example.com --outfits 6 --season autumn --temps 4:10,16:22
    python manage.py capsule_universal --email user@example.com --outfits 5 --season summer --occasions walk,work
    python manage.py capsule_universal --email user@example.com --outfits 6 --season autumn --temps 8:14 --dressy dining:2

Параметр --compare додатково формує капсулу без критерію універсальності для оцінювання його впливу.
У консоль виводяться вимоги, склад капсули, участь речей в основах і комплектах,
комплекти за умовами використання одягу, тривалість етапів та примітки.
"""
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Універсальна капсула: N різних основних образів із покриттям погодних умов (лише читання)."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--outfits", type=int, required=True, help="N - різних основних образів загалом")
        parser.add_argument("--season", required=True, choices=["winter", "spring", "summer", "autumn"])
        parser.add_argument("--temps", default="", help="погодні умови вручну: 4:10,16:22 (порожньо - лише сезон); "
                                                         "якщо значення починається з мінуса, пишіть --temps=-5:2")
        parser.add_argument("--occasions", default="walk", help="основний характер: walk або work,walk тощо")
        parser.add_argument("--dressy", default="", help="особливі виходи: подія:K, напр. dining:1")
        parser.add_argument("--accessories", default="", help="обов'язкові групи аксесуарів через кому, напр. bag")
        parser.add_argument("--max-items", type=int, default=None)
        parser.add_argument("--compare", action="store_true", help="порівняти з вибором без універсальності")

    def handle(self, *a, email, outfits, season, temps, occasions, dressy, accessories, max_items, compare, **o):
        from capsules.engine.requirements import manual_condition, season_condition
        from capsules.engine.universal import Occasion, UniversalProblem, UniversalSpec, solve_universal
        from outfits.management.demo import demo_profile

        profile = demo_profile(email)
        try:
            conds = tuple(manual_condition(float(lo), float(hi), season)
                          for lo, hi in (t.split(":") for t in temps.split(",") if t.strip())) or \
                (season_condition(season),)
            d_occ, k = None, 0
            if dressy:
                ev, k = dressy.split(":")
                d_occ, k = Occasion(ev.strip()), int(k)
            spec = UniversalSpec(outfits, conds, tuple(Occasion(x.strip()) for x in occasions.split(",") if x.strip()),
                                 d_occ, k, tuple(x.strip() for x in accessories.split(",") if x.strip()))
            spec.validate()
        except ValueError as exc:
            raise CommandError(str(exc))
        runs = [True, False] if compare else [True]
        results = []
        for flag in runs:
            import time
            t = time.perf_counter()
            pr = UniversalProblem(profile, spec, use_universality=flag)
            pr.prepare_seconds = round(time.perf_counter() - t, 2)
            res = solve_universal(pr, max_items=max_items)
            results.append(res)
            self._print(pr, res, flag)
        if compare:
            same = sorted(results[0].items) == sorted(results[1].items)
            self.stdout.write(f"Склад капсули з універсальністю і без неї {'однаковий' if same else 'різний'}.")

    def _print(self, pr, res, flag):
        name = lambda i: f"{pr.wardrobe.by_id[i].subcategory.name} #{pr.wardrobe.by_id[i].pk}" \
            if i in pr.wardrobe.by_id else i
        w = self.stdout.write
        w(f"\n=== {'з універсальністю' if flag else 'без універсальності'} ===")
        w(f"Речей: {len(res.items)} (основних {len(res.core_items)}, аксесуарів {len(res.accessory_items)}); "
          f"вимоги {res.coverage}/{res.target}; {res.stats['seconds']} с; оцінок моделлю C {res.stats['model_calls']}")
        tm = res.stats.get("timing", {})
        names = {"pools": "пули образів (генератор + модель C)", "search": "пошук", "accessories": "аксесуари",
                 "bound": "верхня межа покриття", "result": "збирання результату"}
        w("Час за етапами, с: " + "; ".join(f"{names.get(k, k)} {v}" for k, v in tm.items())
          + f"; підготовка задачі {pr.prepare_seconds}")
        u = res.stats["universality"]
        if u["bases"] is not None:
            w(f"Універсальність: різних основ {u['bases']}, допустимих повних комплектів {u['full_outfits']}")
        w("Вимоги:")
        for r in res.requirements:
            w(f"  {'✓' if r.achieved >= r.required else '✗'} {r.label}: {r.achieved} з {r.required}")
        w("Речі (участь: основ / комплектів):")
        for i in res.core_items:
            p = res.stats["participation"].get(i, {})
            w(f"  {name(i)}: {p.get('bases', 0)} / {p.get('outfits', 0)}")
        for i in res.accessory_items:
            w(f"  {name(i)}: аксесуар")
        w("Образи (основа -> повні комплекти за умовами):")
        ctx_label = lambda k: f"{pr.needs[k].event} · {pr.needs[k].condition}"
        for n, o in enumerate(res.outfits, 1):
            covers = ", ".join(pr.groups[g].label for g in o.groups) or "лише загальна кількість"
            w(f"  {n}. Основа: " + " + ".join(name(i) for i in o.base) + f"  [закриває: {covers}]")
            for v in o.variants:
                w("     - " + " + ".join(f"{name(i)} ({r})" for i, r in v.outfit_roles)
                  + (f" + {', '.join(name(a) for a in v.accessory_ids)}" if v.accessory_ids else "")
                  + f"  для: {'; '.join(ctx_label(k) for k in v.contexts)}"
                  + (f"  ! бракує аксесуарів: {', '.join(v.missing_accessories)}" if v.missing_accessories else ""))
        for note in res.notes:
            w(f"  ! {note}")
