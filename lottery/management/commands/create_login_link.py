"""生成一次性登录链接（可选同时生成本地二维码）。"""

from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from lottery.access import (
    build_login_url,
    generate_login_token,
    normalize_base_url,
)
from lottery.qr import QRCodeError, save_login_qr


class Command(BaseCommand):
    help = (
        "生成一次性登录链接（默认 24 小时有效、仅可使用一次），"
        "可通过 --qr 在本地生成本地 PNG/SVG 二维码。"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--base-url",
            dest="base_url",
            default=None,
            help=(
                "登录链接的基础 URL，例如 https://example.com；"
                "未提供时读取环境变量 LOGIN_BASE_URL 或 PUBLIC_BASE_URL。"
            ),
        )
        parser.add_argument(
            "--ttl-hours",
            dest="ttl_hours",
            type=int,
            default=None,
            help="链接有效小时数（默认 LOGIN_TOKEN_TTL_HOURS，即 24）。",
        )
        parser.add_argument(
            "--qr",
            dest="qr_path",
            default=None,
            metavar="PATH",
            help="同时把完整登录 URL 生成二维码文件（扩展名 .png 或 .svg）。",
        )

    def handle(self, *args, **options):
        base_url = (
            options["base_url"]
            or os.environ.get("LOGIN_BASE_URL")
            or os.environ.get("PUBLIC_BASE_URL")
            or getattr(settings, "LOGIN_BASE_URL", "")
        )
        if not str(base_url).strip():
            raise CommandError(
                "缺少登录链接基础 URL：请使用 --base-url，"
                "或设置环境变量 LOGIN_BASE_URL / PUBLIC_BASE_URL。"
            )
        try:
            normalized_base_url = normalize_base_url(base_url)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        ttl_hours = (
            settings.LOGIN_TOKEN_TTL_HOURS
            if options["ttl_hours"] is None
            else options["ttl_hours"]
        )
        if ttl_hours <= 0:
            raise CommandError("--ttl-hours 必须为正整数。")

        qr_path = options["qr_path"]
        if qr_path is not None:
            if not str(qr_path).strip():
                raise CommandError("--qr 需要指定二维码文件路径。")
            if Path(qr_path).suffix.lower() not in (".png", ".svg"):
                raise CommandError(
                    "二维码文件扩展名必须是 .png 或 .svg（例如 login-qr.png）。"
                )

        raw_token, record = generate_login_token(ttl_hours=ttl_hours)
        url = build_login_url(normalized_base_url, raw_token)

        saved_qr = None
        if qr_path is not None:
            try:
                saved_qr = save_login_qr(url, qr_path)
            except QRCodeError as exc:
                # 二维码失败时不留下从未展示给用户的可用登录链接。
                record.delete()
                raise CommandError(str(exc)) from exc

        expires_local = timezone.localtime(record.expires_at).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.stdout.write("登录链接已生成（一次性，仅可使用一次）：")
        self.stdout.write(f"  链接：{url}")
        self.stdout.write(
            f"  过期时间：{expires_local}（时区 {timezone.get_current_timezone_name()}）"
        )
        if saved_qr is not None:
            self.stdout.write(f"  二维码文件：{saved_qr.resolve()}")
        self.stdout.write(
            "提示：链接和二维码相当于登录凭据，请只发给使用者；"
            "生成的二维码文件不要提交到仓库。"
        )
