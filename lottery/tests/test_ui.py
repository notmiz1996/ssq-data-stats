"""界面回归：共享模板的可访问性钩子、离线资源与设计令牌对比度（g-007）。"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from lottery.access import generate_login_token
from lottery.tests.helpers import login_test_client

_VAR_RE = re.compile(r"--([A-Za-z0-9-]+)\s*:\s*([^;]+);")
_STYLE_RE = re.compile(r"<style>(.*?)</style>", re.S)
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _contrast_ratio(foreground: str, background: str) -> float:
    def channel(value: int) -> float:
        value /= 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    def luminance(hex_color: str) -> float:
        red, green, blue = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
        return (
            0.2126 * channel(red)
            + 0.7152 * channel(green)
            + 0.0722 * channel(blue)
        )

    light, dark = sorted(
        (luminance(foreground), luminance(background)), reverse=True
    )
    return (light + 0.05) / (dark + 0.05)


class SharedTemplateAccessibilityTests(TestCase):
    def _assert_shared_hooks(self, response):
        html = response.content.decode("utf-8")
        self.assertContains(response, 'class="skip-link"')
        self.assertContains(response, 'href="#main"')
        self.assertContains(response, 'id="main"')
        self.assertContains(response, 'lang="zh-CN"')
        self.assertContains(response, "page--auth")
        self.assertEqual(html.count("<h1"), 1)
        # 不引入 CDN / 外部样式脚本 / 外部字体 / 构建产物。
        self.assertNotRegex(html, r"<script[^>]+\bsrc=")
        self.assertNotRegex(html, r"<link[^>]+\bhref=\"https?://")
        self.assertNotRegex(html, r"@import")
        self.assertNotRegex(html, r"url\(\s*[\"']?https?://")

    def test_login_pages_share_skip_link_main_landmark_and_offline_assets(self):
        raw_valid, _record = generate_login_token()
        responses = [
            self.client.get("/login/"),
            self.client.get(f"/enter/{raw_valid}/"),
            self.client.get("/enter/not-a-real-token-ui-check/"),
        ]
        for response in responses:
            with self.subTest(path=response.request["PATH_INFO"]):
                self.assertEqual(response.status_code, 200)
                self._assert_shared_hooks(response)

        self.assertContains(responses[0], "怎么登录")
        self.assertContains(responses[1], 'method="post"')
        self.assertContains(responses[1], "点击登录")
        self.assertContains(responses[2], 'role="alert"')
        self.assertContains(responses[2], "查看登录说明")

    def test_pages_expose_desktop_layout_hooks_and_44px_target_tokens(self):
        self.assertContains(self.client.get("/login/"), "--size-control: 2.75rem;")
        self.assertContains(self.client.get("/login/"), "--size-ball: 2.75rem;")

        login_test_client(self.client)
        report = SimpleNamespace(
            mode_label="增量", created=0, updated=0, stored=0, latest_issue=""
        )
        with patch("lottery.views.sync_draws", return_value=report):
            stats = self.client.get("/")
        self.assertContains(stats, "filter-columns")
        self.assertContains(stats, "filter-col--conditions")
        self.assertContains(stats, "filter-col--numbers")
        self.assertContains(stats, "--container: 80rem;")

        auto = self.client.get("/auto/")
        self.assertContains(auto, "auto-layout")
        self.assertContains(auto, "auto-method-col")
        self.assertContains(auto, "auto-input-col")


class DesignTokenContrastTests(TestCase):
    def setUp(self):
        self.html = self.client.get("/login/").content.decode("utf-8")
        style = _STYLE_RE.search(self.html)
        self.assertIsNotNone(style)
        self.raw_tokens = {
            name: value.strip()
            for name, value in _VAR_RE.findall(style.group(1))
        }

    def resolve(self, name, seen=None):
        seen = seen or set()
        if name in seen:
            raise AssertionError(f"循环令牌引用：{name}")
        seen.add(name)
        value = self.raw_tokens[name]
        match = re.fullmatch(r"var\(--([A-Za-z0-9-]+)\)", value)
        if match:
            return self.resolve(match.group(1), seen)
        return value

    def test_control_borders_and_focus_meet_non_text_contrast(self):
        # 修复 g-005 评审 P2：控件描边/边界非文本对比 ≥3:1。
        pairs = [
            ("color-border-control", "color-surface", 3.0),
            ("color-border-control", "color-page", 3.0),
            ("color-border-control", "color-surface-sunken", 3.0),
            ("color-focus", "color-surface", 3.0),
            ("color-focus", "color-page", 3.0),
        ]
        for foreground, background, minimum in pairs:
            with self.subTest(fg=foreground, bg=background):
                fg_value = self.resolve(foreground)
                bg_value = self.resolve(background)
                self.assertRegex(fg_value, _HEX_RE)
                self.assertRegex(bg_value, _HEX_RE)
                ratio = _contrast_ratio(fg_value, bg_value)
                self.assertGreaterEqual(
                    round(ratio, 2),
                    minimum,
                    f"{foreground} {fg_value} on {background} {bg_value} = {ratio:.2f}:1",
                )

    def test_text_and_semantic_pairs_meet_wcag_contrast(self):
        pairs = [
            ("color-text", "color-surface", 4.5),
            ("color-text", "color-page", 4.5),
            ("color-text-2", "color-surface", 4.5),
            ("color-text-3", "color-surface", 4.5),
            ("color-text-3", "color-page", 4.5),
            ("color-text-3", "color-surface-sunken", 4.5),
            ("color-text-inverse", "color-action", 4.5),
            ("success-text", "success-bg", 4.5),
            ("error-text", "error-bg", 4.5),
            ("info-text", "info-bg", 4.5),
            ("red-600", "red-50", 4.5),
            ("blue-600", "blue-50", 4.5),
        ]
        for foreground, background, minimum in pairs:
            with self.subTest(fg=foreground, bg=background):
                fg_value = self.resolve(foreground)
                bg_value = self.resolve(background)
                self.assertRegex(fg_value, _HEX_RE)
                self.assertRegex(bg_value, _HEX_RE)
                ratio = _contrast_ratio(fg_value, bg_value)
                self.assertGreaterEqual(
                    round(ratio, 2),
                    minimum,
                    f"{foreground} {fg_value} on {background} {bg_value} = {ratio:.2f}:1",
                )
