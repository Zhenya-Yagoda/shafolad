from django.urls import include, path

urlpatterns = [
    path("accounts/", include("accounts.urls")),
    path("outfits/", include("outfits.urls")),
    path("capsules/", include("capsules.urls")),
    path("planner/", include("planner.urls")),
    path("genai/", include("outfit_genai.urls")),
    path("administration/", include("administration.urls")),
    path("", include("wardrobe.urls")),
]
