"""Експериментальна перевірка алгоритму формування капсул на наявному профілі (experiments_v3.run).

База лише читається (транзакція READ ONLY з відкатом); результати записуються в нову теку: runs.csv, exact.csv,
scenarios.json, summary.json і, з --compare-with, compare_previous.csv.

Приклад:
    python manage.py capsule_experiment_v3 --email user@example.com
Параметри сценаріїв - capsules\\experiments\\scenarios_v3.json (або свій файл через --scenarios,
остаточна конфігурація scenarios_final.json). Блоки точного перебору - з ключів exact, exact_hard і exact_limited
того самого JSON; --exact-runs і --hard-runs змінюють лише кількість задач.
"""
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from capsules import experiments_v3 as ex

DEFAULT_SCENARIOS = Path(__file__).resolve().parents[2] / "experiments" / "scenarios_v3.json"


class Command(BaseCommand):
    help = "Капсули v3: коректність, компактність проти базового методу, порівняння з точним перебором."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="пошта профілю, на гардеробі якого виконується перевірка")
        parser.add_argument("--scenarios", default=str(DEFAULT_SCENARIOS), help="JSON зі сценаріями")
        parser.add_argument("--out", help="тека результатів (типово results\\capsules_v3\\<дата_час>)")
        parser.add_argument("--repeats", type=int, default=3, help="прогонів кожного методу (медіана часу)")
        parser.add_argument("--only", help="лише ці сценарії, через кому (наприклад S1,S3)")
        parser.add_argument("--skip-exact", action="store_true", help="без блоку точного перебору")
        parser.add_argument("--exact-runs", type=int, help="кількість легких малих задач (за замовчуванням - з JSON)")
        parser.add_argument("--hard-runs", type=int, help="кількість гарантовано розв'язуваних задач (з JSON)")
        parser.add_argument("--compare-with", help="runs.csv попереднього прогону: перевірити, що вибрані речі, "
                                                   "покриття й вимоги не змінилися")
        parser.add_argument("--seed", type=int, default=42)

    def handle(self, *args, email, scenarios, out, repeats, only, skip_exact, exact_runs, hard_runs, seed,
               compare_with=None, **opts):
        import json
        user = get_user_model().objects.filter(email__iexact=email).first()
        if user is None:
            raise CommandError(f"Користувача {email} не знайдено.")
        profile = user.profile
        try:
            items = ex.load_scenarios(scenarios)
        except (OSError, ValueError, KeyError, ex.ExperimentError) as exc:
            raise CommandError(f"Не вдалося прочитати сценарії: {exc}") from exc
        if only:
            wanted = [s.strip() for s in only.split(",") if s.strip()]
            items = [s for s in items if s["id"] in wanted]
            if not items:
                raise CommandError("Жодного сценарію з --only не знайдено.")
        raw = json.loads(Path(scenarios).read_text(encoding="utf-8"))
        exact_cfg = {}
        if not skip_exact and isinstance(raw, dict):
            for block, key, runs in (("easy", "exact", exact_runs), ("hard", "exact_hard", hard_runs),
                                     ("limited", "exact_limited", hard_runs)):
                if raw.get(key):
                    exact_cfg[block] = dict(raw[key], **({"runs": runs} if runs is not None else {}))
        if compare_with and not Path(compare_with).is_file():
            raise CommandError(f"Файл {compare_with} не знайдено.")
        out_dir = Path(out) if out else Path(settings.BASE_DIR) / "results" / "capsules_v3" / \
            datetime.now().strftime("%Y%m%d_%H%M%S")
        try:
            summary = ex.run(profile, items, out_dir, repeats=repeats, exact_cfg=exact_cfg, seed=seed,
                             log=self.stdout.write, compare_with=compare_with)
        except ex.ExperimentError as exc:
            raise CommandError(str(exc)) from exc
        a = summary["A_correctness"]
        self.stdout.write("")
        self.stdout.write(f"Порушень правил: {a['rule_violations']} з {a['rule_checks']} перевірок; "
                          f"невідповідностей перевірки: {len(a['verify_failed'])}; "
                          f"перевищень ліміту: {len(a['max_items_violated'])}")
        self.stdout.write(f"Повне покриття v3: {', '.join(a['v3_fully_covered']) or '-'}; "
                          f"неповне: {', '.join(a['v3_not_fully_covered']) or '-'}")
        for block, c in summary["C_heuristic"].items():
            self.stdout.write(f"Точний перебір ({block}): нетривіальних {c['nontrivial']} з {c['instances']} "
                              f"(тривіальних {c['trivial_excluded']}, недоступних {c['not_built_or_unavailable']}); "
                              f"оптимум вищий за межу - {c['optimum_above_lower_bound']}; мінімум речей знайдено в "
                              f"{c['min_items_found']} з {c['same_coverage']}; повний ключ мети - "
                              f"{c['full_key_equal']}; помилок (v3 менше оптимуму): {c['errors_v3_below_optimum']}")
        if summary.get("same_as_previous") is not None:
            self.stdout.write("Вибрані речі, покриття й вимоги порівняно з попереднім прогоном: "
                              + ("збігаються" if summary["same_as_previous"] else "Є РОЗБІЖНОСТІ (compare_previous.csv)"))
        for sc_id, o in summary.get("D_objective_new_vs_previous", {}).items():
            self.stdout.write(f"Нова ціль проти попередньої, {sc_id}: групи/основи {o['new_groups_bases']} проти "
                              f"{o['previous_groups_bases']}, речей {o['new_items']} проти {o['previous_items']} - "
                              f"{o['verdict']}")
        p = summary["auxiliary"]["proven_minimal_items"]
        self.stdout.write(f"Доведено мінімальну кількість речей: {', '.join(p) or '-'}")
        self.stdout.write(f"База не змінилася: {'так' if summary['database_unchanged'] else 'НІ'}")
        self.stdout.write(f"Результати: {out_dir}")
