"""Порівняння режимів ранжування рекомендацій без збереження змін у БД.

Для кожного профілю, сценарію та обмеження кількості кандидатів запускаються три режими
з однаковим seed та умовами:
- legacy - відбір за оцінкою візуальної сумісності q_vis моделі C;
- ranking_only - лексикографічне ранжування тих самих кандидатів, що й у legacy, без вилучення
  виключених підкатегорій. Порівняння визначає вплив лише ранжування;
- lexicographic - повний режим лексикографічного ранжування з попереднім вилученням речей
  виключених підкатегорій. Набір кандидатів може відрізнятися від legacy.

Параметри запуску:
- --email: облікові записи користувачів (можна зазначити кілька);
- --candidates: обмеження кількості кандидатів через кому;
- --scenario: сценарії підбору (типово всі з SCENARIOS).

Результати зберігаються у файлах outfits.csv та summary.json у папці
results/recommendation_comparison/<дата_час>/.

Підбір виконується в транзакції з примусовим відкатом. На диск записуються файли результатів.
Якщо набори кандидатів або значення їхніх логітів у режимах legacy та ranking_only
не збігаються, команда завершується помилкою CommandError.
"""
import csv
import json
from datetime import date, datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from outfits.management.demo import demo_profile
from outfits.services.recommendation import (MODE_LEGACY, MODE_LEXICOGRAPHIC, RecommendationRequest, run)

# Фіксовані сценарії умов (подія, дата, температури, місце) для відтворюваного порівняння.
SCENARIOS = {
    "frost":        dict(event="walk", day=date(2027, 1, 15), t_min=-15, t_max=-8),
    "cold":         dict(event="walk", day=date(2026, 11, 20), t_min=0, t_max=5),
    "moderate":     dict(event="walk", day=date(2026, 4, 15), t_min=10, t_max=16),
    "heat":         dict(event="walk", day=date(2026, 7, 15), t_min=26, t_max=33),
    "work_commute": dict(event="work", day=date(2026, 10, 20), t_min=8, t_max=14, venue="indoor_commute"),
    "party":        dict(event="party", day=date(2026, 6, 20), t_min=20, t_max=24),
}
LAYERS = ("mid", "outer")


class Command(BaseCommand):
    help = "Порівнює старе й нове ранжування на вказаних профілях (лише читання)."

    def add_arguments(self, parser):
        parser.add_argument("--email", action="append", required=True, help="можна вказати кілька разів")
        parser.add_argument("--candidates", default="3000", help="через кому, наприклад 3000,10000")
        parser.add_argument("--scenario", action="append", choices=sorted(SCENARIOS), help="типово всі")

    def handle(self, *args, email, candidates, scenario, **options):
        limits = [int(x) for x in candidates.split(",") if x.strip()]
        if not limits or any(x <= 0 for x in limits):
            raise CommandError("--candidates: додатні числа через кому")
        profiles = [(e, demo_profile(e)) for e in email]
        out_dir = Path(settings.BASE_DIR) / "results" / "recommendation_comparison" / datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir.mkdir(parents=True, exist_ok=True)
        rows, summary = [], []
        with transaction.atomic():
            for mail, profile in profiles:
                for name in scenario or SCENARIOS:
                    req = RecommendationRequest(**SCENARIOS[name])
                    for limit in limits:
                        results = {}
                        variants = [("legacy", MODE_LEGACY, True), ("ranking_only", MODE_LEXICOGRAPHIC, False),
                                    ("lexicographic", MODE_LEXICOGRAPHIC, True)]
                        captured = {}
                        for variant, mode_name, exclusions in variants:
                            captured[variant] = []
                            res = run(profile, req, mode=mode_name, max_candidates=limit, apply_exclusions=exclusions,
                                      capture=captured[variant])
                            mode = variant
                            if res.error:
                                raise CommandError(f"{mail} / {name}: {res.error}")
                            results[mode] = res
                            for o in res.outfits:
                                rows.append({
                                    "profile": mail, "scenario": name, "mode": mode, "max_candidates": limit,
                                    "rank": o.rank, "item_ids": " ".join(str(p.item.pk) for p in o.items),
                                    "subcategories": " | ".join(p.item.subcategory.name for p in o.items),
                                    "roles": " ".join(p.role for p in o.items), "n_items": len(o.items),
                                    "n_layers": sum(1 for p in o.items if p.role in LAYERS),
                                    "logit": round(o.logit, 4), "q_vis": round(o.q_vis, 4),
                                    "weather": o.keys.get("weather", ""), "preferences": o.keys.get("preferences", ""),
                                    "event": o.keys.get("event", ""), "wear_mean": o.keys.get("wear_mean", ""),
                                    "candidates": res.candidates, "seconds": round(res.seconds, 2), "empty_reasons": "",
                                    "outfits_returned": len(res.outfits),
                                    "stream": o.keys.get("stream", ""), "shortlist_size": res.shortlist_size,
                                })
                            if not res.outfits:
                                rows.append({"profile": mail, "scenario": name, "mode": mode, "max_candidates": limit,
                                             "rank": 0, "candidates": res.candidates, "seconds": round(res.seconds, 2),
                                             "outfits_returned": 0,
                                             "empty_reasons": " ".join(res.empty_reasons + res.technical)})
                        sets = {m: [frozenset(p.item.pk for p in o.items) for o in r.outfits] for m, r in results.items()}
                        # Ідентичність самих кандидатів (склад кожного образу) і їхніх логітів, а не лише кількості.
                        same_candidates = sorted(captured["ranking_only"]) == sorted(captured["legacy"])
                        for mode, r in results.items():
                            common = len(set(sets["legacy"]) & set(sets[mode]))
                            layers = [sum(1 for p in o.items if p.role in LAYERS) for o in r.outfits]
                            summary.append({
                                "profile": mail, "scenario": name, "mode": mode, "max_candidates": limit,
                                "outfits": len(r.outfits), "candidates": r.candidates, "seconds": round(r.seconds, 2),
                                "mean_layers": round(sum(layers) / len(layers), 3) if layers else None,
                                "mean_logit": round(sum(o.logit for o in r.outfits) / len(r.outfits), 4) if r.outfits else None,
                                "top3_mean_layers": round(sum(layers[:3]) / len(layers[:3]), 3) if layers else None,
                                "common_outfits_with_legacy": common,
                                "same_candidates_as_legacy": sorted(captured[mode]) == sorted(captured["legacy"]),
                                "fewer_than_8": len(r.outfits) < 8,
                                "shortlist_size": r.shortlist_size,
                                "excluded": r.excluded,
                            })
                        short = [m for m, r in results.items() if len(r.outfits) < 8]
                        if short:
                            self.stdout.write(self.style.WARNING(
                                f"{mail} / {name} / {limit}: менш ніж 8 образів у " + ", ".join(
                                    f"{m} ({len(results[m].outfits)})" for m in short)))
                        if not same_candidates:
                            raise CommandError(f"{mail} / {name}: ranking_only і legacy оцінили різні кандидати або логіти")
                        self.stdout.write(f"{mail} | {name} | {limit}: кандидатів {results['legacy'].candidates}; "
                                          f"спільних з legacy: ranking_only {len(set(sets['legacy']) & set(sets['ranking_only']))}, "
                                          f"lexicographic {len(set(sets['legacy']) & set(sets['lexicographic']))}")
            transaction.set_rollback(True)   # гарантія режиму лише читання
        fields = ["profile", "scenario", "mode", "max_candidates", "rank", "item_ids", "subcategories", "roles", "n_items",
                  "n_layers", "logit", "q_vis", "weather", "preferences", "event", "wear_mean", "candidates", "seconds",
                  "outfits_returned", "stream", "shortlist_size", "empty_reasons"]
        with open(out_dir / "outfits.csv", "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, delimiter=";")
            writer.writeheader()
            writer.writerows(rows)
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"Збережено: {out_dir}"))
