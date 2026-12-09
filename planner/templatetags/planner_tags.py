"""Формує дані дошки образу для карток календаря.
Унікальний ідентифікатор елемента (sl-board-data-{ідентифікатор}) та підпис заголовка розділено,
щоб відображати зрозумілий користувачу текст замість технічного ключа.
"""
from django import template
from django.urls import reverse
from django.utils.html import json_script

register = template.Library()


@register.simple_tag
def planner_board_data(outfit, venue_key, element_id, caption):
    """JSON-дані дошки образу для картки: речі з фото й ролями, місце (venue_key), підпис caption."""
    from outfit_visualization.templatetags.visualization_tags import _group_and_code
    items = []
    for part in outfit.items:
        item = part.item
        group, code = _group_and_code(item)
        items.append({
            "id": item.pk, "role": part.role, "role_label": part.role_label, "removable": bool(part.removable),
            "name": item.subcategory.name, "code": code, "group": group,
            "photo": reverse("wardrobe:item_photo", args=[item.pk]), "processed": bool(item.processed_image),
            "detail": reverse("wardrobe:item_detail", args=[item.pk]),
        })
    return json_script({"rank": caption, "venue": venue_key or "", "items": items}, f"sl-board-data-{element_id}")


@register.simple_tag
def board_caption(day, separate, index):
    """«на 24 листопада», «на 24 листопада (окремий образ)», «на 24 листопада, альтернатива 2»."""
    from django.utils.dateformat import format as dformat
    text = "на " + dformat(day, "j E")
    if separate:
        text += " (окремий образ)"
    if index:
        text += f", альтернатива {index}"
    return text


@register.simple_tag
def plan_board_caption(day, separate):
    """«на 24 листопада (підтверджений)», «на 24 листопада (окремий образ, підтверджений)»."""
    from django.utils.dateformat import format as dformat
    return "на " + dformat(day, "j E") + (" (окремий образ, підтверджений)" if separate else " (підтверджений)")
