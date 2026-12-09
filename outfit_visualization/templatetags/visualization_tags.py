"""Дані для дошки образу: лише те, що вже є в результаті підбору (речі, ролі, removable, місце)."""
from django import template
from django.urls import reverse
from django.utils.html import json_script

register = template.Library()


def _group_and_code(item):
    """Група аксесуара й код підкатегорії з правил підбору; без них дошка бере типові розміри ролі."""
    try:
        from outfits.services.items import spec_for
        spec = spec_for(item)
    except Exception:  # noqa: BLE001 - модуль не повинен ламати картку образу
        spec = None
    return (spec.accessory_group or "", spec.code) if spec else ("", "")


@register.simple_tag
def outfit_board_data(outfit, venue_key, rank):
    """JSON-дані дошки для картки образу (<script id="sl-board-data-{rank}">): речі, ролі, знімні шари й місце."""
    items = []
    for part in outfit.items:
        item = part.item
        group, code = _group_and_code(item)
        items.append({
            "id": item.pk,
            "role": part.role,
            "role_label": part.role_label,
            "removable": bool(part.removable),
            "name": item.subcategory.name,
            "code": code,
            "group": group,
            "photo": reverse("wardrobe:item_photo", args=[item.pk]),
            "processed": bool(item.processed_image),
            "detail": reverse("wardrobe:item_detail", args=[item.pk]),
        })
    return json_script({"rank": rank, "venue": venue_key or "", "items": items}, f"sl-board-data-{rank}")
