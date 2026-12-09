"""Адреси капсул: конструктор, збереження, список, перегляд, видалення й оцінки."""
from django.urls import path

from . import rating_views, views

app_name = "capsules"
urlpatterns = [
    path("", views.capsule_builder_v3, name="builder"),
    path("save/", views.capsule_save, name="save"),
    path("my/", views.capsule_list, name="list"),
    path("<int:pk>/", views.capsule_detail, name="detail"),
    path("<int:pk>/delete/", views.capsule_delete, name="delete"),
    path("ratings/", rating_views.rating_list, name="rating_list"),
    path("ratings/save/", rating_views.rating_save, name="rating_save"),
    path("ratings/<int:pk>/edit/", rating_views.rating_edit, name="rating_edit"),
    path("ratings/<int:pk>/delete/", rating_views.rating_delete, name="rating_delete"),
]
