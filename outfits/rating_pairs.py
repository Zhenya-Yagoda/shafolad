"""Формули парного порівняння оцінок користувача й ШІ (одне місце для сторінок користувача, адміністративної
статистики й CSV): outfit_genai.evaluation.statistics, capsules.ratings.ai_pairs, administration.stats.

Пара за критерієм - один оцінений результат, для якого є і бал користувача (знімок на момент запиту до ШІ), і бал
ШІ; пропуск чи «брак даних» - не 0, такий результат просто не входить у пари цього критерію. Усі показники
рахуються за однією й тією самою множиною пар:
- середня користувача й середня ШІ - середні за парами (не середнє середніх користувачів);
- середня абсолютна різниця - середнє |u - a| за парами (не |середня u - середня a|), у балах;
- частка й кількість пар із розбіжністю не більше 1 бала; частка точних збігів - для CSV і сумісності.
"""
from __future__ import annotations


def summarize(pairs) -> dict:
    """pairs - ітерабельне (бал користувача, бал ШІ); пари з порожнім балом відкидаються."""
    pairs = [(u, a) for u, a in pairs if u is not None and a is not None]
    n = len(pairs)
    if not n:
        return {"n": 0, "user_avg": None, "ai_avg": None, "mae": None, "exact": None, "within1": None,
                "within1_n": 0}
    within1 = sum(abs(u - a) <= 1 for u, a in pairs)
    return {"n": n,
            "user_avg": sum(u for u, _ in pairs) / n,
            "ai_avg": sum(a for _, a in pairs) / n,
            "mae": sum(abs(u - a) for u, a in pairs) / n,
            "exact": sum(u == a for u, a in pairs) / n,
            "within1": within1 / n,
            "within1_n": within1}


def by_criteria(records, criteria, user_of, ai_of) -> list[dict]:
    """[{name, n, user_avg, ...}] для кожного критерію: user_of(запис, назва) і ai_of(запис, назва) - бали пари."""
    return [{"name": name, **summarize((user_of(r, name), ai_of(r, name)) for r in records)} for name in criteria]
