"""Django admin「登录链接管理」测试（g-006 补充需求）。

覆盖：仅 superuser 可用、只读列表与脱敏哈希、生成链接/二维码、
基础 URL 缺失/非法、Host 头不被采信、撤销确认与效果、
当前/其他 admin 会话保留以及 CSRF。
"""

from __future__ import annotations

import base64
import io
import os
import re
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlparse

import segno
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import formats, timezone

from lottery.access import (
    SESSION_KEY,
    consume_login_token,
    generate_login_token,
    hash_login_token,
)
from lottery.models import LoginToken
from lottery.qr import QRCodeError
from lottery.tests.helpers import login_test_client

ADMIN_BASE = "https://lottery.example.com"
DATA_URI_RE = re.compile(r"data:image/png;base64,([A-Za-z0-9+/=]+)")
CSRF_INPUT_RE = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')


def make_png_bytes(url: str) -> bytes:
    buffer = io.BytesIO()
    segno.make(url, error="m").save(buffer, kind="png", scale=10, border=4)
    return buffer.getvalue()


@contextmanager
def base_url(value: str):
    """settings 中配置基础 URL，同时清空两个环境变量覆盖项。"""
    with override_settings(LOGIN_BASE_URL=value), patch.dict(
        os.environ, {"LOGIN_BASE_URL": "", "PUBLIC_BASE_URL": ""}
    ):
        yield


@contextmanager
def no_base_url():
    """基础 URL 完全缺失（settings 与环境变量均为空）。"""
    with override_settings(LOGIN_BASE_URL=""), patch.dict(
        os.environ, {"LOGIN_BASE_URL": "", "PUBLIC_BASE_URL": ""}
    ):
        yield


def find_urls(response, base: str = ADMIN_BASE) -> list[str]:
    pattern = re.escape(base) + r"/enter/[A-Za-z0-9_-]+/"
    return re.findall(pattern, response.content.decode("utf-8"))


def find_qr_png(response) -> bytes:
    match = DATA_URI_RE.search(response.content.decode("utf-8"))
    if not match:
        raise AssertionError("响应中没有找到 PNG 二维码 data URI")
    return base64.b64decode(match.group(1))


def find_csrf_token(response) -> str:
    match = CSRF_INPUT_RE.search(response.content.decode("utf-8"))
    if not match:
        raise AssertionError("响应页面中没有找到 csrfmiddlewaretoken")
    return match.group(1)


class AdminTestBase(TestCase):
    PASSWORD = "Strong-Admin-Pass-123!"

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.superuser = User.objects.create_superuser(
            username="root", email="root@example.com", password=cls.PASSWORD
        )
        cls.other_superuser = User.objects.create_superuser(
            username="root2", email="root2@example.com", password=cls.PASSWORD
        )
        cls.staff = User.objects.create_user(
            username="staff",
            email="staff@example.com",
            password=cls.PASSWORD,
            is_staff=True,
        )

    def setUp(self):
        self.admin_url = reverse("admin:lottery_logintoken_changelist")
        self.add_url = reverse("admin:lottery_logintoken_add")
        env = patch.dict(os.environ, {"LOGIN_BASE_URL": "", "PUBLIC_BASE_URL": ""})
        env.start()
        self.addCleanup(env.stop)

    def admin_client(self, user=None) -> Client:
        client = Client()
        client.force_login(user or self.superuser)
        return client

    def login_via_admin_form(self, client: Client, user=None) -> Client:
        user = user or self.superuser
        response = client.post(
            "/admin/login/",
            {
                "username": user.username,
                "password": self.PASSWORD,
                "next": self.admin_url,
            },
        )
        self.assertEqual(response.status_code, 302)
        return client


class LoginTokenAdminPermissionTests(AdminTestBase):
    def test_anonymous_is_redirected_to_admin_login_and_cannot_generate_or_revoke(self):
        unused_raw, record = generate_login_token()
        device = Client()
        login_test_client(device)

        for path in (self.admin_url, self.add_url):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/admin/login/?next="))

        with no_base_url():
            response = self.client.post(
                self.admin_url, {"_generate_login_link": "1"}
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/admin/login/?next="))
        # 只有 login_test_client 建立会话时用掉的那条记录，匿名生成没有新增。
        self.assertEqual(LoginToken.objects.count(), 2)

        response = self.client.post(
            self.admin_url,
            {"_revoke_all_access": "1", "confirm_revoke": "1"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/admin/login/?next="))
        record.refresh_from_db()
        self.assertIsNone(record.revoked_at)
        self.assertEqual(device.get("/auto/").status_code, 200)

    def test_staff_with_all_token_permissions_is_denied_and_nothing_changes(self):
        perms = Permission.objects.filter(
            content_type__app_label="lottery",
            codename__in=[
                "view_logintoken",
                "add_logintoken",
                "change_logintoken",
                "delete_logintoken",
            ],
        )
        self.staff.user_permissions.add(*perms)
        client = self.admin_client(self.staff)

        unused_raw, record = generate_login_token()
        device = Client()
        login_test_client(device)

        self.assertEqual(client.get(self.admin_url).status_code, 403)
        self.assertEqual(client.get(self.add_url).status_code, 403)

        with base_url(ADMIN_BASE):
            response = client.post(
                self.admin_url, {"_generate_login_link": "1"}
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(LoginToken.objects.count(), 2)

        response = client.post(
            self.admin_url,
            {"_revoke_all_access": "1", "confirm_revoke": "1"},
        )
        self.assertEqual(response.status_code, 403)
        record.refresh_from_db()
        self.assertIsNone(record.revoked_at)
        self.assertEqual(device.get("/auto/").status_code, 200)

        # 普通 staff 虽然能进 admin 首页，但看不到登录链接模块。
        self.assertEqual(client.get("/admin/").status_code, 200)

    def test_admin_login_is_independent_from_lottery_login(self):
        # 1) 只通过一次性链接登录应用、没有登录 admin：访问 admin 页面被送去 admin 登录。
        app_only = Client()
        login_test_client(app_only)
        response = app_only.get(self.admin_url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/admin/login/?next="))

        # 2) 只用 Django admin 自身登录，不经过应用登录链接：admin 可用，但应用页仍需登录。
        admin = self.login_via_admin_form(Client())
        response = admin.get(self.admin_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "登录链接管理")
        with patch("lottery.views.sync_draws"):
            response = admin.get("/auto/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/login/")

    def test_superuser_can_open_management_page_with_security_headers(self):
        response = self.admin_client().get(self.admin_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(
            response, "admin/lottery/logintoken/change_list.html"
        )
        self.assertContains(response, "登录链接管理")
        self.assertContains(response, "生成新的登录链接")
        self.assertContains(response, "撤销全部访问")
        # admin 自带 never_cache，会追加 no-cache/max-age 等指令；no-store 必须在其中。
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertEqual(response["X-Robots-Tag"], "noindex")


class LoginTokenAdminReadOnlyTests(AdminTestBase):
    def test_list_shows_times_status_and_masked_hash_but_never_raw_token(self):
        raw_active, active = generate_login_token()
        raw_used, used = generate_login_token()
        self.assertEqual(consume_login_token(raw_used), "ok")
        raw_expired, expired = generate_login_token()
        expired.expires_at = timezone.now() - timedelta(minutes=5)
        expired.save(update_fields=["expires_at"])
        raw_revoked, revoked = generate_login_token()
        revoked.revoked_at = timezone.now()
        revoked.save(update_fields=["revoked_at"])

        client = self.admin_client()
        response = client.get(self.admin_url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        for header in ("创建时间", "过期时间", "使用时间", "撤销时间", "状态"):
            with self.subTest(header=header):
                self.assertIn(header, content)

        for record in (active, used, expired, revoked):
            masked = f"{record.token_hash[:10]}…{record.token_hash[-6:]}"
            with self.subTest(record=record.pk):
                self.assertIn(masked, content)
                self.assertNotIn(record.token_hash, content)

        for label in ("有效", "已使用", "已过期", "已撤销"):
            with self.subTest(label=label):
                self.assertIn(label, content)

        for record, field in (
            (active, "created_at"),
            (active, "expires_at"),
            (used, "used_at"),
            (revoked, "revoked_at"),
        ):
            localized = timezone.localtime(getattr(record, field))
            shown = formats.date_format(localized, "DATETIME_FORMAT")
            with self.subTest(field=field, value=shown):
                self.assertIn(shown, content)

        # 列表不提供旧链接明文或重新显示旧二维码的入口。
        for raw in (raw_active, raw_used, raw_expired, raw_revoked):
            self.assertNotIn(raw, content)
        self.assertNotIn("data:image/png", content)

    def test_no_default_add_or_edit_form_can_write_hash(self):
        raw_token, record = generate_login_token()
        client = self.admin_client()

        self.assertEqual(client.get(self.add_url).status_code, 403)
        list_response = client.get(self.admin_url)
        self.assertNotContains(list_response, self.add_url)
        self.assertContains(list_response, "data:image/png", count=0)

        change_url = reverse(
            "admin:lottery_logintoken_change", args=[record.pk]
        )
        detail = client.get(change_url)
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, 'name="_save"')
        self.assertNotContains(detail, raw_token)

        new_hash = "0" * 64
        response = client.post(
            change_url,
            {
                "token_hash": new_hash,
                "expires_at": timezone.localtime(record.expires_at).isoformat(),
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 403)
        record.refresh_from_db()
        self.assertEqual(record.token_hash, hash_login_token(raw_token))
        self.assertNotEqual(record.token_hash, new_hash)

        delete_url = reverse(
            "admin:lottery_logintoken_delete", args=[record.pk]
        )
        self.assertEqual(client.get(delete_url).status_code, 403)
        self.assertTrue(LoginToken.objects.filter(pk=record.pk).exists())


class LoginTokenAdminGenerateTests(AdminTestBase):
    def test_generate_shows_full_url_and_qr_once_and_link_uses_confirm_flow(self):
        client = self.admin_client()
        with base_url(ADMIN_BASE):
            response = client.post(
                self.admin_url, {"_generate_login_link": "1"}, follow=False
            )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(
            response, "admin/lottery/logintoken/change_list.html"
        )
        content = response.content.decode("utf-8")
        urls = find_urls(response)
        self.assertEqual(len(urls), 1)
        url = urls[0]
        self.assertEqual(content.count(url), 1)
        token = re.search(r"/enter/([A-Za-z0-9_-]+)/", url).group(1)

        record = LoginToken.objects.get()
        self.assertEqual(record.token_hash, hash_login_token(token))
        self.assertNotEqual(record.token_hash, token)
        self.assertIsNone(record.used_at)
        self.assertIsNone(record.revoked_at)
        delta = (record.expires_at - record.created_at).total_seconds()
        self.assertAlmostEqual(delta, 24 * 3600, delta=5)

        self.assertIn("data:image/png;base64,", content)
        self.assertIn('download="login-qr.png"', content)
        self.assertContains(response, "完整登录链接")
        qr_png = find_qr_png(response)
        self.assertEqual(qr_png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(qr_png, make_png_bytes(url))
        # 负向对照：编码内容多一个字符时二维码应不同。
        self.assertNotEqual(qr_png, make_png_bytes(url + "x"))

        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

        # 链接仍走现有确认页流程：GET 只展示确认页，POST 后才登录。
        visitor = Client()
        path = urlparse(url).path
        page = visitor.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertTemplateUsed(page, "lottery/login_confirm.html")
        record.refresh_from_db()
        self.assertIsNone(record.used_at)
        self.assertFalse(visitor.session.get(SESSION_KEY))
        self.assertEqual(visitor.post(path).status_code, 302)
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)

        # 明文 URL/二维码不会在后续列表中再次出现；数据库只留哈希。
        list_response = client.get(self.admin_url)
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, url)
        self.assertNotContains(list_response, token)
        self.assertNotContains(list_response, "data:image/png;base64,")
        self.assertTrue(
            LoginToken.objects.filter(
                pk=record.pk, token_hash=hash_login_token(token)
            ).exists()
        )

    def test_generate_uses_login_or_public_base_url_from_environment(self):
        for env_name in ("LOGIN_BASE_URL", "PUBLIC_BASE_URL"):
            with self.subTest(env_name=env_name):
                LoginToken.objects.all().delete()
                client = self.admin_client()
                base = f"https://{env_name.lower()}.example.com"
                with override_settings(LOGIN_BASE_URL=""), patch.dict(
                    os.environ,
                    {"LOGIN_BASE_URL": "", "PUBLIC_BASE_URL": ""},
                ):
                    os.environ[env_name] = base
                    response = client.post(
                        self.admin_url, {"_generate_login_link": "1"}
                    )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(find_urls(response, base)), 1)
                self.assertEqual(LoginToken.objects.count(), 1)

    def test_missing_base_url_shows_error_without_creating_token_or_qr(self):
        client = self.admin_client()
        with no_base_url():
            response = client.post(
                self.admin_url, {"_generate_login_link": "1"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "缺少登录链接基础 URL")
        self.assertEqual(LoginToken.objects.count(), 0)
        self.assertNotContains(response, "data:image/png")
        self.assertNotContains(response, "/enter/")

    def test_invalid_base_url_shows_error_without_creating_token(self):
        client = self.admin_client()
        for bad in ("not-a-url", "ftp://example.com", "https://example.com?x=1"):
            with self.subTest(base=bad):
                with base_url(bad):
                    response = client.post(
                        self.admin_url, {"_generate_login_link": "1"}
                    )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "登录链接基础 URL 配置无效")
                self.assertEqual(LoginToken.objects.count(), 0)
                self.assertNotContains(response, "data:image/png")

    @override_settings(ALLOWED_HOSTS=["testserver", "evil.example.com"])
    def test_base_url_is_never_inferred_from_request_host_header(self):
        client = self.admin_client()
        with no_base_url():
            response = client.post(
                self.admin_url,
                {"_generate_login_link": "1"},
                HTTP_HOST="evil.example.com",
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "缺少登录链接基础 URL")
        self.assertEqual(LoginToken.objects.count(), 0)
        self.assertNotContains(response, "evil.example.com/enter/")

        with base_url("https://configured.example.com"):
            response = client.post(
                self.admin_url,
                {"_generate_login_link": "1"},
                HTTP_HOST="evil.example.com",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(find_urls(response, "https://configured.example.com")), 1)
        self.assertNotContains(response, "evil.example.com/enter/")

    def test_repeat_generation_creates_distinct_links_without_redisplaying_old(self):
        client = self.admin_client()
        with base_url(ADMIN_BASE):
            first = client.post(self.admin_url, {"_generate_login_link": "1"})
            second = client.post(self.admin_url, {"_generate_login_link": "1"})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        url1 = find_urls(first)[0]
        url2 = find_urls(second)[0]
        self.assertNotEqual(url1, url2)
        self.assertEqual(LoginToken.objects.count(), 2)
        # 第二次响应只显示新链接，不回显上一次的链接/二维码。
        self.assertNotContains(second, url1)
        self.assertNotContains(second, url1.split("/enter/")[1].rstrip("/"))
        self.assertIn(url2, second.content.decode("utf-8"))

        list_response = client.get(self.admin_url)
        self.assertNotContains(list_response, url1)
        self.assertNotContains(list_response, url2)
        self.assertNotContains(list_response, "data:image/png")
        for record in LoginToken.objects.all():
            self.assertContains(
                list_response, f"{record.token_hash[:10]}…{record.token_hash[-6:]}"
            )

    def test_qr_failure_shows_error_and_leaves_no_token(self):
        client = self.admin_client()
        with base_url(ADMIN_BASE), patch(
            "lottery.admin.login_qr_data_uri",
            side_effect=QRCodeError("模拟二维码生成失败"),
        ):
            response = client.post(
                self.admin_url, {"_generate_login_link": "1"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "二维码生成失败")
        self.assertEqual(LoginToken.objects.count(), 0)
        self.assertNotContains(response, "data:image/png")
        self.assertNotContains(response, "/enter/")

    def test_generate_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        with base_url(ADMIN_BASE):
            # 未带 CSRF token 的 POST 被拒绝，且不创建链接。
            response = client.post(
                self.admin_url, {"_generate_login_link": "1"}
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(LoginToken.objects.count(), 0)

            page = client.get(self.admin_url)
            self.assertEqual(page.status_code, 200)
            csrf_token = client.cookies[settings.CSRF_COOKIE_NAME].value
            # 真实浏览器会带同源 Origin 头；Django 的 CSRF 来源校验必须通过。
            response = client.post(
                self.admin_url,
                {
                    "_generate_login_link": "1",
                    "csrfmiddlewaretoken": csrf_token,
                },
                HTTP_ORIGIN="http://testserver",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(LoginToken.objects.count(), 1)
        self.assertEqual(len(find_urls(response)), 1)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")


class LoginTokenAdminBrowserCsrfTests(AdminTestBase):
    """回归：真实浏览器表单 POST 会带同源 Origin，不能被页面的 Referrer-Policy 破坏。"""

    def test_forms_work_with_matching_origin_and_same_origin_referrer_policy(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        origin = "http://testserver"
        with base_url(ADMIN_BASE):
            page = client.get(self.admin_url)
            self.assertEqual(page.status_code, 200)
            # 旧实现给页面设 Referrer-Policy: no-referrer；Chromium/Edge 在这种页面
            # 提交表单会发送 Origin: null，Django CSRF 因此返回 403。
            self.assertEqual(page["Referrer-Policy"], "same-origin")
            self.assertNotEqual(page["Referrer-Policy"], "no-referrer")
            self.assertIn("no-store", page["Cache-Control"])
            token = find_csrf_token(page)

            generated = client.post(
                self.admin_url,
                {"_generate_login_link": "1", "csrfmiddlewaretoken": token},
                HTTP_ORIGIN=origin,
            )
            self.assertEqual(generated.status_code, 200)
            self.assertEqual(len(find_urls(generated)), 1)
            self.assertIn("no-store", generated["Cache-Control"])
            self.assertEqual(generated["Referrer-Policy"], "same-origin")
            generated_html = generated.content.decode("utf-8")
            self.assertIn('name="_generate_login_link"', generated_html)
            self.assertIn('name="_revoke_all_access"', generated_html)

            # 生成成功后同一页面仍带表单，必须可以继续用页面内 CSRF token 提交撤销。
            revoke_token = find_csrf_token(generated)
            revoked = client.post(
                self.admin_url,
                {
                    "_revoke_all_access": "1",
                    "confirm_revoke": "1",
                    "csrfmiddlewaretoken": revoke_token,
                },
                HTTP_ORIGIN=origin,
            )
        self.assertEqual(revoked.status_code, 302)
        self.assertEqual(revoked["Location"], self.admin_url)
        self.assertIn("no-store", revoked["Cache-Control"])
        self.assertEqual(revoked["Referrer-Policy"], "same-origin")
        self.assertIsNotNone(LoginToken.objects.get().revoked_at)
        # 当前管理员会话保持登录。
        self.assertEqual(client.get(self.admin_url).status_code, 200)

    def test_null_origin_is_still_rejected_even_with_valid_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        with base_url(ADMIN_BASE):
            page = client.get(self.admin_url)
            self.assertEqual(page.status_code, 200)
            token = find_csrf_token(page)
            response = client.post(
                self.admin_url,
                {"_generate_login_link": "1", "csrfmiddlewaretoken": token},
                HTTP_ORIGIN="null",
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(LoginToken.objects.count(), 0)


class LoginTokenAdminRevokeTests(AdminTestBase):
    def test_revoke_requires_confirmation_and_reports_success(self):
        _raw, record = generate_login_token()
        device = Client()
        login_test_client(device)
        client = self.admin_client()

        # 未勾选确认：不撤销、不登出，给出明确失败反馈。
        response = client.post(
            self.admin_url, {"_revoke_all_access": "1"}, follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "未撤销访问")
        record.refresh_from_db()
        self.assertIsNone(record.revoked_at)
        self.assertEqual(device.get("/auto/").status_code, 200)

        # 勾选确认后再 POST：撤销有效，并给出成功反馈。
        response = client.post(
            self.admin_url,
            {"_revoke_all_access": "1", "confirm_revoke": "1"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已撤销未使用的登录链接 1 条")
        self.assertContains(response, "当前管理后台登录已保留")
        record.refresh_from_db()
        self.assertIsNotNone(record.revoked_at)
        app_response = device.get("/auto/")
        self.assertEqual(app_response.status_code, 302)
        self.assertEqual(app_response["Location"], "/login/")
        # 当前 admin 仍登录。
        self.assertEqual(client.get(self.admin_url).status_code, 200)

    def test_revoke_logs_out_app_sessions_but_keeps_current_and_other_admin_sessions(self):
        unused_raw, unused_record = generate_login_token()
        used_raw, used_record = generate_login_token()
        self.assertEqual(consume_login_token(used_raw), "ok")
        device = Client()
        login_test_client(device)

        current_admin = self.admin_client()
        login_test_client(current_admin)  # 同一会话同时有 admin 登录与应用登录态

        other_admin = Client()
        other_admin.force_login(self.other_superuser)
        login_test_client(other_admin)  # 带应用登录态的其他 admin 会话

        admin_only = self.admin_client()  # 只有 admin 登录

        with patch("lottery.views.sync_draws", return_value=None):
            for session_client in (current_admin, other_admin):
                self.assertEqual(session_client.get("/auto/").status_code, 200)
        self.assertEqual(device.get("/auto/").status_code, 200)
        self.assertEqual(admin_only.get(self.admin_url).status_code, 200)
        self.assertEqual(admin_only.get("/auto/").status_code, 302)
        self.assertEqual(Session.objects.count(), 4)

        response = current_admin.post(
            self.admin_url,
            {"_revoke_all_access": "1", "confirm_revoke": "1"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.admin_url)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")

        # 所有未使用链接失效；已使用链接保持“已使用”，不会被改写。
        unused_record.refresh_from_db()
        used_record.refresh_from_db()
        self.assertIsNotNone(unused_record.revoked_at)
        self.assertIsNotNone(used_record.used_at)
        self.assertIsNone(used_record.revoked_at)

        # 应用会话全部被注销（设备端需要新链接）。
        for app_client in (device, current_admin, other_admin):
            with self.subTest(client=id(app_client)):
                app_response = app_client.get("/auto/")
                self.assertEqual(app_response.status_code, 302)
                self.assertEqual(app_response["Location"], "/login/")

        # 当前管理员与其他管理后台会话都保持登录，不受撤销影响。
        self.assertEqual(current_admin.get(self.admin_url).status_code, 200)
        self.assertEqual(other_admin.get(self.admin_url).status_code, 200)
        self.assertEqual(admin_only.get(self.admin_url).status_code, 200)
        self.assertEqual(Session.objects.count(), 3)

        # 被撤销的未使用链接打开时给出“已撤销”提示。
        response = Client().get(f"/enter/{unused_raw}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "登录链接已撤销")

    def test_revoke_requires_csrf(self):
        _raw, record = generate_login_token()
        device = Client()
        login_test_client(device)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)

        response = client.post(
            self.admin_url,
            {"_revoke_all_access": "1", "confirm_revoke": "1"},
        )
        self.assertEqual(response.status_code, 403)
        record.refresh_from_db()
        self.assertIsNone(record.revoked_at)
        self.assertEqual(device.get("/auto/").status_code, 200)

        page = client.get(self.admin_url)
        self.assertEqual(page.status_code, 200)
        csrf_token = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post(
            self.admin_url,
            {
                "_revoke_all_access": "1",
                "confirm_revoke": "1",
                "csrfmiddlewaretoken": csrf_token,
            },
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        record.refresh_from_db()
        self.assertIsNotNone(record.revoked_at)
        self.assertEqual(device.get("/auto/").status_code, 302)

    def test_management_command_preserves_admin_login_with_app_session(self):
        current_admin = self.admin_client()
        login_test_client(current_admin)
        device = Client()
        login_test_client(device)
        out = io.StringIO()

        call_command("revoke_access", stdout=out)

        self.assertIn("已注销已登录设备会话 2 个", out.getvalue())
        # admin 登录被保留；应用登录态被移除。
        self.assertEqual(current_admin.get(self.admin_url).status_code, 200)
        self.assertEqual(current_admin.get("/auto/").status_code, 302)
        self.assertEqual(device.get("/auto/").status_code, 302)
