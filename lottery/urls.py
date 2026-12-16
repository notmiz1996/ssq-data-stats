from django.urls import path

from . import views

app_name = "lottery"

urlpatterns = [
    path("", views.index, name="index"),
    path("auto/", views.auto_pick, name="auto_pick"),
    path("refresh/", views.refresh, name="refresh"),
]
