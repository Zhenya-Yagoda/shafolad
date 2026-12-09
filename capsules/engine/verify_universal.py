"""Перевірка результату капсули й точний добір аксесуарів – лише для експериментів.

verify_result перераховує вимоги з показаних комплектів і перевіряє кожен зарахований комплект функцією
violations() правил за умовами використання одягу. Це окрема реалізація правил (не фільтри генератора, якими
користується пошук),
тож перевірка частково незалежна: правила ті самі, але код інший. Повністю незалежну частину дають контрольні
тести з наперед відомими допустимими й недопустимими образами (tests_experiments_v3.py).
"""
from __future__ import annotations

from itertools import combinations
from math import comb

BASE = ("top", "bottom", "full_body")


def candidate_of(problem, outfit_roles, accessory_ids=()):
    """Образ генератора з пар (річ, роль) і аксесуарів; структура A, якщо є низ, інакше B."""
    from outfits.engine import outfit_generator as og
    items = [problem.items[i] for i, _ in outfit_roles] + [problem.items[a] for a in accessory_ids]
    roles = [r for _, r in outfit_roles] + ["accessory"] * len(accessory_ids)
    structure = "A" if "bottom" in roles else "B"
    return og.Candidate(structure, tuple(items), tuple(roles))


def context_violations(constraints, cand) -> list:
    """Порушення правил окремою реалізацією (Constraints.violations) і відсутні обов'язкові ролі образу."""
    out = list(constraints.violations(cand))
    missing = set(constraints.require_slots) - set(cand.roles)
    if missing:
        out.append("бракує обов'язкових слотів: " + ", ".join(sorted(missing)))
    return out


def verify_result(problem, result, *, max_items=None) -> dict:
    """Повертає лічильники й перелік знайдених невідповідностей (порожній перелік – усе узгоджено).

    Для кожного повного комплекту в кожній зарахованій парі умов перевіряються всі набори правил потреби
    (для умови прогнозу - обидві точки), наявність аксесуарів обов'язкових груп і те, що всі речі входять у
    капсулу. Далі перераховуються різні основи, виконання кожної групи вимог і покриття та порівнюються з
    показаними, а також перевіряється ліміт речей.
    """
    problems = []
    rule_checks = rule_violations = 0
    counted = []
    for n, o in enumerate(result.outfits):
        covered = set()
        for v in o.variants:
            if not v.complete:
                continue
            for k in v.contexts:
                rule_checks += 1
                cand = candidate_of(problem, v.outfit_roles, v.accessory_ids)
                viol = [v for con in problem.need_ctx[k].all_constraints for v in context_violations(con, cand)]
                if viol:
                    rule_violations += 1
                    problems.append(f"образ {n + 1}, контекст {k}: {'; '.join(viol)}")
                groups = {problem.items[a].accessory_group for a in v.accessory_ids}
                lack = set(problem.spec.accessories) - groups
                if lack:
                    problems.append(f"образ {n + 1}, контекст {k}: немає аксесуарів груп {sorted(lack)}")
                covered.add(k)
                if not {i for i, _ in v.outfit_roles} | set(v.accessory_ids) <= set(result.items):
                    problems.append(f"образ {n + 1}: у комплекті є річ поза капсулою")
        if covered:
            counted.append((o, covered))
    bases = [frozenset(i for i, r in o.outfit_roles if r in BASE) for o, _ in counted]
    if len(set(bases)) != len(bases):
        problems.append("зараховані образи мають однакові основи")
    total = min(len(set(bases)), problem.spec.outfits)
    reported = {r.kind: r for r in result.requirements}
    recount = {"total": total}
    if reported.get("total") and reported["total"].achieved != total:
        problems.append(f"кількість різних основ: показано {reported['total'].achieved}, перераховано {total}")
    group_status = []
    for gi, g in enumerate(problem.groups):
        achieved = min(sum(1 for _, cov in counted if cov & g.contexts), g.minimum)
        group_status.append((g.label, g.minimum, achieved))
        shown = [r for r in result.requirements if r.label == g.label]
        if shown and shown[0].achieved != achieved:
            problems.append(f"вимога «{g.label}»: показано {shown[0].achieved}, перераховано {achieved}")
    recount_coverage = total + sum(a for _, _, a in group_status)
    if recount_coverage != result.coverage:
        problems.append(f"покриття: показано {result.coverage}, перераховано {recount_coverage}")
    if max_items is not None and len(result.items) > max_items:
        problems.append(f"перевищено ліміт речей: {len(result.items)} > {max_items}")
    variants = [v for o in result.outfits for v in o.variants]
    return {"rule_checks": rule_checks, "rule_violations": rule_violations, "distinct_bases": len(set(bases)),
            "requirements_recount": group_status, "coverage_recount": recount_coverage,
            "variants_total": len(variants), "variants_complete": sum(1 for v in variants if v.complete),
            "max_items_ok": max_items is None or len(result.items) <= max_items,
            "problems": problems, "ok": not problems}


def exact_accessories(problem, result, *, max_subsets=200_000) -> dict:
    """Для зафіксованих комплектів результату: найменша кількість аксесуарів кожної обов'язкової групи, за якої
    кожна пара (комплект, пара умов), що допускає хоч один аксесуар групи, отримує допустимий аксесуар.

    Точна задача покриття множин перебором наборів за зростанням розміру (не більше max_subsets наборів, інакше
    status = "unavailable"). Порівнюється з жадібним добором тієї самої групи. Основний одяг не змінюється.
    """
    out = {}
    for g in sorted(set(problem.spec.accessories)):
        cands = [a for a in problem.accessories if a.accessory_group == g]
        pairs = []
        for o in result.outfits:
            for v in o.variants:
                core = tuple((i, r) for i, r in v.outfit_roles)
                for k in v.contexts:
                    pairs.append((k, core))
        pairs = list(dict.fromkeys(pairs))
        ok = {a.id: {j for j, (k, core) in enumerate(pairs)
                     if problem.admissible(k, problem.with_accessory(candidate_of(problem, core), a))} for a in cands}
        coverable = set().union(*ok.values()) if ok else set()
        greedy = sorted({a for o in result.outfits for v in o.variants for a in v.accessory_ids
                         if problem.items[a].accessory_group == g})
        greedy_cover = set().union(*(ok.get(a, set()) for a in greedy)) if greedy else set()
        best, checked, status = None, 0, "exact"
        for size in range(0, len(cands) + 1):
            if checked + comb(len(cands), size) > max_subsets:
                status = "unavailable"
                break
            for combo in combinations(cands, size):
                checked += 1
                cover = set().union(*(ok[a.id] for a in combo)) if combo else set()
                if cover == coverable:
                    best = [a.id for a in combo]
                    break
            if best is not None:
                break
        out[g] = {"pairs": len(pairs), "coverable_pairs": len(coverable), "greedy": len(greedy),
                  "greedy_covers_all": greedy_cover >= coverable, "exact": len(best) if best is not None else None,
                  "status": status}
    return out
