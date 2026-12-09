"""Фільтр українських форм числівника для сторінки аналітики: {{ n|uk_plural:"річ,речі,речей" }}."""
from django import template

from ..analytics import plural

register = template.Library()


@register.filter
def uk_plural(value, forms):
    """forms - три форми через кому (для 1, для 2-4, для 5 і більше); нечислове значення отримує третю форму."""
    one, few, many = forms.split(",")
    try:
        return plural(int(value), one, few, many)
    except (TypeError, ValueError):
        return many
