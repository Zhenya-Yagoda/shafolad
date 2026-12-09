from django.urls import path

from . import rating_views, views, wear

app_name = "outfits"

urlpatterns = [
    path("", views.recommendations, name="recommendations"),
    path("weather/geocode/", views.weather_geocode, name="weather_geocode"),
    path("weather/forecast/", views.weather_forecast, name="weather_forecast"),
    path("wear/", wear.wear_list, name="wear_list"),
    path("wear/new/", wear.wear_create, name="wear_create"),
    path("wear/<int:pk>/edit/", wear.wear_edit, name="wear_edit"),
    path("wear/<int:pk>/delete/", wear.wear_delete, name="wear_delete"),
    path("ratings/", rating_views.rating_list, name="rating_list"),
    path("ratings/save/", rating_views.rating_save, name="rating_save"),
    path("ratings/<int:pk>/edit/", rating_views.rating_edit, name="rating_edit"),
    path("ratings/<int:pk>/delete/", rating_views.rating_delete, name="rating_delete"),
]
