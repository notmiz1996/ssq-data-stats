import html
import random
import re
from itertools import combinations
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from lottery.models import RED_MAX, RED_MIN
from lottery.picker import (
    MAX_TICKETS,
    METHOD_DANTUO,
    METHOD_DUPLEX,
    METHOD_COVER4,
    METHOD_COVER5,
    METHOD_LABELS,
    METHOD_ORDER,
    METHOD_RANDOM,
    PickError,
    generate_cover,
    generate_dantuo,
    generate_duplex,
    generate_random,
)
from lottery.tests.helpers import login_test_client


def assert_valid_tickets(test, tickets, max_tickets=MAX_TICKETS):
    """所有方法共用的完整注不变量：6 红升序 + 1 蓝、互不重复、合法范围。"""
    test.assertLessEqual(len(tickets), max_tickets)
    seen = set()
    for reds, blue in tickets:
        test.assertEqual(len(reds), 6)
        test.assertEqual(len(set(reds)), 6)
        test.assertEqual(list(reds), sorted(reds))
        test.assertTrue(all(RED_MIN <= n <= RED_MAX for n in reds))
        test.assertTrue(1 <= blue <= 16)
        test.assertNotIn((reds, blue), seen)
        seen.add((reds, blue))


def assert_cover_guarantee(test, pool, tickets, level):
    """穷举派生：对池内每一个 6 元开奖子集 W，存在一注 T 满足 |T∩W| >= level。"""
    pool = list(pool)
    index = {number: position for position, number in enumerate(pool)}
    ticket_masks = []
    for reds, _blue in tickets:
        test.assertEqual(len(reds), 6)
        test.assertEqual(len(set(reds)), 6)
        mask = 0
        for number in reds:
            test.assertIn(number, index)
            mask |= 1 << index[number]
        ticket_masks.append(mask)

    for world in combinations(range(len(pool)), 6):
        world_mask = 0
        for position in world:
            world_mask |= 1 << position
        covered = any(
            (world_mask & ticket_mask).bit_count() >= level
            for ticket_mask in ticket_masks
        )
        test.assertTrue(covered, f"开奖子集 {world} 未被覆盖")


COPY_LINE_RE = re.compile(r"^\d{2}(?: \d{2}){5} \+ \d{2}$")


def copy_payload(response):
    """读取结果区隐藏 textarea 中暴露的复制文本（不依赖浏览器）。"""
    body = response.content.decode(response.charset)
    match = re.search(
        r'<textarea[^>]*\bid="copy-payload"[^>]*>(.*?)</textarea>',
        body,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError("页面缺少 id=copy-payload 的隐藏复制文本节点")
    return html.unescape(match.group(1))


def displayed_tickets(response):
    """按表格行顺序解析页面展示的号码，用于核对复制文本顺序。"""
    body = response.content.decode(response.charset)
    table_body = body.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    tickets = []
    for row in re.findall(r"<tr>(.*?)</tr>", table_body, re.DOTALL):
        reds = tuple(
            int(number)
            for number in re.findall(
                r'mini-ball mini-ball--red">(\d{2})<', row
            )
        )
        blue_match = re.search(
            r'mini-ball mini-ball--blue">(\d{2})<', row
        )
        if blue_match is None:
            raise AssertionError("结果行缺少蓝球")
        tickets.append((reds, int(blue_match.group(1))))
    return tickets


def expected_copy_text(tickets):
    return "\n".join(
        "{} + {:02d}".format(
            " ".join(f"{number:02d}" for number in reds), blue
        )
        for reds, blue in tickets
    )


class PickerRandomTests(SimpleTestCase):
    def test_spec_example_generates_50_unique_tickets_containing_specified_reds(self):
        outcome = generate_random([10, 13, 25], [], 50, rng=random.Random(1))

        self.assertEqual(outcome.method, METHOD_RANDOM)
        self.assertEqual(outcome.method_label, "指定号码随机出号")
        self.assertEqual(outcome.count, 50)
        self.assertEqual(outcome.amount, 100)
        assert_valid_tickets(self, outcome.tickets)
        for reds, _blue in outcome.tickets:
            self.assertTrue({10, 13, 25}.issubset(reds))

    def test_fixed_single_blue_is_used_by_every_ticket(self):
        outcome = generate_random([], [9], 20, rng=random.Random(2))
        self.assertEqual(outcome.count, 20)
        self.assertTrue(all(blue == 9 for _reds, blue in outcome.tickets))

    def test_multiple_blues_are_balanced_as_far_as_possible(self):
        outcome = generate_random([], [1, 2, 3], 10, rng=random.Random(3))
        counts = {blue: 0 for blue in (1, 2, 3)}
        for _reds, blue in outcome.tickets:
            self.assertIn(blue, counts)
            counts[blue] += 1
        self.assertEqual(sum(counts.values()), 10)
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_no_blue_selected_uses_all_sixteen_blues_balanced(self):
        outcome = generate_random([], [], 50, rng=random.Random(4))
        counts = {blue: 0 for blue in range(1, 17)}
        for _reds, blue in outcome.tickets:
            counts[blue] += 1
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_six_fixed_reds_allow_all_sixteen_blues(self):
        outcome = generate_random([1, 2, 3, 4, 5, 6], [], 16, rng=random.Random(5))
        self.assertEqual(outcome.count, 16)
        self.assertEqual(len({blue for _reds, blue in outcome.tickets}), 16)
        self.assertTrue(
            all(reds == (1, 2, 3, 4, 5, 6) for reds, _blue in outcome.tickets)
        )
        assert_valid_tickets(self, outcome.tickets)

    def test_full_capacity_with_five_fixed_reds_is_unique(self):
        # 指定 5 个红球：红球组合数 C(28, 1)=28；蓝球不指定按 16 个计，共 448 注。
        outcome = generate_random([1, 2, 3, 4, 5], [], 448, rng=random.Random(6))
        self.assertEqual(outcome.count, 448)
        assert_valid_tickets(self, outcome.tickets)
        self.assertEqual(
            len({(reds, blue) for reds, blue in outcome.tickets}), 448
        )

    def test_insufficient_full_tickets_reports_maximum_without_partial_result(self):
        with self.assertRaisesMessage(PickError, "最多可生成 16 注"):
            generate_random([1, 2, 3, 4, 5, 6], [], 17)
        with self.assertRaisesMessage(PickError, "最多可生成 28 注"):
            generate_random([1, 2, 3, 4, 5], [1], 29)
        with self.assertRaisesMessage(PickError, "最多可生成 448 注"):
            generate_random([1, 2, 3, 4, 5], [], 500)

    def test_invalid_count_and_too_many_reds_are_rejected(self):
        for count in (0, 501, -1):
            with self.subTest(count=count):
                with self.assertRaises(PickError):
                    generate_random([], [], count)
        with self.assertRaisesMessage(PickError, "最多指定 6 个"):
            generate_random([1, 2, 3, 4, 5, 6, 7], [], 1)


class PickerDantuoTests(SimpleTestCase):
    def test_all_red_combinations_without_blue_use_one_random_blue_each(self):
        # 红胆 2 个 + 红拖 5 个，需补 4 个：C(5, 4)=5 注。
        outcome = generate_dantuo([1, 2], [3, 4, 5, 6, 7], [], rng=random.Random(7))
        self.assertEqual(outcome.method, METHOD_DANTUO)
        self.assertEqual(outcome.count, 5)
        self.assertEqual(outcome.amount, 10)
        assert_valid_tickets(self, outcome.tickets)
        for reds, _blue in outcome.tickets:
            self.assertTrue({1, 2}.issubset(reds))

    def test_blue_full_expansion_multiplies_count(self):
        # 红胆 1 个 + 红拖 6 个，需补 5 个：C(6, 5)=6 个红球组合；2 个蓝球 → 12 注。
        outcome = generate_dantuo(
            [1], [2, 3, 4, 5, 6, 7], [3, 9], rng=random.Random(8)
        )
        self.assertEqual(outcome.count, 12)
        self.assertEqual(outcome.amount, 24)
        assert_valid_tickets(self, outcome.tickets)
        self.assertEqual(
            len({reds for reds, _blue in outcome.tickets}), 6
        )
        self.assertEqual(len({blue for _reds, blue in outcome.tickets}), 2)

    def test_overlap_between_dan_and_tuo_is_rejected(self):
        with self.assertRaisesMessage(PickError, "红胆与红拖不能重复"):
            generate_dantuo([1, 2], [2, 3, 4, 5, 6], [])

    def test_dan_count_limits_and_insufficient_tuo_are_rejected(self):
        with self.assertRaises(PickError):
            generate_dantuo([], [1, 2, 3, 4, 5, 6], [])
        with self.assertRaisesMessage(PickError, "红胆必须选择 1–5 个"):
            generate_dantuo([1, 2, 3, 4, 5, 6], [7, 8, 9], [])
        with self.assertRaisesMessage(PickError, "红拖数量不足"):
            generate_dantuo([1, 2], [3, 4], [])

    def test_more_than_500_tickets_stops_without_generating(self):
        with self.assertRaisesMessage(PickError, "超过单次上限 500 注"):
            generate_dantuo([1], list(range(2, 34)), [])
        # 红球 220 注 × 3 个蓝球 = 660 注。
        with self.assertRaisesMessage(PickError, "超过单次上限 500 注"):
            generate_dantuo([1, 2, 3], list(range(4, 16)), [1, 2, 3])


class PickerDuplexTests(SimpleTestCase):
    def test_seven_reds_generate_all_combinations_with_random_blue_per_combo(self):
        outcome = generate_duplex(list(range(1, 8)), [], rng=random.Random(9))
        self.assertEqual(outcome.method, METHOD_DUPLEX)
        self.assertEqual(outcome.count, 7)
        self.assertEqual(outcome.amount, 14)
        assert_valid_tickets(self, outcome.tickets)
        self.assertEqual({reds for reds, _blue in outcome.tickets},
                         set(combinations(range(1, 8), 6)))

    def test_blue_expansion(self):
        outcome = generate_duplex(list(range(1, 8)), [1, 2], rng=random.Random(10))
        self.assertEqual(outcome.count, 14)
        self.assertEqual(outcome.amount, 28)
        assert_valid_tickets(self, outcome.tickets)

    def test_six_reds_require_at_least_two_blues(self):
        outcome = generate_duplex([1, 2, 3, 4, 5, 6], [1, 2], rng=random.Random(11))
        self.assertEqual(outcome.count, 2)
        for blues in ([], [1]):
            with self.subTest(blues=blues):
                with self.assertRaisesMessage(PickError, "至少需要有一个维度超过单式"):
                    generate_duplex([1, 2, 3, 4, 5, 6], blues)

    def test_red_count_bounds(self):
        with self.assertRaisesMessage(PickError, "至少需要选择 6 个"):
            generate_duplex([1, 2, 3, 4, 5], [1, 2])
        with self.assertRaisesMessage(PickError, "最多选择 20 个"):
            generate_duplex(list(range(1, 22)), [])

    def test_more_than_500_tickets_stops(self):
        # C(11, 6)=462；×2 个蓝球 = 924 注。
        with self.assertRaisesMessage(PickError, "超过单次上限 500 注"):
            generate_duplex(list(range(1, 12)), [1, 2])
        with self.assertRaisesMessage(PickError, "超过单次上限 500 注"):
            generate_duplex(list(range(1, 16)), [])


class PickerCoverTests(SimpleTestCase):
    def test_cover4_and_cover5_guarantee_by_bruteforce_for_all_pool_sizes(self):
        for level, method in ((4, METHOD_COVER4), (5, METHOD_COVER5)):
            for size in range(7, 16):
                with self.subTest(level=level, pool_size=size):
                    pool = list(range(1, size + 1))
                    outcome = generate_cover(
                        pool, level, [], rng=random.Random(size)
                    )
                    self.assertEqual(outcome.method, method)
                    self.assertEqual(outcome.amount, outcome.count * 2)
                    assert_valid_tickets(self, outcome.tickets)
                    assert_cover_guarantee(self, pool, outcome.tickets, level)

    def test_cover_red_part_is_deterministic_for_same_pool_and_level(self):
        pool = [2, 4, 6, 8, 10, 12, 14, 16, 18]
        first = generate_cover(pool, 4, [1], rng=random.Random(1))
        second = generate_cover(pool, 4, [1], rng=random.Random(1))
        third = generate_cover(pool, 4, [1], rng=random.Random(99))
        self.assertEqual(first.tickets, second.tickets)
        self.assertEqual(first.tickets, third.tickets)

    def test_blue_expansion_and_limit(self):
        pool = list(range(1, 16))
        one_blue = generate_cover(pool, 5, [1], rng=random.Random(1))
        two_blues = generate_cover(pool, 5, [1, 2], rng=random.Random(1))
        self.assertEqual(two_blues.count, one_blue.count * 2)
        self.assertLessEqual(two_blues.count, MAX_TICKETS)
        assert_valid_tickets(self, two_blues.tickets)
        assert_cover_guarantee(
            self, pool, two_blues.tickets, 5
        )
        # 190 注红球 × 3 个蓝球 = 570 注，超限。
        with self.assertRaisesMessage(PickError, "超过单次上限 500 注"):
            generate_cover(pool, 5, [1, 2, 3])

    def test_blue_does_not_affect_guarantee(self):
        pool = [3, 5, 7, 9, 11, 13, 15, 17, 19, 21]
        outcome = generate_cover(pool, 4, [1, 16], rng=random.Random(2))
        self.assertEqual(len({blue for _reds, blue in outcome.tickets}), 2)
        assert_cover_guarantee(self, pool, outcome.tickets, 4)

    def test_pool_size_and_level_bounds(self):
        for pool in (list(range(1, 7)), list(range(1, 17))):
            with self.subTest(pool_size=len(pool)):
                with self.assertRaisesMessage(PickError, "红球池需要选择 7–15 个"):
                    generate_cover(pool, 4, [])
        with self.assertRaises(PickError):
            generate_cover(list(range(1, 8)), 6, [])


class AutoPickViewTests(TestCase):
    def setUp(self):
        self.sync_mock = Mock(return_value=None)
        self.sync_patcher = patch("lottery.views.sync_draws", self.sync_mock)
        self.sync_patcher.start()
        self.addCleanup(self.sync_patcher.stop)
        # g-006：受保护页面改用已登录 client 访问；原有断言保持不变。
        login_test_client(self.client)

    def post_auto(self, data):
        return self.client.post("/auto/", data)

    def assert_no_partial_result(self, response):
        self.assertIsNone(response.context["result"])
        self.assertNotContains(response, "选号结果")

    # ---------- 页签、独立性与回归 ----------

    def test_auto_page_is_accessible_without_data_and_never_triggers_sync(self):
        from lottery.models import Draw

        Draw.objects.all().delete()
        response = self.client.get("/auto/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lottery/auto_pick.html")
        self.sync_mock.assert_not_called()
        self.assertContains(response, "自动选号")
        self.assertContains(response, "统计")
        self.assertContains(response, 'href="/"')
        self.assertContains(response, 'href="/auto/"')
        for method in METHOD_ORDER:
            self.assertContains(response, f'value="{method}"')
        for label in METHOD_LABELS.values():
            self.assertContains(response, label)

    def test_auto_post_never_triggers_sync(self):
        response = self.post_auto(
            {"method": "random", "random_red": ["10", "13", "25"], "random_count": "50"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["result"])
        self.sync_mock.assert_not_called()

    def test_stats_page_keeps_old_modes_and_gains_auto_tab(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.sync_mock.assert_called_once_with()
        self.assertContains(response, 'name="mode" value="adjacent" checked')
        self.assertContains(response, 'name="mode" value="all"')
        self.assertContains(response, 'href="/auto/"')
        self.assertContains(response, 'href="/"')
        self.assertContains(response, "自动选号")

    def test_manual_refresh_still_works(self):
        self.sync_mock.return_value = Mock(
            mode_label="增量",
            created=0,
            updated=0,
            stored=0,
            latest_issue="—",
        )
        response = self.client.post("/refresh/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "手动更新成功")

    # ---------- 指定号码随机 ----------

    def test_random_method_spec_example_through_view(self):
        response = self.post_auto(
            {
                "method": "random",
                "random_red": ["10", "13", "25"],
                "random_count": "50",
            }
        )
        self.assertEqual(response.status_code, 200)
        result = response.context["result"]
        self.assertEqual(result.count, 50)
        self.assertEqual(result.amount, 100)
        self.assertTrue(
            all({10, 13, 25}.issubset(reds) for reds, _blue in result.tickets)
        )
        self.assertContains(response, "选号方法：")
        self.assertContains(response, "指定号码随机出号")
        self.assertContains(response, "50 注")
        self.assertContains(response, "100 元")
        self.assertContains(response, "2 元")

    def test_random_method_insufficient_combinations_shows_max_and_no_result(self):
        response = self.post_auto(
            {
                "method": "random",
                "random_red": ["01", "02", "03", "04", "05", "06"],
                "random_count": "17",
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            any("最多可生成 16 注" in error for error in response.context["errors"])
        )
        self.assertContains(response, "最多可生成 16 注")
        self.assert_no_partial_result(response)

    def test_random_invalid_inputs_are_clear_errors(self):
        cases = [
            ({"random_count": "0"}, "注数必须在 1–500 之间"),
            ({"random_count": "501"}, "注数必须在 1–500 之间"),
            ({"random_count": "abc"}, "注数格式错误"),
            ({"random_count": ""}, "请输入注数"),
            ({"random_count": "5", "random_red": ["34"]}, "超出范围"),
            ({"random_count": "5", "random_red": ["01", "01"]}, "红球号码重复"),
            (
                {"random_count": "5", "random_red": [f"{n:02d}" for n in range(1, 8)]},
                "红球最多选择 6 个",
            ),
            ({"random_count": "5", "random_blue": ["17"]}, "超出范围"),
            ({"random_count": "5", "random_blue": ["02", "02"]}, "蓝球号码重复"),
        ]
        for extra, expected in cases:
            data = {"method": "random"}
            data.update(extra)
            with self.subTest(extra=extra):
                response = self.post_auto(data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    any(expected in error for error in response.context["errors"]),
                    response.context["errors"],
                )
                self.assertContains(response, expected)
                self.assert_no_partial_result(response)

    # ---------- 胆拖 ----------

    def test_dantuo_method_through_view(self):
        response = self.post_auto(
            {
                "method": "dantuo",
                "dan": ["01"],
                "tuo": ["02", "03", "04", "05", "06", "07"],
                "dantuo_blue": ["03", "09"],
            }
        )
        self.assertEqual(response.status_code, 200)
        result = response.context["result"]
        self.assertEqual(result.count, 12)
        self.assertEqual(result.amount, 24)
        self.assertContains(response, "胆拖")
        self.assertContains(response, "12 注")
        self.assertContains(response, "24 元")

    def test_dantuo_invalid_inputs(self):
        cases = [
            ({"dan": [], "tuo": ["02", "03", "04", "05", "06"]}, "红胆必须选择 1–5 个"),
            (
                {
                    "dan": ["01", "02", "03", "04", "05", "06"],
                    "tuo": ["07", "08", "09"],
                },
                "红胆最多选择 5 个",
            ),
            ({"dan": ["02"], "tuo": ["02", "03", "04", "05", "06"]}, "红胆与红拖不能重复"),
            ({"dan": ["01", "02"], "tuo": ["03", "04"]}, "红拖数量不足"),
            (
                {"dan": ["01"], "tuo": [f"{n:02d}" for n in range(2, 34)]},
                "超过单次上限 500 注",
            ),
        ]
        for extra, expected in cases:
            data = {"method": "dantuo"}
            data.update(extra)
            with self.subTest(extra=extra):
                response = self.post_auto(data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    any(expected in error for error in response.context["errors"]),
                    response.context["errors"],
                )
                self.assertContains(response, expected)
                self.assert_no_partial_result(response)

    # ---------- 复式 ----------

    def test_duplex_method_through_view(self):
        response = self.post_auto(
            {
                "method": "duplex",
                "duplex_red": [f"{n:02d}" for n in range(1, 8)],
                "duplex_blue": ["01", "02"],
            }
        )
        self.assertEqual(response.status_code, 200)
        result = response.context["result"]
        self.assertEqual(result.count, 14)
        self.assertEqual(result.amount, 28)
        self.assertContains(response, "复式")
        self.assertContains(response, "14 注")
        self.assertContains(response, "28 元")

    def test_duplex_invalid_inputs(self):
        cases = [
            (
                {"duplex_red": ["01", "02", "03", "04", "05"], "duplex_blue": ["01", "02"]},
                "至少需要选择 6 个",
            ),
            (
                {
                    "duplex_red": [f"{n:02d}" for n in range(1, 22)],
                    "duplex_blue": ["01"],
                },
                "最多选择 20 个",
            ),
            (
                {
                    "duplex_red": ["01", "02", "03", "04", "05", "06"],
                    "duplex_blue": ["01"],
                },
                "至少需要有一个维度超过单式",
            ),
            (
                {
                    "duplex_red": [f"{n:02d}" for n in range(1, 12)],
                    "duplex_blue": ["01", "02"],
                },
                "超过单次上限 500 注",
            ),
        ]
        for extra, expected in cases:
            data = {"method": "duplex"}
            data.update(extra)
            with self.subTest(extra=extra):
                response = self.post_auto(data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    any(expected in error for error in response.context["errors"]),
                    response.context["errors"],
                )
                self.assertContains(response, expected)
                self.assert_no_partial_result(response)

    # ---------- 中六保四 / 中六保五 ----------

    def test_cover_methods_through_view_show_guarantee_and_notes(self):
        for method, level in ((METHOD_COVER4, 4), (METHOD_COVER5, 5)):
            with self.subTest(method=method):
                response = self.post_auto(
                    {
                        "method": method,
                        "pool_red": ["01", "02", "04", "07", "09", "12", "15"],
                        "cover_blue": ["03", "08"],
                    }
                )
                self.assertEqual(response.status_code, 200)
                result = response.context["result"]
                self.assertEqual(result.method, method)
                assert_valid_tickets(self, result.tickets)
                self.assertEqual(len({blue for _reds, blue in result.tickets}), 2)
                assert_cover_guarantee(
                    self, [1, 2, 4, 7, 9, 12, 15], result.tickets, level
                )
                self.assertContains(response, "非数学最少")
                self.assertContains(response, "蓝球不影响保底")
                self.assertContains(response, METHOD_LABELS[method])

    def test_cover5_pool15_returns_well_under_limit(self):
        response = self.post_auto(
            {
                "method": "cover5",
                "pool_red": [f"{n:02d}" for n in range(1, 16)],
            }
        )
        self.assertEqual(response.status_code, 200)
        result = response.context["result"]
        self.assertLess(result.count, 500)
        self.assertEqual(result.amount, result.count * 2)
        assert_valid_tickets(self, result.tickets)

    def test_cover_blue_expansion_over_limit_errors_without_partial_result(self):
        response = self.post_auto(
            {
                "method": "cover5",
                "pool_red": [f"{n:02d}" for n in range(1, 16)],
                "cover_blue": ["01", "02", "03"],
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            any(
                "超过单次上限 500 注" in error
                for error in response.context["errors"]
            )
        )
        self.assertContains(response, "超过单次上限 500 注")
        self.assert_no_partial_result(response)

    def test_cover_invalid_pool_sizes(self):
        for pool in (
            [f"{n:02d}" for n in range(1, 7)],
            [f"{n:02d}" for n in range(1, 17)],
        ):
            with self.subTest(pool_size=len(pool)):
                response = self.post_auto(
                    {"method": "cover4", "pool_red": pool}
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["errors"])
                self.assert_no_partial_result(response)

    # ---------- 空提交 / 非法方法 / 方法切换 ----------

    def test_empty_or_invalid_method_submission_returns_error_without_500(self):
        for data in ({}, {"method": "unknown"}):
            with self.subTest(data=data):
                response = self.post_auto(data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    any(
                        "请选择有效的选号方法" in error
                        for error in response.context["errors"]
                    )
                )
                self.assertContains(response, "请选择有效的选号方法")
                self.assert_no_partial_result(response)

    def test_get_page_has_no_result_section(self):
        response = self.client.get("/auto/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "选号结果")
        self.assertContains(response, "开始选号")

    # ---------- 复制号码 ----------

    def test_copy_button_and_payload_only_appear_when_result_exists(self):
        response = self.client.get("/auto/")
        self.assertNotContains(response, "复制号码")
        self.assertNotContains(response, 'id="copy-results"')
        self.assertNotContains(response, 'id="copy-payload"')

        error_response = self.post_auto({"method": "random", "random_count": "0"})
        self.assertTrue(error_response.context["errors"])
        self.assertNotContains(error_response, "复制号码")
        self.assertNotContains(error_response, 'id="copy-results"')
        self.assertNotContains(error_response, 'id="copy-payload"')

        ok_response = self.post_auto({"method": "random", "random_count": "3"})
        self.assertIsNotNone(ok_response.context["result"])
        self.assertContains(ok_response, "复制号码")
        self.assertContains(ok_response, 'id="copy-results"')
        self.assertContains(ok_response, 'id="copy-payload"')
        self.assertContains(ok_response, '<button type="button"')
        self.assertContains(
            ok_response, 'readonly hidden aria-hidden="true"'
        )
        body = ok_response.content.decode()
        self.assertEqual(body.count('id="copy-results"'), 1)
        self.assertEqual(body.count('id="copy-payload"'), 1)
        # 按钮位于结果区内、表单之外，点击不会触发表单提交或跳转。
        self.assertLess(body.index("</form>"), body.index('id="copy-results"'))

    def test_copy_payload_matches_current_result_for_all_five_methods(self):
        cases = [
            {
                "method": "random",
                "random_red": ["10", "13", "25"],
                "random_count": "12",
            },
            {
                "method": "dantuo",
                "dan": ["01"],
                "tuo": ["02", "03", "04", "05", "06", "07"],
            },
            {
                "method": "duplex",
                "duplex_red": [f"{n:02d}" for n in range(1, 8)],
            },
            {
                "method": "cover4",
                "pool_red": [f"{n:02d}" for n in range(1, 8)],
            },
            {
                "method": "cover5",
                "pool_red": [f"{n:02d}" for n in range(1, 8)],
            },
        ]
        for data in cases:
            with self.subTest(method=data["method"]):
                response = self.post_auto(data)
                self.assertEqual(response.status_code, 200)
                result = response.context["result"]
                self.assertIsNotNone(result)
                payload = copy_payload(response)
                lines = payload.split("\n")
                self.assertEqual(len(lines), result.count)
                for line in lines:
                    self.assertRegex(line, COPY_LINE_RE)
                    red_text, blue_text = line.split(" + ")
                    reds = [int(number) for number in red_text.split(" ")]
                    self.assertEqual(reds, sorted(reds))
                    self.assertEqual(len(set(reds)), 6)
                    self.assertTrue(all(1 <= number <= 33 for number in reds))
                    self.assertTrue(1 <= int(blue_text) <= 16)
                self.assertEqual(payload, expected_copy_text(result.tickets))
                # 页面表格行顺序与结果数据、复制文本三者完全一致。
                self.assertEqual(
                    tuple(displayed_tickets(response)), tuple(result.tickets)
                )

    def test_copy_payload_keeps_random_blues_and_last_ticket(self):
        response = self.post_auto(
            {"method": "random", "random_count": "50"}
        )
        result = response.context["result"]
        payload = copy_payload(response)
        expected = expected_copy_text(result.tickets)
        lines = payload.split("\n")
        self.assertEqual(payload, expected)
        self.assertEqual(len(lines), 50)
        self.assertEqual(lines[-1], expected.split("\n")[-1])
        # 未指定蓝球时每注随机蓝球应体现在复制文本中。
        copied_blues = [line.rsplit(" ", 1)[1] for line in lines]
        self.assertEqual(
            copied_blues, [f"{blue:02d}" for _reds, blue in result.tickets]
        )

    def test_copy_script_uses_clipboard_api_with_legacy_fallback_and_feedback(self):
        response = self.post_auto({"method": "random", "random_count": "2"})
        body = response.content.decode()
        self.assertIn("navigator.clipboard", body)
        self.assertIn("writeText", body)
        self.assertIn("document.execCommand('copy')", body)
        self.assertIn("已复制 ", body)
        self.assertIn("复制失败", body)
        self.assertIn("copy-feedback", body)
        self.assertIn('aria-live="polite"', body)
