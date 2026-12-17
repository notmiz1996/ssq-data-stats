from django.urls import path

from . import views

app_name = "lottery"

urlpatterns = [
    path("", views.index, name="index"),
    path("auto/", views.auto_pick, name="auto_pick"),
    path("refresh/", views.refresh, name="refresh"),
    path("login/", views.login_help, name="login_help"),
    path("enter/", views.login_help),
    path("enter/<str:token>/", views.login_enter, name="login_enter"),
]
