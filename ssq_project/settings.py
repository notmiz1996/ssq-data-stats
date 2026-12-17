"""Django settings for the local SSQ statistics app."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-local-ssq-statistics-dev-key-change-before-sharing",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get(
        "DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost,[::1],testserver"
    ).split(",")
    if host.strip()
]

# 反向代理 HTTPS 识别：默认关闭。仅在应用只经可信反向代理（如 Nginx）访问、
# 且代理会覆盖 X-Forwarded-Proto 时才设 DJANGO_TRUST_PROXY_SSL=1。
# 若直接暴露应用或代理不覆盖该头，开启后客户端可伪造 HTTPS 状态，切勿开启。
TRUST_PROXY_SSL = os.environ.get("DJANGO_TRUST_PROXY_SSL", "0") == "1"
if TRUST_PROXY_SSL:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "lottery",
]


def _env_positive_int(name: str, default: int) -> int:
    """读取正整数环境变量；非法或非正数时回退默认值。"""
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # 放在 SessionMiddleware 之前：响应阶段晚于会话写入，才能补上 Secure 属性。
    "lottery.middleware.LotterySecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # 在 CommonMiddleware/CSRF 之前拦截未登录访问（含 POST），统一跳转登录说明页。
    "lottery.middleware.LotteryLoginGateMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "lottery.middleware.LotterySessionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "ssq_project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "ssq_project.wsgi.application"


DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}


AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


LANGUAGE_CODE = "zh-hans"

TIME_ZONE = "Asia/Shanghai"

USE_I18N = True

USE_TZ = True


STATIC_URL = "static/"

# collectstatic 的输出目录；由 Nginx 直接提供 /static/，目录已被 .gitignore 忽略。
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# 访问登录（一次性登录链接 + 长期记住设备）
# ---------------------------------------------------------------------------
# 一次性登录链接默认 24 小时过期；登录后的会话默认 365 天，每次访问自动续期。
# 均可通过环境变量覆盖，README 中有说明。
LOGIN_TOKEN_TTL_HOURS = _env_positive_int("LOTTERY_TOKEN_TTL_HOURS", 24)
LOGIN_SESSION_DAYS = _env_positive_int("LOTTERY_SESSION_DAYS", 365)
LOGIN_SESSION_AGE_SECONDS = LOGIN_SESSION_DAYS * 24 * 60 * 60

# 生成登录链接时的基础 URL；命令行 --base-url 优先，其次 LOGIN_BASE_URL / PUBLIC_BASE_URL。
LOGIN_BASE_URL = (
    os.environ.get("LOGIN_BASE_URL")
    or os.environ.get("PUBLIC_BASE_URL")
    or ""
).strip()

# 会话 cookie：HttpOnly + SameSite=Lax；本地 HTTP（DEBUG=1）不设 Secure，
# 生产（DEBUG=0）或 DJANGO_SECURE_COOKIES=1 时设置 Secure。
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = (
    os.environ.get("DJANGO_SECURE_COOKIES", "0") == "1" or not DEBUG
)
# CSRF cookie 与生产 HTTPS 保持一致（使用表单的 POST 仍可工作）。
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
CSRF_COOKIE_SAMESITE = "Lax"
