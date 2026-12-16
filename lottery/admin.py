"""Django admin：开奖数据查看与「登录链接管理」。"""

from __future__ import annotations

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect

from .access import (
    SESSION_KEY,
    TOKEN_EXPIRED,
    TOKEN_REVOKED,
    TOKEN_USED,
    build_login_url,
    configured_base_url,
    generate_login_token,
    login_token_state,
    normalize_base_url,
    revoke_all_access,
)
from .models import Draw, LoginToken
from .qr import QRCodeError, login_qr_data_uri

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
TOKEN_STATE_LABELS = {
    None: "有效",
    TOKEN_USED: "已使用",
    TOKEN_EXPIRED: "已过期",
    TOKEN_REVOKED: "已撤销",
}


@admin.register(Draw)
class DrawAdmin(admin.ModelAdmin):
    list_display = (
        "issue",
        "draw_date",
        "red1",
        "red2",
        "red3",
        "red4",
        "red5",
        "red6",
        "blue",
    )
    list_filter = ("draw_date",)
    search_fields = ("issue",)
    ordering = ("-issue",)
    list_per_page = 50


@admin.register(LoginToken)
class LoginTokenAdmin(admin.ModelAdmin):
    """只读的登录链接记录列表 + 生成入口 + 撤销全部访问。

    登录链接的原始 token 从不入库，后台也不提供新增/编辑/删除表单，
    因此无法通过默认表单向数据库写入哈希；原始链接与二维码只在
    「生成」那一次 POST 响应里出现，不落库、不写日志、不保存二维码文件。
    """

    change_list_template = "admin/lottery/logintoken/change_list.html"
    list_display = (
        "id",
        "masked_hash",
        "created_at",
        "expires_at",
        "used_at",
        "revoked_at",
        "status",
    )
    list_display_links = None
    fields = (
        "masked_hash",
        "created_at",
        "expires_at",
        "used_at",
        "revoked_at",
        "status",
    )
    readonly_fields = fields
    ordering = ("-created_at",)
    list_per_page = 50

    # ---- 权限：仅 superuser 可见/可用，普通 staff 与匿名均不可访问 ----
    def has_module_permission(self, request):
        return bool(request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="token 哈希（脱敏）")
    def masked_hash(self, obj):
        value = obj.token_hash or ""
        if not value:
            return "—"
        return f"{value[:10]}…{value[-6:]}"

    @admin.display(description="状态")
    def status(self, obj):
        return TOKEN_STATE_LABELS.get(login_token_state(obj), "未知")

    def _new_login_link(self):
        """生成一条新链接与内存中的二维码；失败时返回 (None, 错误提示)。"""
        base_url = configured_base_url()
        if not base_url:
            return None, (
                "缺少登录链接基础 URL：请设置环境变量 LOGIN_BASE_URL 或 "
                "PUBLIC_BASE_URL（或在 settings 中配置 LOGIN_BASE_URL）后重试；"
                "未创建登录链接。后台不会根据请求的 Host 头推断地址。"
            )
        try:
            normalized_base_url = normalize_base_url(base_url)
        except ValueError as exc:
            return None, f"登录链接基础 URL 配置无效，未创建登录链接：{exc}"

        raw_token, record = generate_login_token()
        url = build_login_url(normalized_base_url, raw_token)
        try:
            qr_data_uri = login_qr_data_uri(url)
        except QRCodeError as exc:
            # 与命令行一致：二维码失败时不留下从未展示过的可用链接。
            record.delete()
            return None, f"二维码生成失败，未创建登录链接：{exc}"

        return {
            "url": url,
            "expires_at": timezone.localtime(record.expires_at).strftime(TIME_FORMAT),
            "qr_data_uri": qr_data_uri,
        }, None

    @staticmethod
    def _protect_response(response):
        """生成的链接/二维码只在本次响应出现：禁止缓存、避免 Referer 外泄。

        这里使用 ``Referrer-Policy: same-origin`` 而不是 ``no-referrer``：
        本页含生成/撤销表单，Chromium/Edge 在带 ``no-referrer`` 的页面提交表单时
        会把 Origin 发成 ``null``，被 Django CSRF 的 Origin 校验拒绝（403）。
        ``same-origin`` 只对同源请求发送 Referer（页面 URL 本身不含 token，
        表单目标也是本页），跨源请求不发送 Referer；``no-store`` 仍禁止缓存。
        """
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "same-origin"
        response["X-Robots-Tag"] = "noindex"
        return response

    @method_decorator(csrf_protect)
    def changelist_view(self, request, extra_context=None):
        # 路由的 admin_view 已确保是已登录 staff；这里再收紧为仅 superuser。
        if not request.user.is_superuser:
            raise PermissionDenied

        extra = dict(extra_context or {})
        extra["title"] = "登录链接管理"
        generated = None
        generate_error = None

        if request.method == "POST":
            if "_generate_login_link" in request.POST:
                generated, generate_error = self._new_login_link()
            elif "_revoke_all_access" in request.POST:
                if not request.POST.get("confirm_revoke"):
                    messages.error(
                        request,
                        "未撤销访问：请先勾选“我确认撤销全部访问”，"
                        "再点击“撤销全部访问”。",
                    )
                else:
                    revoked, logged_out = revoke_all_access(
                        preserve_session_key=request.session.session_key
                    )
                    # 只移除当前管理员会话中的“应用登录态”，不删除 admin 登录。
                    if request.session.get(SESSION_KEY):
                        request.session.pop(SESSION_KEY, None)
                        request.session.modified = True
                    messages.success(
                        request,
                        f"已撤销未使用的登录链接 {revoked} 条，"
                        f"已注销通过登录链接建立的应用会话 {logged_out} 个；"
                        "当前管理后台登录已保留。",
                    )
                response = HttpResponseRedirect(
                    reverse("admin:lottery_logintoken_changelist")
                )
                return self._protect_response(response)

        extra.update(
            {
                "login_generated": generated,
                "login_generate_error": generate_error,
                "login_base_url": configured_base_url(),
            }
        )
        response = super().changelist_view(request, extra_context=extra)
        return self._protect_response(response)
