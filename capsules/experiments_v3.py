"""Експериментальне оцінювання алгоритму формування капсул (команда capsule_experiment_v3).

Блоки дослідження:
А. Коректність: покриття вимог, різноманітність основ, дотримання жорстких обмежень,
   ліміту речей та вимог до обов'язкових аксесуарів.
Б. Компактність: порівняння запропонованого та базового методів на однакових сценаріях.
   Кількість речей порівнюється за однакового покриття й відсутності порушень.
В. Якість наближеного пошуку: порівняння з точним перебором (exact_min) на малих підмножинах
   основного одягу без обов'язкових аксесуарів. Оцінюється кількість речей за однакового
   покриття та збіг повного цільового вектора.
Г. За параметра previous_objective: порівняння лексикографічного пріоритету груп вимог
   (GROUPS_FIRST) із максимізацією сумарного покриття f.

Додатково визначається нижня межа кількості речей та виконується точний добір аксесуарів
для зафіксованих комплектів.

Для відтворюваності використовуються ручний і сезонний погодні режими, фіксований seed
для підмножин точного перебору та repeats повторних прогонів із перевіркою збігу наборів речей.

Експерименти виконуються в транзакції PostgreSQL READ ONLY з примусовим відкатом.
Стан БД фіксується до та після транзакції. Результати зберігаються лише у файлах CSV/JSON.
"""
from __future__ import annotations

import csv
import json
import random
import statistics
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from django.db import connection, transaction
from django.db.models import Count, Max

SNAPSHOT_MODELS = (
    ("wardrobe", "Item", "updated_at"), ("wardrobe", "ProfileColor", None), ("wardrobe", "ProfileSubcategory", None),
    ("accounts", "Profile", None), ("outfits", "WearRecord", None), ("outfits", "WearRecordItem", None),
    ("outfits", "ItemEmbedding", None), ("capsules", "Capsule", "updated_at"), ("capsules", "CapsuleItem", None),
    ("capsules", "CapsuleOutfitItem", None), ("outfits", "OutfitRating", "updated_at"),
)
WEATHER_MODES = ("manual", "season")            # прогноз не використовується: він змінюється й потребує мережі
# Таблиці, стан яких порівнюється до й після експерименту: (застосунок, модель, поле часу зміни або None).


class ExperimentError(Exception):
    """Помилка налаштування чи перевірки експерименту (текст показується в консолі)."""
    pass


# ---------------------------------------------------------------- захист бази
def db_snapshot(profile) -> dict:
    """Кількість записів і максимальний час зміни (де є) для таблиць, які експеримент не має змінювати."""
    from django.apps import apps
    snap = {}
    for app, name, stamp in SNAPSHOT_MODELS:
        model = apps.get_model(app, name)
        agg = {"n": Count("pk")}
        if stamp:
            agg["last"] = Max(stamp)
        row = model.objects.aggregate(**agg)
        snap[f"{app}.{name}"] = {"n": row["n"], "last": row["last"].isoformat() if row.get("last") else None}
    p = type(profile).objects.filter(pk=profile.pk).values().first() or {}
    snap["profile_fields"] = {k: str(v) for k, v in sorted(p.items())}
    return snap


@contextmanager
def read_only_transaction():
    """Транзакція PostgreSQL у режимі READ ONLY; наприкінці – примусовий відкат."""
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
        try:
            yield
        finally:
            transaction.set_rollback(True)


# ---------------------------------------------------------------- сценарії
def load_scenarios(path) -> list:
    """Сценарії з JSON (список або словник із ключем "scenarios"); id мають бути унікальними."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    scenarios = data["scenarios"] if isinstance(data, dict) else data
    ids = [s.get("id") for s in scenarios]
    if not all(ids) or len(set(ids)) != len(ids):
        raise ExperimentError("Кожен сценарій має мати унікальний id.")
    return scenarios


def scenario_form(sc):
    """Сценарій -> очищені дані тієї самої форми, що й у застосунку (CapsuleV3Form).

    Сценарій, який не проходить перевірку форми, - ExperimentError: експеримент не використовує постановок,
    недоступних у застосунку (крім extra_occasions).
    """
    from .forms_v3 import CapsuleV3Form, encode_json
    params = dict(sc["form"])
    if params.get("weather_mode") not in WEATHER_MODES:
        raise ExperimentError(f"{sc['id']}: погода лише 'manual' або 'season' (прогноз не відтворюваний).")
    if isinstance(params.get("manual_conditions"), list):
        params["manual_conditions"] = encode_json(params["manual_conditions"])
    for key in ("outfits", "dressy_outfits", "max_items"):
        if params.get(key) is not None:
            params[key] = str(params[key])
    if params.get("dressy") is True:
        params["dressy"] = "on"
    elif not params.get("dressy"):
        params.pop("dressy", None)
    form = CapsuleV3Form(params)
    if not form.is_valid():
        raise ExperimentError(f"{sc['id']}: параметри не пройшли перевірку форми: {form.errors.as_json()}")
    data = form.cleaned_data
    extra = sc.get("extra_occasions") or []
    if not isinstance(extra, list) or not all(isinstance(e, str) and e for e in extra):
        raise ExperimentError(f"{sc['id']}: extra_occasions - список кодів ситуацій.")
    data["extra_occasions"] = list(extra)
    return data


def build_problem(profile, data, candidate_ids=None):
    """Формування постановки задачі за параметрами форми.

    extra_occasions - додаткові ситуації, доступні лише в експериментальних сценаріях.
    Наприклад, сценарій S3 поєднує роботу та прогулянку для ділової поїздки,
    тоді як форма застосунку передбачає лише робочі образи.
    """
    from dataclasses import replace

    from .engine.universal import Occasion, UniversalProblem
    from .services_v3 import conditions_from_form, spec_from_form
    conditions, _ = conditions_from_form(data)
    spec = spec_from_form(data, conditions)
    extra = tuple(Occasion(code) for code in data.get("extra_occasions") or ())
    if extra:
        spec = replace(spec, occasions=spec.occasions + extra)
        spec.validate()
    return UniversalProblem(profile, spec, candidate_ids=candidate_ids)


# ---------------------------------------------------------------- один прогін
def run_method(profile, data, method, repeats):
    """Повторне виконання методу repeats разів зі створенням нової задачі для кожного запуску.

    method: "v3" - запропонований метод, "baseline" - базовий метод,
    "v3_prev" - метод із максимізацією сумарного покриття f (GROUPS_FIRST = False).

    Повертає (задача, результат останнього запуску, тривалість кожного запуску,
    ознака збігу наборів речей у всіх запусках).
    """
    from unittest import mock

    from .engine import universal
    from .engine.baseline_universal import solve_baseline
    times, sets, problem, result = [], [], None, None
    for _ in range(max(1, repeats)):
        t0 = time.perf_counter()
        if method == "v3_prev":                       # ціль одним числом покриття - лише для порівняння
            with mock.patch.object(universal, "GROUPS_FIRST", False):
                problem = build_problem(profile, data)
                result = universal.solve_universal(problem, max_items=data.get("max_items"))
        else:
            problem = build_problem(profile, data)
            solver = universal.solve_universal if method == "v3" else solve_baseline
            result = solver(problem, max_items=data.get("max_items"))
        times.append(time.perf_counter() - t0)
        sets.append(tuple(sorted(result.items)))
    return problem, result, times, len(set(sets)) == 1


def method_row(sc, method, problem, result, times, stable):
    """Рядок runs.csv для одного методу й деталі для summary.json (перевірка, нижня межа, аксесуари, примітки)."""
    from .engine.bounds_universal import lower_bound_universal, proven_minimal
    from .engine.verify_universal import exact_accessories, verify_result
    data_max = sc["form"].get("max_items")
    check = verify_result(problem, result, max_items=data_max)
    bound = lower_bound_universal(problem)
    acc = exact_accessories(problem, result) if problem.spec.accessories else {}
    stats = result.stats
    row = {
        "scenario": sc["id"], "title": sc.get("title", ""), "method": method,
        "target": result.target, "coverage": result.coverage,
        "coverage_max_unlimited": stats.get("coverage_bound"),
        "coverage_max_source": stats.get("coverage_bound_source", "computed"),
        "coverage_max_exact": stats.get("coverage_bound_source") == "target" or bool(stats.get("pools_exact")),
        "fully_covered": result.fully_covered,
        "requirements": "; ".join(f"{r.label}: {r.achieved}/{r.required}" for r in result.requirements),
        "distinct_bases": check["distinct_bases"], "required_bases": problem.spec.outfits,
        "group_units": sum(r.achieved for r in result.requirements if r.kind not in ("total", "accessories")),
        "base_units": next((r.achieved for r in result.requirements if r.kind == "total"), 0),
        "items_total": len(result.items), "items_core": len(result.core_items),
        "items_accessories": len(result.accessory_items),
        "full_outfits": (stats.get("universality") or {}).get("full_outfits"),
        "max_items": data_max, "max_items_ok": check["max_items_ok"], "limit_reached": result.limit_reached,
        "rule_checks": check["rule_checks"], "rule_violations": check["rule_violations"],
        "variants_complete": check["variants_complete"], "variants_total": check["variants_total"],
        "verify_ok": check["ok"], "verify_problems": " | ".join(check["problems"]),
        "evaluation_exact": result.exact_evaluation,
        "lower_bound": bound["bound"], "lower_bound_assumptions": bound["assumptions_hold"],
        "gap_to_bound": len(result.items) - bound["bound"],
        "proven_minimal_items": proven_minimal(result, bound, verified=check["ok"]),
        "accessories_greedy_vs_exact": "; ".join(f"{g}: {v['greedy']} / {v['exact']} ({v['status']})"
                                                  for g, v in acc.items()),
        "seconds_median": round(statistics.median(times), 3), "seconds_all": " ".join(f"{t:.3f}" for t in times),
        "same_set_all_runs": stable,
        "timing": json.dumps(stats.get("timing", {}), ensure_ascii=False),
        "items": " ".join(str(i) for i in sorted(result.items)),
    }
    return row, {"verify": check, "lower_bound": bound, "accessories": acc, "notes": list(result.notes)}


def compare_objectives(new, prev):
    """Ціль із пріоритетом груп (групи -> основи) проти цілі одним числом f на тому самому сценарії.

    Результати порівнюються за лексикографічним порядком (групи, основи), далі за кількістю речей.
    """
    pn, pp = (new["group_units"], new["base_units"]), (prev["group_units"], prev["base_units"])
    if pn != pp:
        verdict = "нова краща за пріоритетом груп" if pn > pp else "попередня краща за пріоритетом груп (помилка)"
    elif new["items_total"] != prev["items_total"]:
        verdict = "однакове покриття, нова компактніша" if new["items_total"] < prev["items_total"] else \
            "однакове покриття, нова має більше речей"
    else:
        verdict = "однаковий результат за покриттям і кількістю речей"
    return {"new_groups_bases": pn, "previous_groups_bases": pp, "new_items": new["items_total"],
            "previous_items": prev["items_total"], "same_items": new["items"] == prev["items"],
            "new_fully_covered": new["fully_covered"], "previous_fully_covered": prev["fully_covered"],
            "verdict": verdict}


def compare(v3, base):
    """Компактність: різниця кількості речей лише за однакового покриття й без порушень обох результатів."""
    parts = lambda r: (r["group_units"], r["base_units"])     # noqa: E731
    if parts(v3) != parts(base):
        return None, f"різне покриття (групи/основи {parts(v3)} проти {parts(base)})"
    if not (v3["verify_ok"] and base["verify_ok"]):
        return None, "у результаті є невідповідності перевірки"
    return base["items_total"] - v3["items_total"], ""


# ---------------------------------------------------------------- точний перебір
def _exact_row(profile, data, subset, meta, cfg, log):
    """Одна мала задача: v3 і повний перебір на тій самій підмножині основного одягу.

    Нижня межа - для оцінки складності: якщо оптимум дорівнює межі, задача «легка» (мінімум очевидний з кількості
    речей). Тривіальна задача - оптимальне покриття 0. Кількість речей порівнюється лише за однакового покриття.
    """
    from .engine.bounds_universal import lower_bound_universal
    from .engine.exact import ExactUnavailable, exact_min
    from .engine.universal import solve_universal
    limit = cfg.get("max_items")
    problem = build_problem(profile, data, candidate_ids=subset)
    t0 = time.perf_counter()
    res = solve_universal(problem, max_items=limit)
    t_v3 = time.perf_counter() - t0
    v3_ev = problem.evaluate(res.core_items)
    bound = lower_bound_universal(problem)
    row = {**meta, "max_items": limit, "n_candidates": len(problem.core), "target": problem.target,
           "v3_items": len(res.core_items), "v3_coverage": v3_ev.coverage,
           "v3_cover_parts": "/".join(map(str, v3_ev.cover_key())), "v3_seconds": round(t_v3, 3),
           "lower_bound": bound["bound"], "lower_bound_assumptions": bound["assumptions_hold"]}
    t0 = time.perf_counter()
    try:
        best, info = exact_min(problem, max_subsets=cfg.get("max_subsets", 300_000), max_items=limit)
    except ExactUnavailable as exc:
        row.update(status=f"точний перебір недоступний: {exc}", trivial=None)
        log(f"  {meta['block']} {meta['run']}: {row['status']}")
        return row
    row.update(status="ok", exact_seconds=round(time.perf_counter() - t0, 3), subsets=info["subsets_checked"],
               exact_items=len(best.items), exact_coverage=best.coverage,
               exact_cover_parts="/".join(map(str, best.cover_key())),
               trivial=best.coverage == 0,
               optimum_full_coverage=best.coverage == problem.target,
               optimum_equals_bound=best.coverage == problem.target and len(best.items) == bound["bound"],
               same_coverage=v3_ev.cover_key() == best.cover_key())
    row["items_gap"] = len(res.core_items) - len(best.items) if row["same_coverage"] else None
    row["min_items_found"] = row["same_coverage"] and row["items_gap"] == 0
    row["full_key_equal"] = row["same_coverage"] and v3_ev.key() == best.key()
    # Помилка - якщо евристика «краща» за точний оптимум за повним ключем мети (так бути не може).
    row["error_v3_below_optimum"] = bool(v3_ev.key() < best.key())
    log(f"  {meta['block']} {meta['run']} ({meta['mode']}): v3 {row['v3_items']} речей, оптимум {row['exact_items']}, "
        f"межа {row['lower_bound']}, покриття {row['v3_coverage']}/{row['exact_coverage']} з {row['target']}"
        + (" - тривіальна" if row["trivial"] else ""))
    return row


def exact_instances(profile, cfg, rng, log, block="easy"):
    """Формування малих задач без обов'язкових аксесуарів для порівняння з точним перебором.

    easy - підмножини з n речей:
        local - речі капсули запропонованого методу, доповнені випадковими речами;
        random - випадкові придатні речі. Задачі без допустимих образів позначаються як тривіальні.

    hard - підмножини, що містять капсулу з повним покриттям, сформовану методом v3 або baseline
        на всьому гардеробі, та доповнені випадковими придатними речами до n.
        Повне покриття вимог гарантовано досяжне.

    limited - підмножини типу hard з обмеженням кількості речей cfg["max_items"].
        Запропонований метод порівнюється з точним перебором за однакового обмеження
        та лексикографічного порядку покриття (GROUPS_FIRST).

    Підмножини формуються генератором rng із фіксованим seed.
    """
    from .engine.baseline_universal import solve_baseline
    from .engine.universal import solve_universal
    data = scenario_form({"id": f"exact-{block}", "form": cfg["form"]})
    if data.get("accessories"):
        raise ExperimentError("Задачі точного перебору задаються без обов'язкових аксесуарів.")
    full = build_problem(profile, data)
    usable = sorted(i.id for i in full.core if any(full.item_usable(k, i) for k in range(len(full.needs))))
    n = cfg["n_items"]
    anchors = {}
    for name in (cfg.get("anchors") or ["v3"]):
        res = (solve_universal if name == "v3" else solve_baseline)(build_problem(profile, data))
        anchors[name] = (sorted(res.core_items), res.fully_covered)
    rows = []
    for r in range(cfg["runs"]):
        if block in ("hard", "limited"):
            names = list(anchors)
            name = names[r % len(names)]
            anchor, covered = anchors[name]
            if not covered:
                rows.append({"block": block, "run": r + 1, "mode": f"anchor-{name}",
                             "status": "якір не дає повного покриття на всьому гардеробі: задачу не побудовано"})
                log(f"  {block} {r + 1}: {rows[-1]['status']}")
                continue
            size = max(n, len(anchor) + cfg.get("min_distractors", 2))
            extra = [i for i in usable if i not in anchor]
            subset = anchor + rng.sample(extra, min(len(extra), size - len(anchor)))
            mode = f"anchor-{name}"
        else:
            mode = "local" if r % 2 == 0 else "random"
            anchor = anchors["v3"][0]
            if mode == "local":
                extra = [i for i in usable if i not in anchor]
                subset = list(anchor[:n]) + rng.sample(extra, max(0, min(len(extra), n - min(n, len(anchor)))))
            else:
                subset = rng.sample(usable, min(n, len(usable)))
        rows.append(_exact_row(profile, data, subset, {"block": block, "run": r + 1, "mode": mode}, cfg, log))
    return rows


# ---------------------------------------------------------------- порівняння з попереднім прогоном
COMPARED = ("target", "coverage", "fully_covered", "requirements", "distinct_bases", "items_total", "items_core",
            "items_accessories", "full_outfits", "rule_violations", "verify_ok", "items")


def compare_runs(previous_csv, rows) -> dict:
    """Чи збігаються з попереднім runs.csv вибрані речі, покриття, вимоги й перевірка (час не порівнюється)."""
    with open(previous_csv, encoding="utf-8-sig", newline="") as fh:
        old = {(r["scenario"], r["method"]): r for r in csv.DictReader(fh, delimiter=";")}
    out, same = [], True
    for r in rows:
        prev = old.get((r["scenario"], r["method"]))
        if prev is None:
            out.append({"scenario": r["scenario"], "method": r["method"], "status": "немає в попередньому прогоні"})
            continue
        diffs = [f for f in COMPARED if f in prev and str(r[f]) != prev[f]]
        same = same and not diffs
        out.append({"scenario": r["scenario"], "method": r["method"], "status": "збігається" if not diffs else
                    "РІЗНИТЬСЯ", "fields": ", ".join(diffs),
                    "seconds_before": prev.get("seconds_median"), "seconds_after": r["seconds_median"]})
    return {"same": same, "rows": out}


# ---------------------------------------------------------------- запис
def write_csv(path, rows):
    """CSV з роздільником «;»; стовпці - об'єднання ключів рядків у порядку появи. Порожній список не записується."""
    if not rows:
        return
    fields = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, delimiter=";")
        w.writeheader()
        w.writerows(rows)


def summarize_exact(exact_rows):
    """Підсумок точного перебору за блоками; показники якості рахуються лише для нетривіальних задач."""
    out = {}
    for block in sorted({r.get("block", "easy") for r in exact_rows}):
        rows = [r for r in exact_rows if r.get("block", "easy") == block]
        ok = [r for r in rows if r.get("status") == "ok"]
        nontrivial = [r for r in ok if not r["trivial"]]
        same = [r for r in nontrivial if r["same_coverage"]]
        out[block] = {
            "instances": len(rows), "solved_exactly": len(ok), "not_built_or_unavailable": len(rows) - len(ok),
            "trivial_excluded": len(ok) - len(nontrivial), "nontrivial": len(nontrivial),
            "optimum_full_coverage": sum(1 for r in nontrivial if r["optimum_full_coverage"]),
            "optimum_above_lower_bound": sum(1 for r in nontrivial if r["optimum_full_coverage"]
                                             and not r["optimum_equals_bound"]),
            "same_coverage": len(same),
            "min_items_found": sum(1 for r in same if r["min_items_found"]),
            "full_key_equal": sum(1 for r in same if r["full_key_equal"]),
            "items_gap_mean": round(statistics.mean(r["items_gap"] for r in same), 3) if same else None,
            "items_gap_max": max((r["items_gap"] for r in same), default=None),
            "errors_v3_below_optimum": sum(1 for r in same if r["error_v3_below_optimum"]),
        }
    return out


def summarize(rows, comparisons, exact_rows):
    """Підсумок блоків А-В і допоміжних показників для summary.json."""
    v3 = [r for r in rows if r["method"] == "v3"]
    return {
        "A_correctness": {
            "runs": len(rows), "rule_checks": sum(r["rule_checks"] for r in rows),
            "rule_violations": sum(r["rule_violations"] for r in rows),
            "verify_failed": [f"{r['scenario']}/{r['method']}" for r in rows if not r["verify_ok"]],
            "max_items_violated": [f"{r['scenario']}/{r['method']}" for r in rows if not r["max_items_ok"]],
            "v3_fully_covered": [r["scenario"] for r in v3 if r["fully_covered"]],
            "v3_not_fully_covered": [r["scenario"] for r in v3 if not r["fully_covered"]],
            "v3_seconds_max": max((r["seconds_median"] for r in v3), default=None),
        },
        "B_compactness": comparisons,
        "C_heuristic": summarize_exact(exact_rows),
        "auxiliary": {
            "proven_minimal_items": [r["scenario"] for r in v3 if r["proven_minimal_items"]],
            "gap_to_bound": {r["scenario"]: r["gap_to_bound"] for r in v3},
        },
    }


# ---------------------------------------------------------------- головна функція
def run(profile, scenarios, out_dir, *, repeats=3, exact_cfg=None, seed=42, log=print, compare_with=None):
    """Виконання експерименту з поверненням підсумкових результатів із summary.json.

    exact_cfg - параметри необов'язкових блоків точного перебору: easy, hard, limited.
    out_dir - нова або порожня папка для збереження результатів.

    Вихідні файли: runs.csv, exact.csv, scenarios.json (параметри експерименту), summary.json.
    За наявності compare_with додатково створюється compare_previous.csv.

    Якщо стан БД після експерименту відрізняється від початкового, після збереження файлів
    генерується виняток ExperimentError.
    """
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise ExperimentError(f"Тека {out} уже містить файли: попередні результати не перезаписуються.")
    out.mkdir(parents=True, exist_ok=True)
    before = db_snapshot(profile)
    rows, details, comparisons, exact_rows, objectives = [], {}, {}, [], {}
    started = datetime.now().isoformat(timespec="seconds")
    with read_only_transaction():
        for sc in scenarios:
            data = scenario_form(sc)
            log(f"{sc['id']}: {sc.get('title', '')}")
            pair = {}
            methods = ("v3", "baseline") + (("v3_prev",) if sc.get("previous_objective") else ())
            for method in methods:
                problem, result, times, stable = run_method(profile, data, method, repeats)
                row, det = method_row(sc, method, problem, result, times, stable)
                rows.append(row)
                details[f"{sc['id']}/{method}"] = det
                pair[method] = row
                log(f"  {method}: речей {row['items_total']}, покриття {row['coverage']}/{row['target']}, "
                    f"порушень {row['rule_violations']}, {row['seconds_median']} с")
            diff, reason = compare(pair["v3"], pair["baseline"])
            comparisons[sc["id"]] = {"comparable": diff is not None, "baseline_minus_v3_items": diff,
                                     "reason": reason}
            if "v3_prev" in pair:
                objectives[sc["id"]] = compare_objectives(pair["v3"], pair["v3_prev"])
        for block, cfg in (exact_cfg or {}).items():
            if cfg and cfg.get("runs"):
                log(f"Точний перебір, блок {block}:")
                exact_rows += exact_instances(profile, cfg, random.Random(seed), log, block=block)
    after = db_snapshot(profile)
    unchanged = before == after
    comparison = compare_runs(compare_with, rows) if compare_with else None
    write_csv(out / "runs.csv", rows)
    if comparison is not None:
        write_csv(out / "compare_previous.csv", comparison["rows"])
    write_csv(out / "exact.csv", exact_rows)
    (out / "scenarios.json").write_text(json.dumps({"scenarios": scenarios, "exact": exact_cfg, "repeats": repeats,
                                                    "seed": seed}, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {"started": started, "finished": datetime.now().isoformat(timespec="seconds"),
               "profile_id": profile.pk, "read_only_transaction": connection.vendor == "postgresql",
               "database_unchanged": unchanged, "db_before": before, "db_after": after,
               "same_as_previous": None if comparison is None else comparison["same"],
               "previous_runs": str(compare_with) if compare_with else None,
               **summarize(rows, comparisons, exact_rows), "D_objective_new_vs_previous": objectives,
               "details": details}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    if not unchanged:
        raise ExperimentError("Стан бази після експерименту відрізняється від початкового (див. summary.json).")
    return summary
