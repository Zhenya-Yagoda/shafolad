"""Невеликі текстові фільтри сторінок капсул: українські форми множини й лічильники для підсумку."""
from django import template

register = template.Library()


def uk_form(n, one, few, many):
    """Форма слова для числа: one (1, 21…), few (2-4, 22-24…), many (0, 5-20…)."""
    n = abs(int(n or 0))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


@register.filter
def uk_plural(n, forms):
    """{{ 5|uk_plural:"річ,речі,речей" }} -> «5 речей»."""
    one, few, many = forms.split(",")
    return f"{n} {uk_form(n, one, few, many)}"


@register.filter
def uk_in(n, forms):
    """Місцевий відмінок: {{ 3|uk_in:"образі,образах" }} -> «у 3 образах», 1 -> «у 1 образі»."""
    one, many = forms.split(",")
    n = int(n or 0)
    return f"у {n} {one if n % 10 == 1 and n % 100 != 11 else many}"


@register.filter
def kits_count(outfits):
    """Кількість показаних комплектів (усіх варіантів усіх образів)."""
    return sum(len(o.variants) for o in outfits or [])
