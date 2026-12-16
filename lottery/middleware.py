"""访问登录相关中间件：会话续期与登录安全响应头。"""

from __future__ import annotations

from django.conf import settings
from django.shortcuts import redirect

from .access import SESSION_KEY, is_logged_in


class LotterySecurityMiddleware:
    """为应用响应加no-referrer/no-store/noindex，并保证生产会话 cookie 带 Secure。

    放在 MIDDLEWARE 中 SessionMiddleware 之前，使响应阶段晚于
    SessionMiddleware 写入 session cookie，从而可以补上 Secure 属性。
    生产判定：DEBUG=0 或 SESSION_COOKIE_SECURE=True（可由 DJANGO_SECURE_COOKIES=1 开启）。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        # Django admin 保留自身登录与行为，不在此次改造范围；静态资源无需这些头。
        if not request.path.startswith(("/admin/", "/static/")):
            response["Referrer-Policy"] = "no-referrer"
            response["Cache-Control"] = "no-store"
            response["X-Robots-Tag"] = "noindex"

        session_cookie_name = settings.SESSION_COOKIE_NAME
        if session_cookie_name in response.cookies and (
            not settings.DEBUG or settings.SESSION_COOKIE_SECURE
        ):
            response.cookies[session_cookie_name]["secure"] = True

        return response


class LotteryLoginGateMiddleware:
    """在 CSRF 校验与视图之前拦截未登录的应用路由（包括 POST）。

    与视图上的 @lottery_login_required 互为保险：中间件让未登录 POST
    （例如直接 POST /refresh/）也统一跳转到登录说明页，而不是先得到 CSRF 错误；
    装饰器则保证即使中间件被移除，视图仍受保护。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if getattr(view_func, "lottery_login_required", False) and not is_logged_in(
            request
        ):
            return redirect("lottery:login_help")
        return None


class LotterySessionMiddleware:
    """已登录设备每次访问都把会话有效期续到 LOGIN_SESSION_AGE_SECONDS。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.session.get(SESSION_KEY):
            request.session.set_expiry(settings.LOGIN_SESSION_AGE_SECONDS)
        return self.get_response(request)
