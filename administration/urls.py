from django.urls import path

from . import views

app_name = "administration"

urlpatterns = [
    path("", views.home, name="home"),
    path("accounts/", views.account_list, name="accounts"),
    path("accounts/<int:pk>/status/", views.account_status, name="account_status"),
    path("statistics/", views.statistics, name="statistics"),
    path("recommendations/", views.recommendation_analysis, name="recommendation_analysis"),
]
