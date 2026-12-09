"""Локальне покращення набору речей капсули: вилучення зайвих речей без втрати покриття й обмін «річ на річ».

Використовується пошуком капсули v3 (engine/universal.py).
"""
from __future__ import annotations

MAX_PASSES = 3       # проходів локального покращення


def improve(problem, S, ev, swap_ids, max_passes=MAX_PASSES):
    """Вилучення зайвих речей без втрати покриття; обмін «річ на річ», якщо мета покращується.

    Річ вилучається, якщо покриття не зменшується (за пріоритету "context" - ще й м'які ключі не погіршуються).
    Обмін: перша річ із swap_ids, заміна якою строго покращує ключ мети. Не більше max_passes проходів; зупинка,
    якщо за прохід нічого не змінилося.
    """
    for _ in range(max_passes):
        changed = False
        for i in sorted(S):
            if i not in S:
                continue
            e = problem.evaluate(S - {i})
            if e.cover_key() >= ev.cover_key() and (problem.priority != "context" or e.soft <= ev.soft):
                S, ev, changed = S - {i}, e, True
        for i in sorted(S):
            if i not in S:
                continue
            for j in swap_ids:
                if j in S:
                    continue
                T = (S - {i}) | {j}
                e = problem.evaluate(T)
                if e.key() < ev.key():
                    S, ev, changed = T, e, True
                    break
        if not changed:
            break
    return S, ev
