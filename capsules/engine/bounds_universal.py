"""Нижня межа кількості речей капсули для повного виконання вимог (для експериментів).

Нижня межа складається з таких доданків:
1) основа: t верхів, b низів і d предметів суцільного одягу дають не більше t·b + d різних основ.
   Для N різних основ визначається min(t + b + d) за умови t·b + d ≥ N серед предметів,
   придатних хоча б в одній парі умов. Для K особливих виходів межа обчислюється аналогічно
   серед придатних для них предметів. Використовується більша з двох меж;
2) взуття: 1, якщо всі структури образів передбачають взуття;
3) верхній одяг: 1, якщо існує група вимог, у всіх парах умов якої верхній шар обов'язковий;
4) аксесуари: по одному предмету на кожну обов'язкову групу.

Припущення:
- основа кожної структури складається з верху й низу або суцільного одягу;
- предмет не має кількох ролей основи;
- предмети основи не виконують ролей верхнього одягу та взуття.

За порушення відповідного припущення пов'язані з ним доданки обнуляються.
Межа не враховує всіх обмежень сумісності та потреби в різних речах для різних погодних умов,
тому може бути меншою за досяжний мінімум.

Збіг кількості речей із нижньою межею за повного покриття, точної оцінки фінального набору
та успішної перевірки результату підтверджує мінімальність кількості речей.
"""
from __future__ import annotations

BASE = ("top", "bottom", "full_body")


def min_base_items(m, n_top, n_bottom, n_full):
    """Мінімум t + b + d за умови t·b + d ≥ m та обмежень:
    0 ≤ t ≤ n_top, 0 ≤ b ≤ n_bottom, 0 ≤ d ≤ n_full.

    Перебираються значення d, а за m > d також t > 0, для яких b = ⌈(m - d) / t⌉.
    Якщо m основ забезпечуються суцільним одягом, додатковий верх і низ не потрібні.
    Повертає None, якщо необхідну кількість основ отримати неможливо.
    """
    if m <= 0:
        return 0
    best = None
    for d in range(min(m, n_full) + 1):
        rest = m - d
        if rest == 0:
            cand = d
        else:
            cand = None
            for t in range(1, n_top + 1):
                b = -(-rest // t)
                if b <= n_bottom and (cand is None or t + b + d < cand):
                    cand = t + b + d
        if cand is not None and (best is None or cand < best):
            best = cand
    return best


def lower_bound_universal(problem):
    """Нижня межа для задачі problem: сума доданків основи, взуття, верхнього одягу й аксесуарів.

    Повертає також доданки окремо, ознаку виконання припущень і примітки про обнулені доданки.
    """
    n_ctx = len(problem.needs)
    notes = []
    struct = problem.rules.structure.structures
    shapes_ok = all({"top", "bottom"} <= set(r) and "full_body" not in r or
                    "full_body" in r and not ({"top", "bottom"} & set(r)) for r in struct.values())
    multi_base = [i.id for i in problem.core if len(set(i.roles) & set(BASE)) > 1]
    mixed = [i.id for i in problem.core if set(i.roles) & set(BASE) and set(i.roles) & {"outer", "shoes"}]
    if not shapes_ok:
        notes.append("є структура з іншою основою: доданок основи = 0")
    if multi_base:
        notes.append(f"речі з кількома ролями основи ({len(multi_base)}): доданок основи = 0")
    if mixed:
        notes.append(f"речі, що бувають і основою, і верхнім одягом/взуттям ({len(mixed)}): доданки взуття й "
                     "верхнього одягу = 0")

    def base_need(m, contexts):
        def count(role):
            return sum(1 for i in problem.core if role in i.roles and any(problem.item_usable(k, i) for k in contexts))
        return min_base_items(m, count("top"), count("bottom"), count("full_body"))

    base = 0
    if shapes_ok and not multi_base:
        need_n = base_need(problem.spec.outfits, range(n_ctx))
        dressy = [g for g in problem.groups if g.kind == "dressy"]
        need_k = base_need(dressy[0].minimum, sorted(dressy[0].contexts)) if dressy else 0
        if need_n is None or need_k is None:
            notes.append("з наявних речей не скласти потрібної кількості різних основ: повне покриття неможливе")
        base = max(need_n or 0, need_k or 0)
    shoes_ok = all("shoes" in r for r in struct.values())
    shoes = 1 if shoes_ok and not mixed and n_ctx else 0
    outer_needed = any(all("outer" in set(problem.need_ctx[k].constraints.require_slots) for k in g.contexts)
                       for g in problem.groups)
    outer = 1 if outer_needed and not mixed else 0
    acc = len(set(problem.spec.accessories))
    return {"bound": base + shoes + outer + acc, "base_items": base, "shoes": shoes, "outer": outer,
            "accessory_groups": acc, "assumptions_hold": shapes_ok and not multi_base and not mixed, "notes": notes}


def proven_minimal(result, bound, *, verified=True) -> bool:
    """Чи доведено мінімальність кількості речей.

    Умови: (1) межа коректна - вона є нижньою межею за побудовою, а порушені припущення лише обнуляють
    відповідні доданки; (2) повне покриття; (3) фінальний набір оцінено точно (повний перебір його образів,
    а не вибірка) і (4) перевірка результату пройдена; (5) кількість речей дорівнює межі. Вибірка в пулах пошуку
    на доказ не впливає: вона визначає лише, які образи бачив пошук, а межа й перевірка фінального набору від
    пулів не залежать.
    """
    return bool(verified and result.fully_covered and result.exact_evaluation
                and len(result.items) == bound["bound"])
