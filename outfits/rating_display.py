"""Подання особистої статистики оцінок для сторінок «Оцінки образів» і «Оцінені капсули» (спільні шаблони
templates/includes/rating_stats.html і rating_ai_compare.html). Нічого не обчислює заново: лише готує
вже пораховані показники (outfits.ratings.statistics, capsules.ratings.statistics, outfit_genai) до показу -
ширину смуг (цілі відсотки, щоб CSS не залежав від локалі) і порядок рядків.

- розподіл загальних оцінок: смуга = частка відповідей із цим балом серед усіх оцінок;
- середні оцінки: спільна шкала до 5 балів; критерій без відповідей - без середнього (не 0);
- порівняння з ШІ: лише пари, де є обидва бали за критерієм (бали користувача - на момент запиту до ШІ).
"""
from __future__ import annotations

SCALE_MAX = 5


def _pct(value, whole):
    """Ціла частка у відсотках (0-100) для ширини смуги; без даних - 0."""
    if not whole or value is None:
        return 0
    return max(0, min(100, round(value / whole * 100)))


def average_row(label, avg, n):
    """Рядок середньої оцінки; без відповідей середня не показується (None, а не 0)."""
    has = bool(n) and avg is not None
    return {"label": label, "avg": avg if has else None, "n": n or 0, "pct": _pct(avg, SCALE_MAX) if has else 0}


def stats_block(*, total, overall_avg, high, distribution, criteria, groups, total_label, groups_title,
                count_forms):
    """Дані блоку статистики для спільного шаблону.

    distribution - [(бал, кількість)] від 5 до 1; criteria - [(назва, середня, відповідей)] без загальної;
    groups - [(назва, середня загальна, оцінок)], порожні групи не показуються.
    """
    return {
        "total": total, "overall_avg": overall_avg if total else None, "high": high,
        "total_label": total_label, "groups_title": groups_title, "count_forms": count_forms,
        "distribution": [{"stars": s, "n": n, "pct": _pct(n, total)} for s, n in distribution],
        "criteria": [average_row(label, avg, n) for label, avg, n in criteria],
        "groups": [average_row(label, avg, n) for label, avg, n in groups if n],
    }


def ai_block(criteria, *, subject, not_assessable=0):
    """criteria - [(назва, пар, середня користувача, середня ШІ)] для тих самих пар. None - порівнювати нічого."""
    rows = [{"label": label, "n": n, "user": average_row("", user_avg, n), "ai": average_row("", ai_avg, n)}
            for label, n, user_avg, ai_avg in criteria]
    if not any(r["n"] for r in rows):
        return None
    return {"rows": rows, "subject": subject, "not_assessable": not_assessable}


def outfit_ai_block(stats):
    """outfit_genai.evaluation.statistics: середні вже пораховано за спільними парами; різниці й частки збігів
    (mae, exact, within1) лишаються у функції для адміністративної аналітики, але тут не показуються."""
    if not stats:
        return None
    return ai_block([(c["label"], c["n"], c["user_avg"], c["ai_avg"]) for c in stats["criteria"]],
                    subject="образу", not_assessable=stats.get("not_assessable", 0))
