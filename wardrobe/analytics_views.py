"""Сторінка «Аналітика» розділу «Гардероб»: лише перегляд, нічого не записує."""
from django.shortcuts import render
from django.views.decorators.http import require_safe

from accounts.permissions import profile_required

from . import analytics as service


@require_safe
@profile_required
def analytics(request):
    """Сторінка аналітики профілю; параметр period - 30, 90 або all (невідоме значення - 30 днів)."""
    data = service.build(request.profile, request.GET.get("period"))
    return render(request, "wardrobe/analytics.html", {
        "a": data, "periods": list(service.PERIOD_LABELS.items()), "wardrobe_tab": "analytics",
    })
