"""项目路由：首页为双色球统计页面，另保留 Django 管理后台。"""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("lottery.urls")),
]
