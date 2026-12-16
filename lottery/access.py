"""访问登录：一次性登录 token 的生成、哈希、原子消费与会话建立。

安全约定：
- 原始 token 由 secrets 生成（32 字节熵），只在生成命令输出中出现；
- 数据库只保存 SHA-256 哈希，token_hash 有唯一约束；
- 打开链接（GET）只做非消费性校验，点击确认（POST）才用
  ``used_at__isnull`` / ``revoked_at__isnull`` / ``expires_at__gt`` 的条件
  UPDATE 原子消费，影响行数为 1 才算成功，防止预览/并发重复使用。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from functools import wraps
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.shortcuts import redirect
from django.utils import timezone

from .models import LoginToken

SESSION_KEY = "lottery_authenticated"
TOKEN_BYTES = 32

TOKEN_OK = "ok"
TOKEN_INVALID = "invalid"
TOKEN_EXPIRED = "expired"
TOKEN_USED = "used"
TOKEN_REVOKED = "revoked"


def hash_login_token(raw_token: str) -> str:
    """计算入库用的 token 哈希（数据库中不保存原始 token）。"""
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def generate_login_token(ttl_hours: int | None = None) -> tuple[str, LoginToken]:
    """生成一条新的一次性登录链接记录，返回 (原始 token, 记录)。"""
    hours = settings.LOGIN_TOKEN_TTL_HOURS if ttl_hours is None else int(ttl_hours)
    raw_token = secrets.token_urlsafe(TOKEN_BYTES)
    now = timezone.now()
    record = LoginToken.objects.create(
        token_hash=hash_login_token(raw_token),
        expires_at=now + timedelta(hours=hours),
    )
    return raw_token, record


def _token_state(record: LoginToken, now) -> str | None:
    """返回记录的失效原因；仍可用时返回 None。"""
    if record.revoked_at is not None:
        return TOKEN_REVOKED
    if record.used_at is not None:
        return TOKEN_USED
    if record.expires_at <= now:
        return TOKEN_EXPIRED
    return None


def _find_login_token(raw_token: str) -> LoginToken | None:
    raw_token = str(raw_token or "").strip()
    if not raw_token:
        return None
    return LoginToken.objects.filter(token_hash=hash_login_token(raw_token)).first()


def inspect_login_token(raw_token: str, now=None) -> str:
    """非消费性校验 token，返回 TOKEN_OK 或 TOKEN_* 失效原因。

    GET 确认页使用本函数：只读数据库，不更新 used_at、不建立会话，
    因此聊天软件预览、邮件扫描器等提前打开链接也不会把一次性链接用掉。
    """
    record = _find_login_token(raw_token)
    if record is None:
        return TOKEN_INVALID
    now = now or timezone.now()
    return _token_state(record, now) or TOKEN_OK


def consume_login_token(raw_token: str, now=None) -> str:
    """原子消费一次性 token，返回 TOKEN_* 结果。"""
    now = now or timezone.now()
    record = _find_login_token(raw_token)
    if record is None:
        return TOKEN_INVALID

    state = _token_state(record, now)
    if state is not None:
        return state

    updated = LoginToken.objects.filter(
        pk=record.pk,
        used_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__gt=now,
    ).update(used_at=now)
    if updated == 1:
        return TOKEN_OK

    # 并发情况下在预检查之后被其他请求抢先消费/撤销/过期：重新判定原因。
    record = LoginToken.objects.filter(pk=record.pk).first()
    if record is None:
        return TOKEN_INVALID
    return _token_state(record, now) or TOKEN_INVALID


def normalize_base_url(raw_base_url: str) -> str:
    """校验并规范化登录链接基址（来自参数或环境变量，不硬编码主机）。"""
    raw_base_url = str(raw_base_url or "").strip()
    if not raw_base_url:
        raise ValueError("缺少登录链接基础 URL。")
    parsed = urlsplit(raw_base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "基础 URL 需要以 http:// 或 https:// 开头并包含主机名，例如 https://example.com。"
        )
    if parsed.query or parsed.fragment:
        raise ValueError("基础 URL 不能包含查询参数或 # 片段。")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def build_login_url(base_url: str, raw_token: str) -> str:
    """把 base URL 与 /enter/<token>/ 拼成完整登录链接。"""
    return f"{normalize_base_url(base_url)}/enter/{raw_token}/"


def establish_login_session(request) -> None:
    """登录成功后建立长期会话（轮换 session key，避免会话固定）。"""
    request.session.cycle_key()
    request.session[SESSION_KEY] = True
    request.session.set_expiry(settings.LOGIN_SESSION_AGE_SECONDS)


def is_logged_in(request) -> bool:
    return bool(request.session.get(SESSION_KEY))


def lottery_login_required(view_func):
    """未登录访问应用页面时跳转到登录说明页（不返回任何业务数据）。"""

    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not is_logged_in(request):
            return redirect("lottery:login_help")
        return view_func(request, *args, **kwargs)

    # 供 LotteryLoginGateMiddleware 在 CSRF 校验之前识别受保护视图。
    _wrapped_view.lottery_login_required = True
    return _wrapped_view
