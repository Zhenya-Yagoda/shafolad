"""Адреси календаря: події, період, день і його фрагменти, план на вибрані дні, підтверджені образи, ШІ-візуалізація."""
from django.urls import path

from . import views

app_name = "planner"
urlpatterns = [
    path("", views.period, name="calendar_period"),
    path("events/new/", views.event_create, name="calendar_event_new"),
    path("events/<int:pk>/edit/", views.event_edit, name="calendar_event_edit"),
    path("events/<int:pk>/delete/", views.event_delete, name="calendar_event_delete"),
    path("events/<int:pk>/toggle/", views.event_toggle, name="calendar_event_toggle"),
    path("day/<str:day>/", views.day_view, name="calendar_day"),
    path("day/<str:day>/plan/", views.day_fragment, name="calendar_day_fragment"),
    path("plan/", views.plan_days, name="calendar_plan"),
    path("plans/confirm/", views.plan_confirm, name="calendar_plan_confirm"),
    path("plans/status/", views.plan_status, name="calendar_plan_status"),
    path("plans/<int:pk>/cancel/", views.plan_cancel, name="calendar_plan_cancel"),
    path("day/<str:day>/check/", views.plan_check, name="calendar_plan_check"),
    path("plans/genai/lookup/", views.plan_genai_lookup, name="calendar_plan_genai_lookup"),
    path("plans/genai/generate/", views.plan_genai_generate, name="calendar_plan_genai_generate"),
]
