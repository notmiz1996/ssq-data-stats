"""访问登录（g-006）测试：一次性链接、二维码、会话、访问控制与撤销。"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import threading
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import segno
from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from lottery import access
from lottery.access import (
    SESSION_KEY,
    TOKEN_EXPIRED,
    TOKEN_INVALID,
    TOKEN_OK,
    TOKEN_REVOKED,
    TOKEN_USED,
    build_login_url,
    consume_login_token,
    generate_login_token,
    hash_login_token,
    inspect_login_token,
)
from lottery.models import LoginToken
from lottery.qr import QRCodeError
from lottery.tests.helpers import login_test_client

URL_RE = re.compile(r"https?://\S+")
ENTER_PATH_RE = re.compile(r"/enter/([A-Za-z0-9_-]+)/$")


def extract_url(output: str) -> str:
    match = URL_RE.search(output)
    if not match:
        raise AssertionError(f"命令输出中没有找到完整 URL：{output!r}")
    return match.group(0)


def extract_token(url: str) -> str:
    match = ENTER_PATH_RE.search(url)
    if not match:
        raise AssertionError(f"URL 不是 /enter/<token>/ 形式：{url!r}")
    return match.group(1)


def make_png_bytes(url: str) -> bytes:
    buffer = io.BytesIO()
    segno.make(url, error="m").save(buffer, kind="png", scale=10, border=4)
    return buffer.getvalue()


def make_svg_bytes(url: str) -> bytes:
    buffer = io.BytesIO()
    segno.make(url, error="m").save(buffer, kind="svg", scale=10, border=4)
    return buffer.getvalue()


class LoginTokenModelTests(TestCase):
    def test_generated_token_is_strong_and_only_hash_is_stored(self):
        raw_token, record = generate_login_token()
        padded = raw_token + "=" * (-len(raw_token) % 4)
        self.assertGreaterEqual(len(base64.urlsafe_b64decode(padded)), 32)
        self.assertEqual(record.token_hash, hashlib.sha256(raw_token.encode()).hexdigest())
        self.assertNotEqual(record.token_hash, raw_token)
        self.assertFalse(LoginToken.objects.filter(token_hash=raw_token).exists())
        self.assertEqual(LoginToken.objects.filter(token_hash=record.token_hash).count(), 1)

    def test_token_hash_unique_constraint(self):
        _raw, record = generate_login_token()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                LoginToken.objects.create(
                    token_hash=record.token_hash,
                    expires_at=timezone.now() + timedelta(hours=1),
                )

    def test_default_token_expiry_is_24_hours_and_ttl_is_configurable(self):
        _raw, record = generate_login_token()
        delta = (record.expires_at - record.created_at).total_seconds()
        self.assertAlmostEqual(delta, 24 * 3600, delta=5)

        _raw, custom = generate_login_token(ttl_hours=2)
        delta = (custom.expires_at - custom.created_at).total_seconds()
        self.assertAlmostEqual(delta, 2 * 3600, delta=5)

    def test_consume_is_atomic_single_use_and_classifies_failures(self):
        raw, record = generate_login_token()
        self.assertEqual(consume_login_token(raw), TOKEN_OK)
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)
        self.assertEqual(consume_login_token(raw), TOKEN_USED)
        self.assertEqual(consume_login_token(""), TOKEN_INVALID)
        self.assertEqual(consume_login_token("not-a-real-token"), TOKEN_INVALID)

        revoked_raw, revoked = generate_login_token()
        revoked.revoked_at = timezone.now()
        revoked.save(update_fields=["revoked_at"])
        self.assertEqual(consume_login_token(revoked_raw), TOKEN_REVOKED)

        expired_raw, expired = generate_login_token()
        expired.expires_at = timezone.now() - timedelta(seconds=1)
        expired.save(update_fields=["expires_at"])
        self.assertEqual(consume_login_token(expired_raw), TOKEN_EXPIRED)

    def test_inspect_does_not_consume_and_reports_states(self):
        raw_token, record = generate_login_token()
        self.assertEqual(inspect_login_token(raw_token), TOKEN_OK)
        record.refresh_from_db()
        self.assertIsNone(record.used_at)
        self.assertEqual(inspect_login_token("not-a-token"), TOKEN_INVALID)

        record.expires_at = timezone.now() - timedelta(seconds=1)
        record.save(update_fields=["expires_at"])
        self.assertEqual(inspect_login_token(raw_token), TOKEN_EXPIRED)

        raw_revoked, revoked = generate_login_token()
        revoked.revoked_at = timezone.now()
        revoked.save(update_fields=["revoked_at"])
        self.assertEqual(inspect_login_token(raw_revoked), TOKEN_REVOKED)

        raw_used, used = generate_login_token()
        self.assertEqual(consume_login_token(raw_used), TOKEN_OK)
        self.assertEqual(inspect_login_token(raw_used), TOKEN_USED)

    def test_build_login_url_uses_base_and_normalizes(self):
        self.assertEqual(
            build_login_url("https://example.com/", "abc"),
            "https://example.com/enter/abc/",
        )
        self.assertEqual(
            build_login_url("http://127.0.0.1:8001/ssq/", "abc"),
            "http://127.0.0.1:8001/ssq/enter/abc/",
        )
        for bad in ("", "example.com", "ftp://example.com", "https://example.com?x=1"):
            with self.subTest(base=bad):
                with self.assertRaises(ValueError):
                    build_login_url(bad, "abc")


class TokenConcurrencyTests(TransactionTestCase):
    def test_concurrent_consumption_allows_exactly_one_success(self):
        raw_token, record = generate_login_token()
        barrier = threading.Barrier(2)
        local = threading.local()
        original_state = access._token_state

        def wait_after_precheck(token_record, now):
            state = original_state(token_record, now)
            if not getattr(local, "waited", False):
                local.waited = True
                # 两个线程都完成“可用”预检查后才继续做条件 UPDATE。
                barrier.wait(timeout=10)
            return state

        results: list[str] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(consume_login_token(raw_token))
            except BaseException as exc:  # noqa: BLE001 - 线程内错误带回主线程断言
                errors.append(exc)
            finally:
                connection.close()

        with patch("lottery.access._token_state", side_effect=wait_after_precheck):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)

        self.assertFalse(errors, errors)
        self.assertCountEqual(results, [TOKEN_OK, TOKEN_USED])
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)


class CreateLoginLinkCommandTests(TestCase):
    def test_command_generates_link_with_base_url_and_expiry(self):
        out = io.StringIO()
        call_command(
            "create_login_link",
            "--base-url",
            "https://lottery.example.com",
            stdout=out,
        )
        output = out.getvalue()
        url = extract_url(output)
        token = extract_token(url)
        self.assertTrue(url.startswith("https://lottery.example.com/enter/"))
        self.assertIn("过期时间：", output)
        self.assertEqual(LoginToken.objects.count(), 1)
        record = LoginToken.objects.get()
        self.assertEqual(record.token_hash, hash_login_token(token))
        expires = timezone.localtime(record.expires_at).strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn(expires, output)
        # 生成出的 URL 可直接打开登录确认页。
        response = self.client.get(urlparse(url).path)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lottery/login_confirm.html")
        self.assertContains(response, "点击登录")

    def test_base_url_comes_from_environment_without_hardcoding(self):
        for env_name in ("LOGIN_BASE_URL", "PUBLIC_BASE_URL"):
            with self.subTest(env_name=env_name):
                with override_settings(LOGIN_BASE_URL=""):
                    with patch.dict(
                        os.environ,
                        {"LOGIN_BASE_URL": "", "PUBLIC_BASE_URL": ""},
                    ):
                        os.environ[env_name] = f"https://{env_name.lower()}.example.com"
                        out = io.StringIO()
                        call_command("create_login_link", stdout=out)
                self.assertIn(
                    f"https://{env_name.lower()}.example.com/enter/", out.getvalue()
                )

    def test_missing_or_invalid_base_url_fails_without_creating_link(self):
        with override_settings(LOGIN_BASE_URL=""):
            with patch.dict(
                os.environ, {"LOGIN_BASE_URL": "", "PUBLIC_BASE_URL": ""}
            ):
                with self.assertRaisesMessage(CommandError, "缺少登录链接基础 URL"):
                    call_command("create_login_link", stdout=io.StringIO())
        with self.assertRaises(CommandError):
            call_command(
                "create_login_link",
                "--base-url",
                "ftp://example.com",
                stdout=io.StringIO(),
            )
        self.assertEqual(LoginToken.objects.count(), 0)

    def test_multiple_links_are_generated_without_overwriting(self):
        first = io.StringIO()
        second = io.StringIO()
        call_command(
            "create_login_link", "--base-url", "https://example.com", stdout=first
        )
        call_command(
            "create_login_link", "--base-url", "https://example.com", stdout=second
        )
        url1, url2 = extract_url(first.getvalue()), extract_url(second.getvalue())
        self.assertNotEqual(url1, url2)
        self.assertNotEqual(extract_token(url1), extract_token(url2))
        self.assertEqual(LoginToken.objects.count(), 2)
        # 两条链接都可用：打开确认页后点击登录均可成功。
        for url in (url1, url2):
            with self.subTest(url=url):
                client = Client()
                self.assertEqual(client.get(urlparse(url).path).status_code, 200)
                response = client.post(urlparse(url).path)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], "/")

    def test_ttl_hours_option(self):
        out = io.StringIO()
        call_command(
            "create_login_link",
            "--base-url",
            "https://example.com",
            "--ttl-hours",
            "2",
            stdout=out,
        )
        record = LoginToken.objects.get()
        delta = (record.expires_at - record.created_at).total_seconds()
        self.assertAlmostEqual(delta, 2 * 3600, delta=5)
        self.assertIn("2", out.getvalue())

    def test_qr_png_content_matches_full_login_url_and_path_is_reported(self):
        with TemporaryDirectory() as tmp:
            qr_path = Path(tmp) / "login-qr.png"
            out = io.StringIO()
            call_command(
                "create_login_link",
                "--base-url",
                "https://lottery.example.com",
                "--qr",
                str(qr_path),
                stdout=out,
            )
            output = out.getvalue()
            url = extract_url(output)
            self.assertTrue(qr_path.exists())
            png = qr_path.read_bytes()
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            # 等价断言：二维码文件必须与“把完整登录 URL 原样交给 segno”的产物一致。
            self.assertEqual(png, make_png_bytes(url))
            # 负向对照：URL 如果多一个字符，二维码文件应不同。
            self.assertNotEqual(png, make_png_bytes(url + "x"))
            self.assertIn(str(qr_path.resolve()), output)
            # 二维码里编码的 URL 打开的是确认页，点击登录后才会消费 token。
            client = Client()
            self.assertEqual(client.get(urlparse(url).path).status_code, 200)
            response = client.post(urlparse(url).path)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response["Location"], "/")

    def test_qr_svg_content_matches_full_login_url(self):
        with TemporaryDirectory() as tmp:
            qr_path = Path(tmp) / "login-qr.svg"
            out = io.StringIO()
            call_command(
                "create_login_link",
                "--base-url",
                "https://lottery.example.com",
                "--qr",
                str(qr_path),
                stdout=out,
            )
            url = extract_url(out.getvalue())
            # segno 写文件时在 Windows 上做文本换行转换；比较前统一换行符。
            self.assertEqual(
                qr_path.read_bytes().replace(b"\r\n", b"\n"),
                make_svg_bytes(url).replace(b"\r\n", b"\n"),
            )
            self.assertIn(str(qr_path.resolve()), out.getvalue())

    def test_qr_rejects_unknown_extension_without_leaving_token(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaisesMessage(CommandError, ".png 或 .svg"):
                call_command(
                    "create_login_link",
                    "--base-url",
                    "https://example.com",
                    "--qr",
                    str(Path(tmp) / "login-qr.jpg"),
                    stdout=io.StringIO(),
                )
        self.assertEqual(LoginToken.objects.count(), 0)

    def test_qr_failure_removes_unused_token(self):
        with TemporaryDirectory() as tmp:
            ok_path = Path(tmp) / "ok.png"
            with patch(
                "lottery.management.commands.create_login_link.save_login_qr",
                side_effect=QRCodeError("磁盘写入失败"),
            ):
                with self.assertRaisesMessage(CommandError, "磁盘写入失败"):
                    call_command(
                        "create_login_link",
                        "--base-url",
                        "https://example.com",
                        "--qr",
                        str(ok_path),
                        stdout=io.StringIO(),
                    )
        self.assertEqual(LoginToken.objects.count(), 0)


class LoginFlowTests(TestCase):
    def test_valid_link_get_shows_confirmation_without_consuming_or_authenticating(self):
        raw_token, record = generate_login_token()
        response = self.client.get(f"/enter/{raw_token}/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lottery/login_confirm.html")
        self.assertContains(response, "点击下方按钮登录")
        self.assertContains(response, "点击登录")
        self.assertContains(response, '<form method="post" action=""')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(response, raw_token)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertFalse(self.client.session.get(SESSION_KEY))

        record.refresh_from_db()
        self.assertIsNone(record.used_at)
        # 预览/扫描器可能反复 GET：多次打开确认页都不消耗链接。
        for _ in range(3):
            again = Client().get(f"/enter/{raw_token}/")
            self.assertEqual(again.status_code, 200)
            self.assertTemplateUsed(again, "lottery/login_confirm.html")
        record.refresh_from_db()
        self.assertIsNone(record.used_at)

        # 之后点击确认仍可正常登录。
        client = Client()
        self.assertEqual(client.get(f"/enter/{raw_token}/").status_code, 200)
        response = client.post(f"/enter/{raw_token}/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")

    @override_settings(DEBUG=True)
    def test_confirm_post_logs_in_atomically_redirects_and_sets_long_cookie(self):
        raw_token, record = generate_login_token()
        self.assertEqual(self.client.get(f"/enter/{raw_token}/").status_code, 200)
        response = self.client.post(f"/enter/{raw_token}/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)
        self.assertTrue(self.client.session.get(SESSION_KEY))
        session_age = self.client.session.get_expiry_age()
        self.assertGreaterEqual(session_age, (365 * 24 * 3600) - 5)
        self.assertLessEqual(session_age, 365 * 24 * 3600)

        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertFalse(bool(cookie["secure"]))
        self.assertGreaterEqual(int(cookie["max-age"]), (365 * 24 * 3600) - 5)

    def test_following_confirm_post_lands_on_home_without_token_in_location(self):
        raw_token, _record = generate_login_token()
        self.assertEqual(self.client.get(f"/enter/{raw_token}/").status_code, 200)
        with patch("lottery.views.sync_draws", return_value=None):
            response = self.client.post(f"/enter/{raw_token}/", follow=True)
        self.assertEqual(response.redirect_chain, [("/", 302)])
        self.assertContains(response, "开奖数据与选号命中统计")
        # 最终首页地址不含 token；重定向链的唯一 Location 是 "/"。
        self.assertEqual(response.redirect_chain[-1][0], "/")

    @override_settings(DEBUG=False)
    def test_secure_cookie_in_production_debug_off(self):
        raw_token, _record = generate_login_token()
        self.assertEqual(self.client.get(f"/enter/{raw_token}/").status_code, 200)
        response = self.client.post(f"/enter/{raw_token}/")
        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertTrue(bool(cookie["secure"]))
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")

    @override_settings(DEBUG=True, SESSION_COOKIE_SECURE=True)
    def test_secure_cookie_with_explicit_secure_switch(self):
        raw_token, _record = generate_login_token()
        self.assertEqual(self.client.get(f"/enter/{raw_token}/").status_code, 200)
        response = self.client.post(f"/enter/{raw_token}/")
        self.assertTrue(bool(response.cookies[settings.SESSION_COOKIE_NAME]["secure"]))

    def test_session_cookie_security_settings(self):
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, "Lax")

    def test_second_use_of_same_link_fails_on_another_device(self):
        raw_token, _record = generate_login_token()
        first = Client()
        self.assertEqual(first.get(f"/enter/{raw_token}/").status_code, 200)
        self.assertEqual(first.post(f"/enter/{raw_token}/").status_code, 302)

        second = Client()
        get_response = second.get(f"/enter/{raw_token}/")
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, "登录链接已使用")
        self.assertFalse(second.session.get(SESSION_KEY))
        post_response = second.post(f"/enter/{raw_token}/")
        self.assertEqual(post_response.status_code, 200)
        self.assertContains(post_response, "登录链接已使用")
        self.assertFalse(second.session.get(SESSION_KEY))

    def test_expired_used_revoked_and_invalid_links_show_friendly_message(self):
        cases = []

        expired_raw, expired = generate_login_token()
        expired.expires_at = timezone.now() - timedelta(seconds=1)
        expired.save(update_fields=["expires_at"])
        cases.append((expired_raw, "登录链接已过期"))

        used_raw, _used = generate_login_token()
        first = Client()
        self.assertEqual(first.get(f"/enter/{used_raw}/").status_code, 200)
        self.assertEqual(first.post(f"/enter/{used_raw}/").status_code, 302)
        cases.append((used_raw, "登录链接已使用"))

        revoked_raw, revoked = generate_login_token()
        revoked.revoked_at = timezone.now()
        revoked.save(update_fields=["revoked_at"])
        cases.append((revoked_raw, "登录链接已撤销"))

        cases.append(("definitely-not-a-real-token-000000", "登录链接无效"))

        for raw_token, expected in cases:
            for method in ("get", "post"):
                with self.subTest(expected=expected, method=method):
                    client = Client()
                    response = getattr(client, method)(f"/enter/{raw_token}/")
                    self.assertEqual(response.status_code, 200)
                    self.assertTemplateUsed(response, "lottery/login_message.html")
                    self.assertContains(response, expected)
                    self.assertContains(response, "请让家人重新生成")
                    self.assertFalse(client.session.get(SESSION_KEY))
                    self.assertNotContains(response, raw_token)
                    self.assertNotContains(response, "开奖数据与选号命中统计")

    def test_login_responses_have_security_headers(self):
        raw_token, _record = generate_login_token()
        response = self.client.get(f"/enter/{raw_token}/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lottery/login_confirm.html")
        self.assertEqual(response["Referrer-Policy"], "origin")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

        response = self.client.post(f"/enter/{raw_token}/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Referrer-Policy"], "origin")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

        for path in ("/login/", "/enter/invalid-token/"):
            with self.subTest(path=path):
                response = Client().get(path)
                self.assertEqual(response["Referrer-Policy"], "origin")
                self.assertEqual(response["Cache-Control"], "no-store")
                self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_login_failure_page_never_echoes_token(self):
        raw_token, _record = generate_login_token()
        for method in ("get", "post"):
            with self.subTest(method=method):
                response = getattr(Client(), method)(f"/enter/{raw_token}x/")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "登录链接无效")
                self.assertNotContains(response, raw_token)

    def test_session_renews_to_365_days_on_each_visit(self):
        login_test_client(self.client)
        session = self.client.session
        session.set_expiry(60)
        session.save()

        response = self.client.get("/auto/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertGreater(self.client.session.get_expiry_age(), 364 * 24 * 3600)

    def test_login_rotates_session_key_only_on_confirm_post(self):
        session = self.client.session
        session["pre_login_marker"] = "x"
        session.save()
        old_key = session.session_key
        raw_token, _record = generate_login_token()
        self.assertEqual(self.client.get(f"/enter/{raw_token}/").status_code, 200)
        self.assertEqual(self.client.session.session_key, old_key)
        self.assertEqual(self.client.post(f"/enter/{raw_token}/").status_code, 302)
        self.assertNotEqual(self.client.session.session_key, old_key)


class AccessControlTests(TestCase):
    def _csrf_token(self, client):
        return client.cookies[settings.CSRF_COOKIE_NAME].value

    def _login_with_browser_origin(self, client):
        """真实浏览器形态的登录：GET 确认页拿 CSRF token，POST 带同源 Origin。"""
        raw_token, record = generate_login_token()
        path = f"/enter/{raw_token}/"
        page = client.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["Referrer-Policy"], "origin")
        self.assertNotEqual(page["Referrer-Policy"], "no-referrer")
        response = client.post(
            path,
            {"csrfmiddlewaretoken": self._csrf_token(client)},
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        self.assertEqual(response["Referrer-Policy"], "origin")
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)
        self.assertTrue(client.session.get(SESSION_KEY))
        return raw_token

    def test_unauthenticated_app_routes_redirect_to_login_help_without_data(self):
        with patch("lottery.views.sync_draws") as sync:
            for method, path in (
                ("get", "/"),
                ("get", "/auto/"),
                ("post", "/refresh/"),
            ):
                with self.subTest(path=path):
                    response = getattr(self.client, method)(path)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response["Location"], "/login/")
                    self.assertEqual(response.content, b"")
                    sync.assert_not_called()

    def test_unauthenticated_post_refresh_redirects_before_csrf(self):
        client = Client(enforce_csrf_checks=True)
        with patch("lottery.views.sync_draws") as sync:
            response = client.post("/refresh/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/login/")
        self.assertEqual(response.content, b"")
        sync.assert_not_called()

    def test_enter_post_is_csrf_protected_and_works_when_logged_out_with_csrf(self):
        client = Client(enforce_csrf_checks=True)
        raw_token, record = generate_login_token()
        path = f"/enter/{raw_token}/"

        # 未登录且没有 CSRF token：POST 被拒，不消费 token、不建立会话。
        response = client.post(path)
        self.assertEqual(response.status_code, 403)
        record.refresh_from_db()
        self.assertIsNone(record.used_at)
        self.assertFalse(client.session.get(SESSION_KEY))

        # 先 GET 确认页拿到 CSRF token，再 POST 即可在未登录状态下完成登录。
        # 真实浏览器会带同源 Origin 头；Django 的 CSRF 来源校验必须通过。
        self.assertEqual(client.get(path).status_code, 200)
        csrf_token = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post(
            path,
            {"csrfmiddlewaretoken": csrf_token},
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        self.assertEqual(response["Referrer-Policy"], "origin")
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)

    def test_csrf_is_still_enforced_for_authenticated_posts(self):
        client = Client(enforce_csrf_checks=True)
        raw_token, _record = generate_login_token()
        path = f"/enter/{raw_token}/"
        self.assertEqual(client.get(path).status_code, 200)
        csrf_token = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(
            client.post(path, {"csrfmiddlewaretoken": csrf_token}).status_code, 302
        )
        with patch("lottery.views.sync_draws") as sync:
            response = client.post("/refresh/")
        self.assertEqual(response.status_code, 403)
        sync.assert_not_called()

    def test_login_confirm_post_accepts_same_origin_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        raw_token, record = generate_login_token()
        path = f"/enter/{raw_token}/"
        page = client.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["Referrer-Policy"], "origin")
        self.assertEqual(page["Cache-Control"], "no-store")
        self.assertEqual(page["X-Robots-Tag"], "noindex")

        response = client.post(
            path,
            {"csrfmiddlewaretoken": self._csrf_token(client)},
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        self.assertEqual(response["Referrer-Policy"], "origin")
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)
        self.assertTrue(client.session.get(SESSION_KEY))

    def test_auto_pick_post_accepts_same_origin_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        self._login_with_browser_origin(client)
        page = client.get("/auto/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["Referrer-Policy"], "origin")
        self.assertNotEqual(page["Referrer-Policy"], "no-referrer")
        self.assertEqual(page["Cache-Control"], "no-store")

        response = client.post(
            "/auto/",
            {
                "method": "random",
                "random_count": "1",
                "random_red": ["01"],
                "random_blue": ["01"],
                "csrfmiddlewaretoken": self._csrf_token(client),
            },
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Referrer-Policy"], "origin")
        self.assertTemplateUsed(response, "lottery/auto_pick.html")
        self.assertContains(response, "选号结果")
        self.assertContains(response, "实际注数")

    def test_refresh_post_accepts_same_origin_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        self._login_with_browser_origin(client)
        report = SimpleNamespace(
            mode_label="增量", created=0, updated=0, stored=0, latest_issue=""
        )
        with patch("lottery.views.sync_draws", return_value=report):
            response = client.post(
                "/refresh/",
                {"csrfmiddlewaretoken": self._csrf_token(client)},
                HTTP_ORIGIN="http://testserver",
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        self.assertEqual(response["Referrer-Policy"], "origin")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_null_origin_is_still_rejected_on_app_posts(self):
        client = Client(enforce_csrf_checks=True)
        raw_token, record = generate_login_token()
        path = f"/enter/{raw_token}/"
        page = client.get(path)
        self.assertEqual(page.status_code, 200)
        response = client.post(
            path,
            {"csrfmiddlewaretoken": self._csrf_token(client)},
            HTTP_ORIGIN="null",
        )
        self.assertEqual(response.status_code, 403)
        record.refresh_from_db()
        self.assertIsNone(record.used_at)
        self.assertFalse(client.session.get(SESSION_KEY))

        logged_in = Client(enforce_csrf_checks=True)
        self._login_with_browser_origin(logged_in)
        with patch("lottery.views.sync_draws") as sync:
            response = logged_in.post(
                "/refresh/",
                {"csrfmiddlewaretoken": self._csrf_token(logged_in)},
                HTTP_ORIGIN="null",
            )
        self.assertEqual(response.status_code, 403)
        sync.assert_not_called()

    def test_login_help_page_is_public_and_friendly(self):
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lottery/login_help.html")
        self.assertContains(response, "请使用家人发给你的专属登录链接")
        self.assertContains(response, "24 小时")
        self.assertNotContains(response, 'href="/auto/"')
        self.assertNotContains(response, 'href="/logout"')

    def test_authenticated_user_can_use_protected_pages(self):
        login_test_client(self.client)
        with patch("lottery.views.sync_draws", return_value=None):
            home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertTemplateUsed(home, "lottery/index.html")
        self.assertContains(home, "开奖数据与选号命中统计")

        auto = self.client.get("/auto/")
        self.assertEqual(auto.status_code, 200)
        self.assertTemplateUsed(auto, "lottery/auto_pick.html")
        self.assertContains(auto, "开始选号")

    def test_main_page_has_no_visible_logout_button(self):
        login_test_client(self.client)
        response = self.client.get("/auto/")
        self.assertNotContains(response, "退出")
        self.assertNotContains(response, "注销")
        self.assertNotContains(response, "/logout")

    def test_nav_links_hidden_on_login_pages_but_present_after_login(self):
        response = Client().get("/login/")
        self.assertNotContains(response, 'href="/auto/"')
        login_test_client(self.client)
        response = self.client.get("/auto/")
        self.assertContains(response, 'href="/auto/"')
        self.assertContains(response, 'href="/"')

    def test_admin_login_is_not_gated_by_lottery_login(self):
        response = self.client.get("/admin/login/")
        self.assertEqual(response.status_code, 200)


class RevokeAccessCommandTests(TestCase):
    def test_revoke_invalidates_unused_links_and_logs_out_all_lottery_devices(self):
        unused_raw, unused_record = generate_login_token()
        used_raw, _used_record = generate_login_token()
        device_a = Client()
        device_b = Client()
        self.assertEqual(device_a.get(f"/enter/{used_raw}/").status_code, 200)
        self.assertEqual(device_a.post(f"/enter/{used_raw}/").status_code, 302)
        raw_b, _record_b = generate_login_token()
        self.assertEqual(device_b.get(f"/enter/{raw_b}/").status_code, 200)
        self.assertEqual(device_b.post(f"/enter/{raw_b}/").status_code, 302)
        self.assertEqual(Session.objects.count(), 2)

        out = io.StringIO()
        call_command("revoke_access", stdout=out)

        unused_record.refresh_from_db()
        self.assertIsNotNone(unused_record.revoked_at)
        self.assertEqual(Session.objects.count(), 0)
        for client in (device_a, device_b):
            with self.subTest(client=id(client)):
                response = client.get("/auto/")
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], "/login/")
        # 未使用链接被撤销后，与无效/过期链接一样友好失败（GET 与 POST 均如此）。
        for method in ("get", "post"):
            with self.subTest(method=method):
                response = getattr(Client(), method)(f"/enter/{unused_raw}/")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "登录链接已撤销")
        self.assertIn("已撤销未使用的登录链接 1 条", out.getvalue())
        self.assertIn("已注销已登录设备会话 2 个", out.getvalue())

    def test_revoke_keeps_non_lottery_sessions(self):
        other = Client()
        session = other.session
        session["not_lottery"] = True
        session.save()
        other_session_key = session.session_key

        call_command("revoke_access", stdout=io.StringIO())

        self.assertTrue(Session.objects.filter(pk=other_session_key).exists())


class MultiDeviceTests(TestCase):
    def test_each_device_has_its_own_link_and_session(self):
        raw_a, _record_a = generate_login_token()
        raw_b, _record_b = generate_login_token()
        device_a = Client()
        device_b = Client()
        self.assertEqual(device_a.get(f"/enter/{raw_a}/").status_code, 200)
        self.assertEqual(device_a.post(f"/enter/{raw_a}/").status_code, 302)
        self.assertEqual(device_b.get(f"/enter/{raw_b}/").status_code, 200)
        self.assertEqual(device_b.post(f"/enter/{raw_b}/").status_code, 302)
        with patch("lottery.views.sync_draws", return_value=None):
            self.assertEqual(device_a.get("/").status_code, 200)
            self.assertEqual(device_b.get("/").status_code, 200)
        # 换设备复用旧链接失败（GET 与 POST 都提示已使用）。
        new_device = Client()
        for method in ("get", "post"):
            with self.subTest(method=method):
                response = getattr(new_device, method)(f"/enter/{raw_a}/")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "登录链接已使用")
                self.assertFalse(new_device.session.get(SESSION_KEY))
