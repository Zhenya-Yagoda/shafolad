from django.urls import path

from . import analytics_views, views

app_name = "wardrobe"

urlpatterns = [
    path("", views.home, name="home"),
    path("wardrobe/", views.item_list, name="item_list"),
    path("wardrobe/analytics/", analytics_views.analytics, name="analytics"),
    path("items/new/", views.item_create, name="item_create"),
    path("items/analyze/", views.item_analyze, name="item_analyze"),
    path("items/analysis/<str:token>/<str:kind>/", views.analysis_image, name="analysis_image"),
    path("items/<int:pk>/", views.item_detail, name="item_detail"),
    path("items/<int:pk>/edit/", views.item_edit, name="item_edit"),
    path("items/<int:pk>/status/", views.item_change_status, name="item_change_status"),
    path("items/<int:pk>/delete/", views.item_delete, name="item_delete"),
    path("items/<int:pk>/photo/", views.item_photo, name="item_photo"),
    path("items/<int:pk>/background/preview/", views.item_background_preview, name="item_background_preview"),
    path("items/<int:pk>/background/review/<str:token>/", views.item_background_review, name="item_background_review"),
    path("items/<int:pk>/background/apply/", views.item_background_apply, name="item_background_apply"),
    path("items/<int:pk>/background/reset/", views.item_background_reset, name="item_background_reset"),
    path("profile/", views.profile_parameters, name="profile_parameters"),
]
