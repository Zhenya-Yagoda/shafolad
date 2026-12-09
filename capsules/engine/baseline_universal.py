"""Базовий метод формування капсули для експериментального порівняння.

Капсула формується об'єднанням речей вибраних образів без оптимізації їх спільного використання:
1) для кожної групи вимог вибираються m_g найкращих допустимих образів з основами, яких ще немає у виборі;
2) вибір доповнюється до N різних основ образами головної ситуації почергово за погодними умовами;
3) речі вибраних образів об'єднуються в капсульний набір.

Образи впорядковуються за тими самими критеріями, що й у запропонованому методі: м'якими ключами
доречності, далі логітом моделі C. Вибір враховує вже відібрані основи та обмеження кількості речей.
Образи, додавання яких призведе до перевищення обмеження, пропускаються.

Локальне покращення та вилучення зайвих речей не виконуються. Базовий метод замінює етап пошуку
основного одягу (universal_search) у solve_universal. Добір аксесуарів, перевірка вимог і формування
результату залишаються однаковими, що забезпечує порівняння саме стратегій вибору речей.
"""
from __future__ import annotations

from contextlib import contextmanager


def _ids(outfit):
    """Множина id речей образу."""
    return frozenset(i.id for i in outfit.candidate.items)


def _ranked(problem, pools, contexts):
    """Образи кількох пар умов одним списком у порядку пулу (м'які ключі, логіт C), без повторів образу."""
    rows, seen = [], set()
    for k in contexts:
        for pos, o in enumerate(pools[k]):
            key = (o.candidate.structure, _ids(o))
            if key in seen:
                continue
            seen.add(key)
            rows.append(((problem.soft_cached(k, o.candidate), -o.logit, pos, k), o))
    rows.sort(key=lambda r: r[0])
    return [o for _, o in rows]


def baseline_search(problem, pools, cap, *, local=True, move_pool=None):           # noqa: ARG001 - сигнатура пошуку
    """Повертає (набір речей основного одягу, оцінка тим самим problem.evaluate).

    Сигнатура збігається з universal_search; local і move_pool не використовуються.
    """
    chosen, S = set(), set()

    def take(outfits, count):
        taken = 0
        for o in outfits:
            if taken >= count:
                break
            base = problem.base_of(o.candidate)
            if base in chosen:
                continue
            ids = _ids(o)
            if len(S | ids) > cap:
                continue
            chosen.add(base)
            S.update(ids)
            taken += 1

    for g in problem.groups:
        take(_ranked(problem, pools, sorted(g.contexts)), g.minimum)
    main = [problem.ctx_index[(0, wi)] for wi in range(len(problem.spec.conditions))]
    ranked = [_ranked(problem, pools, [k]) for k in main]
    progress = True
    while len(chosen) < problem.spec.outfits and progress:          # по черзі за погодними умовами
        progress = False
        for lst in ranked:
            if len(chosen) >= problem.spec.outfits:
                break
            before = len(chosen)
            take(lst, 1)
            progress = progress or len(chosen) > before
    S = frozenset(S)
    return S, problem.evaluate(S)


@contextmanager
def baseline_mode():
    """Тимчасово підставляє baseline_search у solve_universal (лише в межах блоку; код пошуку не змінюється)."""
    from . import universal
    original = universal.universal_search
    universal.universal_search = baseline_search
    try:
        yield
    finally:
        universal.universal_search = original


def solve_baseline(problem, *, max_items=None):
    """Капсула базовим методом із тими самими аксесуарами, перевіркою вимог і поданням результату."""
    from .universal import solve_universal
    with baseline_mode():
        return solve_universal(problem, max_items=max_items)
