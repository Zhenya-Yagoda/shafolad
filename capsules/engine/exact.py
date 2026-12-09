"""Точний метод для малих задач: повний перебір наборів основного одягу.

Знаходить найменший набір із максимально можливим покриттям, а серед них - найкращий за м'якими порушеннями й
сумісністю. Працює лише якщо: (1) генератор перебрав образи всіх кандидатів повністю (exhaustive); (2) кількість
наборів не перевищує max_subsets. Інакше - ExactUnavailable, без підміни наближеним розв'язком. Аксесуари не входять.
"""
from __future__ import annotations

from itertools import combinations
from math import comb


class ExactUnavailable(Exception):
    """Точний перебір неможливий (вибірка образів або забагато наборів); наближений розв'язок не підставляється."""
    pass


def exact_min(problem, *, max_subsets=300_000, max_items=None):
    """Точний оптимум перебором наборів основного одягу; повертає (оцінка, статистика перебору).

    Кандидати - речі, придатні хоча б для однієї потреби. Без max_items: набори перебираються за зростанням
    розміру, і повертається найкращий за ключем мети серед найменших наборів, що досягають покриття всієї
    множини кандидатів. З max_items: найкращий за повним ключем мети серед усіх наборів розміром не більше max_items.
    Образи підмножини беруться з образів усіх кандидатів за бітовою маскою складу (без повторної генерації).
    """
    ids = sorted(i.id for i in problem.core if any(problem.item_usable(k, i) for k in range(len(problem.needs))))
    outs, exhaustive = problem.outfits_of(ids)
    if not exhaustive:
        raise ExactUnavailable("генератор не перебрав образи кандидатів повністю (вибірка)")
    pos = {i: k for k, i in enumerate(ids)}
    data = [(sum(1 << pos[i.id] for i in o.candidate.items), o) for o in outs]
    target = problem.evaluate(ids, outfits=outs, exact=True).cover_key()
    checked = 0
    if max_items is not None:
        # Точний оптимум за ліміту речей: найкращий за повним ключем мети (покриття - першим) серед усіх наборів
        # розміром не більше max_items.
        best = None
        for size in range(0, min(max_items, len(ids)) + 1):
            if checked + comb(len(ids), size) > max_subsets:
                raise ExactUnavailable(f"забагато наборів для повного перебору (понад {max_subsets})")
            for c in combinations(range(len(ids)), size):
                checked += 1
                mask = sum(1 << j for j in c)
                sub = [o for m, o in data if m & ~mask == 0]
                e = problem.evaluate([ids[j] for j in c], outfits=sub, exact=True)
                if best is None or e.key() < best.key():
                    best = e
        return best, {"candidates": len(ids), "subsets_checked": checked, "max_coverage": target,
                      "max_items": max_items}
    for size in range(0, len(ids) + 1):
        if checked + comb(len(ids), size) > max_subsets:
            raise ExactUnavailable(f"забагато наборів для повного перебору (понад {max_subsets})")
        best = None
        for c in combinations(range(len(ids)), size):
            checked += 1
            mask = sum(1 << j for j in c)
            sub = [o for m, o in data if m & ~mask == 0]
            e = problem.evaluate([ids[j] for j in c], outfits=sub, exact=True)
            if e.cover_key() == target and (best is None or e.key() < best.key()):
                best = e
        if best is not None:
            return best, {"candidates": len(ids), "subsets_checked": checked, "max_coverage": target}
    raise ExactUnavailable("не знайдено")
