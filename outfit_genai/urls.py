from django.urls import path

from . import views

app_name = "outfit_genai"
urlpatterns = [
    path("lookup/", views.lookup, name="lookup"),
    path("generate/", views.generate, name="generate"),
    path("image/<int:pk>/", views.image, name="image"),
    path("my/", views.gallery, name="gallery"),
    path("<int:pk>/delete/", views.delete, name="delete"),
    path("evaluation/lookup/", views.eval_lookup, name="eval_lookup"),
    path("evaluation/request/", views.eval_request, name="eval_request"),
    path("capsule/<int:pk>/state/", views.capsule_state, name="capsule_state"),
    path("capsule/<int:pk>/evaluate/", views.capsule_evaluate, name="capsule_evaluate"),
    path("capsule/<int:pk>/evaluate/block/", views.capsule_eval_block, name="capsule_eval_block"),
    path("capsule/draft/evaluate/", views.capsule_draft_evaluate, name="capsule_draft_evaluate"),
    path("capsule/draft/evaluate/block/", views.capsule_draft_eval_block, name="capsule_draft_eval_block"),
    path("capsule/<int:pk>/generate/", views.capsule_generate, name="capsule_generate"),
    path("capsule/<int:pk>/collage/", views.capsule_collage, name="capsule_collage"),
    path("capsule/<int:pk>/collage.png", views.capsule_collage_file, name="capsule_collage_file"),
]
