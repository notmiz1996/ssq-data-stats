"""生产部署配置测试：STATIC_ROOT 与反向代理 HTTPS 开关。

这些测试覆盖 ``settings.py`` 中为正式部署新增的两项最小适配：

- ``STATIC_ROOT`` 指向 ``BASE_DIR / "staticfiles"``，且该目录已被 ``.gitignore`` 忽略；
- ``SECURE_PROXY_SSL_HEADER`` 默认不设置，只有显式 ``DJANGO_TRUST_PROXY_SSL=1`` 才启用，
  并且 Django 只在启用后才信任请求里的 ``X-Forwarded-Proto: https``。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings

from lottery.access import generate_login_token

PROXY_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


def _load_settings_in_subprocess(extra_env: dict[str, str]) -> dict:
    """在独立进程里导入 settings，模拟设置/不设置环境变量后的真实取值。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "DJANGO_TRUST_PROXY_SSL"
    }
    env.update(extra_env)
    script = (
        "import json\n"
        "import ssq_project.settings as s\n"
        "print(json.dumps({\n"
        "    'trust_proxy_ssl': getattr(s, 'TRUST_PROXY_SSL', None),\n"
        "    'secure_proxy_ssl_header': getattr(s, 'SECURE_PROXY_SSL_HEADER', None),\n"
        "}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=settings.BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(completed.stdout)


class StaticRootSettingsTests(SimpleTestCase):
    def test_static_root_is_base_dir_staticfiles(self):
        self.assertEqual(Path(settings.STATIC_ROOT), Path(settings.BASE_DIR) / "staticfiles")

    def test_staticfiles_directory_is_ignored_by_git(self):
        lines = [
            line.strip()
            for line in (Path(settings.BASE_DIR) / ".gitignore")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        self.assertIn("staticfiles/", lines)


class ProxySslSettingsTests(SimpleTestCase):
    def test_trust_proxy_ssl_is_disabled_by_default(self):
        values = _load_settings_in_subprocess({})
        self.assertFalse(values["trust_proxy_ssl"])
        self.assertIsNone(values["secure_proxy_ssl_header"])

    def test_trust_proxy_ssl_enabled_only_by_explicit_one(self):
        values = _load_settings_in_subprocess({"DJANGO_TRUST_PROXY_SSL": "1"})
        self.assertTrue(values["trust_proxy_ssl"])
        self.assertEqual(values["secure_proxy_ssl_header"], list(PROXY_HEADER))

        for raw in ("0", "true", "yes", "", " 1 "):
            with self.subTest(value=raw):
                values = _load_settings_in_subprocess({"DJANGO_TRUST_PROXY_SSL": raw})
                self.assertFalse(values["trust_proxy_ssl"])
                self.assertIsNone(values["secure_proxy_ssl_header"])

    def test_forwarded_proto_is_not_trusted_unconditionally(self):
        untrusted = RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="https")
        self.assertFalse(untrusted.is_secure())

        with override_settings(SECURE_PROXY_SSL_HEADER=PROXY_HEADER):
            trusted = RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="https")
            self.assertTrue(trusted.is_secure())
            plain = RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="http")
            self.assertFalse(plain.is_secure())


class ProxySslCsrfTests(TestCase):
    def test_https_origin_post_accepted_only_with_proxy_trust(self):
        # 默认不信任 X-Forwarded-Proto：HTTPS Origin 的 POST 被 CSRF 来源校验拒绝，
        # token 不被消费。
        client = Client(enforce_csrf_checks=True)
        raw_token, record = generate_login_token()
        path = f"/enter/{raw_token}/"
        self.assertEqual(
            client.get(path, HTTP_X_FORWARDED_PROTO="https").status_code, 200
        )
        csrf_token = client.cookies[settings.CSRF_COOKIE_NAME].value
        rejected = client.post(
            path,
            {"csrfmiddlewaretoken": csrf_token},
            HTTP_ORIGIN="https://testserver",
            HTTP_X_FORWARDED_PROTO="https",
        )
        self.assertEqual(rejected.status_code, 403)
        record.refresh_from_db()
        self.assertIsNone(record.used_at)

        # 开启可信代理开关后，Django 认为请求是 HTTPS，同源 HTTPS POST 通过并登录。
        raw_token_2, record_2 = generate_login_token()
        path_2 = f"/enter/{raw_token_2}/"
        trusted_client = Client(enforce_csrf_checks=True)
        # 显式携带 Host，模拟 Nginx 的 ``proxy_set_header Host $host;``；
        # 否则测试客户端会用 SERVER_PORT=80 拼出 ``testserver:80``，与 HTTPS 默认端口不符。
        trusted_host = {"HTTP_HOST": "testserver", "HTTP_X_FORWARDED_PROTO": "https"}
        with override_settings(SECURE_PROXY_SSL_HEADER=PROXY_HEADER):
            page = trusted_client.get(path_2, **trusted_host)
            self.assertEqual(page.status_code, 200)
            csrf_token_2 = trusted_client.cookies[settings.CSRF_COOKIE_NAME].value
            accepted = trusted_client.post(
                path_2,
                {"csrfmiddlewaretoken": csrf_token_2},
                HTTP_ORIGIN="https://testserver",
                **trusted_host,
            )
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(accepted["Location"], "/")
        record_2.refresh_from_db()
        self.assertIsNotNone(record_2.used_at)
