from datetime import date
from unittest.mock import Mock, patch

from django.test import TestCase

from lottery.models import Draw
from lottery.services import SyncError, SyncReport
from lottery.services import sync_draws as real_sync_draws
from lottery.tests.helpers import login_test_client


def make_draw(issue, day, reds, blue):
    reds = sorted(reds)
    return Draw.objects.create(
        issue=issue,
        draw_date=date.fromisoformat(day),
        red1=reds[0],
        red2=reds[1],
        red3=reds[2],
        red4=reds[3],
        red5=reds[4],
        red6=reds[5],
        blue=blue,
    )


class ViewTests(TestCase):
    def setUp(self):
        make_draw("2013001", "2013-01-01", [8, 9, 10, 11, 12, 13], 3)
        make_draw("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 1)
        make_draw("2024002", "2024-01-04", [1, 2, 3, 4, 5, 7], 2)
        make_draw("2024003", "2024-01-07", [2, 3, 4, 5, 6, 7], 16)
        make_draw("2024004", "2024-01-09", [8, 9, 10, 11, 12, 13], 1)
        make_draw("2025001", "2025-01-02", [8, 9, 10, 11, 12, 13], 2)

        self.report = SyncReport(
            mode="incremental",
            start_issue="2025001",
            fetched=0,
            created=0,
            updated=0,
            unchanged=0,
            stored=5,
            latest_issue="2025001",
        )
        self.sync_mock = Mock(return_value=self.report)
        self.sync_patcher = patch("lottery.views.sync_draws", self.sync_mock)
        self.sync_patcher.start()
        self.addCleanup(self.sync_patcher.stop)
        # g-006：受保护页面改用已登录 client 访问；断言本身保持不变。
        login_test_client(self.client)

    def get_page(self, params=None, **kwargs):
        return self.client.get("/", params or {}, **kwargs)

    # ---------- 首页与自动更新 ----------

    def test_homepage_is_accessible_with_login_and_triggers_sync(self):
        response = self.get_page()
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "lottery/index.html")
        self.assertContains(response, "开奖数据与选号命中统计")
        self.assertContains(response, "立即更新")
        self.assertContains(response, 'action="/refresh/"')
        self.sync_mock.assert_called_once_with()
        self.assertContains(response, "请在下方选择红球")

    def test_initial_selection_is_hint_not_error_and_defaults_to_2013001(self):
        response = self.get_page()
        self.assertEqual(response.context["errors"], [])
        self.assertTrue(response.context["hint"])
        self.assertEqual(response.context["selected_start"], "2013001")
        self.assertFalse(response.context["query_ran"])
        self.assertIsNone(response.context["red_result"])
        self.assertIsNone(response.context["blue_result"])
        self.assertEqual(response.context["red_mode"], "adjacent")
        self.assertContains(response, 'name="mode" value="adjacent" checked')
        self.assertNotContains(response, 'name="mode" value="all" checked')
        self.assertContains(response, 'value="2013001" selected')
        self.assertEqual(
            [draw.issue for draw in response.context["start_options"]],
            ["2013001", "2024001", "2024002", "2024003", "2024004", "2025001"],
        )
        for issue in ("2013001", "2024001", "2024004", "2025001"):
            self.assertContains(response, f'value="{issue}"')

    def test_auto_sync_success_with_new_records_is_reported(self):
        self.sync_mock.return_value = SyncReport(
            mode="incremental",
            start_issue="2025001",
            fetched=2,
            created=2,
            updated=0,
            unchanged=0,
            stored=7,
            latest_issue="2025002",
        )
        response = self.get_page()
        self.assertContains(response, "自动检查完成（增量）")
        self.assertContains(response, "新增 2 期")
        self.assertContains(response, "本地最新 2025002")
        self.assertContains(response, "本地记录")
        self.assertContains(response, "7")

    def test_auto_sync_failure_keeps_data_and_shows_message(self):
        self.sync_mock.side_effect = SyncError("连接官方接口失败：offline")
        response = self.get_page({"blue": ["01"]})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "自动更新失败，已保留本地数据")
        self.assertContains(response, "连接官方接口失败：offline")
        self.assertContains(response, "2025001")
        self.assertEqual(Draw.objects.count(), 6)
        # 失败后仍可继续统计已有数据
        self.assertEqual(response.context["blue_result"]["count"], 2)
        self.assertContains(response, "2024001")

    def test_auto_sync_failure_with_empty_database_does_not_crash(self):
        Draw.objects.all().delete()
        self.sync_mock.side_effect = SyncError("连接官方接口失败：offline")
        response = self.get_page()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "自动更新失败，已保留本地数据")
        self.assertContains(response, "暂无数据")
        self.assertContains(response, "本地暂无开奖数据")
        self.assertIsNone(response.context["latest_issue"])
        self.assertEqual(response.context["total_draws"], 0)

    def test_manual_refresh_success_redirects_and_reports(self):
        self.sync_mock.return_value = SyncReport(
            mode="incremental",
            start_issue="2025001",
            fetched=3,
            created=2,
            updated=1,
            unchanged=0,
            stored=7,
            latest_issue="2025002",
        )
        response = self.client.post("/refresh/", follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain, [("/", 302)])
        self.assertContains(response, "手动更新成功（增量）")
        self.assertContains(response, "新增 2 期")
        self.assertContains(response, "更新 1 期")
        self.assertEqual(self.sync_mock.call_count, 2)

    def test_manual_refresh_failure_keeps_data_and_reports(self):
        self.sync_mock.side_effect = SyncError("连接官方接口失败：offline")
        response = self.client.post("/refresh/", follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "手动更新失败，已保留本地数据")
        self.assertContains(response, "自动更新失败，已保留本地数据")
        self.assertEqual(Draw.objects.count(), 6)

    def test_manual_refresh_rejects_non_post(self):
        response = self.client.get("/refresh/")
        self.assertEqual(response.status_code, 405)

    def test_real_sync_through_view_adds_new_issue(self):
        self.sync_mock.side_effect = real_sync_draws
        new_record = {
            "issue": "2025002",
            "draw_date": date(2025, 1, 4),
            "reds": (1, 2, 3, 4, 5, 6),
            "blue": 9,
        }
        with patch(
            "lottery.services.fetch_draw_records", return_value=[new_record]
        ) as fetch:
            response = self.get_page()

        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["issue_start"], "2025001")
        self.assertEqual(Draw.objects.count(), 7)
        self.assertEqual(Draw.objects.order_by("-issue").first().issue, "2025002")
        self.assertContains(response, "自动检查完成（增量）")
        self.assertContains(response, "新增 1 期")
        self.assertEqual(response.context["latest_issue"], "2025002")

    def test_real_sync_through_view_backfills_old_database(self):
        Draw.objects.filter(issue="2013001").delete()
        self.sync_mock.side_effect = real_sync_draws
        history = {
            "issue": "2013001",
            "draw_date": date(2013, 1, 1),
            "reds": (8, 9, 10, 11, 12, 13),
            "blue": 3,
        }
        with patch(
            "lottery.services.fetch_draw_records", return_value=[history]
        ) as fetch:
            response = self.get_page()

        self.assertEqual(fetch.call_args.kwargs["issue_start"], "2013001")
        self.assertEqual(Draw.objects.count(), 6)
        self.assertTrue(Draw.objects.filter(issue="2013001").exists())
        self.assertContains(response, "自动检查完成（历史回填）")
        self.assertContains(response, "新增 1 期")
        self.assertEqual(response.context["selected_start"], "2013001")
        self.assertEqual(response.context["errors"], [])

    def test_failed_backfill_keeps_old_database_usable(self):
        Draw.objects.filter(issue="2013001").delete()
        self.sync_mock.side_effect = real_sync_draws
        with patch(
            "lottery.services.fetch_draw_records",
            side_effect=SyncError("连接官方接口失败：offline"),
        ) as fetch:
            response = self.get_page(
                {"red": ["01"], "start_issue": "2024001"}
            )

        self.assertEqual(fetch.call_args.kwargs["issue_start"], "2013001")
        self.assertContains(response, "自动更新失败，已保留本地数据")
        self.assertContains(response, "连接官方接口失败：offline")
        self.assertEqual(Draw.objects.count(), 5)
        self.assertFalse(Draw.objects.filter(issue="2013001").exists())
        self.assertEqual(response.context["errors"], [])
        red = response.context["red_result"]
        self.assertEqual(red["count"], 2)
        self.assertEqual(
            [draw.issue for draw in red["hits"]], ["2024002", "2024001"]
        )

    # ---------- 起始期号 ----------

    def test_start_issue_filters_red_results(self):
        response = self.get_page(
            {"red": ["01", "02", "03"], "start_issue": "2024002", "mode": "all"}
        )
        red = response.context["red_result"]
        self.assertEqual([draw.issue for draw in red["hits"]], ["2024002"])
        self.assertEqual(red["count"], 1)
        self.assertEqual(response.context["scope"], "2024002 — 2025001")
        self.assertContains(response, "2024002 — 2025001")

    def test_start_issue_filters_blue_results(self):
        response = self.get_page({"blue": ["02"], "start_issue": "2025001"})
        blue = response.context["blue_result"]
        self.assertEqual([draw.issue for draw in blue["hits"]], ["2025001"])
        self.assertEqual(blue["count"], 1)

    def test_start_at_latest_with_no_hits(self):
        response = self.get_page({"red": ["01", "02", "03"], "start_issue": "2025001"})
        red = response.context["red_result"]
        self.assertEqual(red["count"], 0)
        self.assertEqual(red["hits"], [])
        self.assertContains(response, "所选红球在统计范围内没有命中")

    def test_blank_start_issue_falls_back_to_default(self):
        response = self.get_page({"red": ["01"], "start_issue": ""})
        self.assertEqual(response.context["errors"], [])
        self.assertEqual(response.context["selected_start"], "2013001")
        self.assertEqual(response.context["red_result"]["count"], 2)

    def test_start_issue_2013001_is_accepted(self):
        response = self.get_page({"red": ["08"], "start_issue": "2013001"})
        self.assertEqual(response.context["errors"], [])
        self.assertEqual(response.context["scope"], "2013001 — 2025001")
        self.assertEqual(
            [draw.issue for draw in response.context["red_result"]["hits"]],
            ["2025001", "2024004", "2013001"],
        )

    def test_invalid_start_issue_values_produce_clear_errors(self):
        cases = [
            ("abc", "格式错误"),
            ("2013", "格式错误"),
            ("20130011", "格式错误"),
            ("2012001", "不能早于 2013001"),
            ("1999001", "不能早于 2013001"),
            ("2024999", "不存在"),
            ("2026001", "不能晚于最新期号 2025001"),
        ]
        for value, expected in cases:
            with self.subTest(start_issue=value):
                response = self.get_page({"red": ["01"], "start_issue": value})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["query_ran"])
                self.assertIsNone(response.context["red_result"])
                self.assertTrue(any(expected in error for error in response.context["errors"]))
                self.assertContains(response, expected)

    # ---------- 红区统计 ----------

    def test_red_all_hit_lists_count_and_details(self):
        response = self.get_page({"red": ["01", "02", "03"], "mode": "all"})
        red = response.context["red_result"]
        self.assertEqual(red["selected"], [1, 2, 3])
        self.assertEqual(red["count"], 2)
        self.assertEqual([draw.issue for draw in red["hits"]], ["2024002", "2024001"])
        self.assertIsNone(response.context["blue_result"])
        self.assertContains(response, "红区统计")
        self.assertContains(response, "完整开奖号码")
        self.assertContains(response, "2024-01-04")
        self.assertContains(response, "2024-01-02")
        self.assertContains(response, 'mini-ball--red">01<')
        self.assertContains(response, 'mini-ball--blue">02<')
        self.assertContains(response, "未选择蓝球，本区不统计")

    def test_red_requires_all_selected_balls_in_same_draw(self):
        response = self.get_page(
            {"red": ["01", "02", "03", "04", "05", "07"], "mode": "all"}
        )
        red = response.context["red_result"]
        self.assertEqual([draw.issue for draw in red["hits"]], ["2024002"])
        self.assertEqual(red["count"], 1)

    def test_red_with_no_hits_shows_empty_state(self):
        response = self.get_page({"red": ["33"]})
        red = response.context["red_result"]
        self.assertEqual(red["count"], 0)
        self.assertEqual(red["hits"], [])
        self.assertContains(response, "所选红球在统计范围内没有命中")
        self.assertEqual(response.context["errors"], [])

    # ---------- 红区相邻模式 ----------

    def _add_adjacent_example_draws(self):
        make_draw("2025002", "2025-01-05", [2, 5, 8, 10, 22, 33], 1)
        make_draw("2025003", "2025-01-07", [2, 10, 22, 30, 32, 33], 1)
        make_draw("2025004", "2025-01-09", [1, 10, 15, 22, 30, 33], 1)

    def test_adjacent_mode_matches_spec_examples_for_three_picks(self):
        self._add_adjacent_example_draws()
        # 选 10、22、33：只有 02 05 08 10 22 33 构成连续块。
        response = self.get_page({"red": ["10", "22", "33"]})
        red = response.context["red_result"]
        self.assertEqual(red["mode"], "adjacent")
        self.assertEqual(red["count"], 1)
        self.assertEqual([draw.issue for draw in red["hits"]], ["2025002"])
        self.assertNotIn("2025003", [draw.issue for draw in red["hits"]])
        self.assertNotIn("2025004", [draw.issue for draw in red["hits"]])

    def test_adjacent_mode_two_picks_ignore_numbers_outside_block(self):
        self._add_adjacent_example_draws()
        # 选 10、22：02 10 22 30 32 33 命中（其他号码都在块外）。
        response = self.get_page({"red": ["10", "22"]})
        red = response.context["red_result"]
        self.assertEqual(
            [draw.issue for draw in red["hits"]], ["2025003", "2025002"]
        )
        self.assertEqual(red["count"], 2)
        # 01 10 15 22 30 33 中 10、22 之间夹着 15，不命中。
        self.assertNotIn("2025004", [draw.issue for draw in red["hits"]])

    def test_adjacent_mode_single_pick_is_trivial_hit(self):
        self._add_adjacent_example_draws()
        response = self.get_page({"red": ["10"]})
        red = response.context["red_result"]
        self.assertEqual(red["count"], 6)
        self.assertEqual(
            [draw.issue for draw in red["hits"]],
            ["2025004", "2025003", "2025002", "2025001", "2024004", "2013001"],
        )

    def test_adjacent_mode_six_picks_require_exact_draw(self):
        self._add_adjacent_example_draws()
        response = self.get_page({"red": ["02", "05", "08", "10", "22", "33"]})
        red = response.context["red_result"]
        self.assertEqual(red["count"], 1)
        self.assertEqual([draw.issue for draw in red["hits"]], ["2025002"])

        response = self.get_page({"red": ["02", "10", "22", "30", "32", "33"]})
        red = response.context["red_result"]
        self.assertEqual(red["count"], 1)
        self.assertEqual([draw.issue for draw in red["hits"]], ["2025003"])

    def test_adjacent_mode_rejects_all_present_but_not_contiguous(self):
        # 2024001 开出 01 02 03 04 05 06：选 01、03 虽都出现，但中间夹着 02。
        response = self.get_page({"red": ["01", "03"]})
        red = response.context["red_result"]
        self.assertEqual(red["count"], 0)
        self.assertEqual(red["hits"], [])

    def test_red_mode_defaults_to_adjacent_and_can_switch_to_all(self):
        response = self.get_page({"red": ["01", "03"]})
        self.assertEqual(response.context["errors"], [])
        self.assertEqual(response.context["red_mode"], "adjacent")
        self.assertEqual(response.context["red_result"]["mode"], "adjacent")
        self.assertEqual(response.context["red_result"]["mode_label"], "相邻")
        self.assertEqual(response.context["red_result"]["count"], 0)
        self.assertContains(response, 'name="mode" value="adjacent" checked')
        self.assertContains(response, "当前模式：")
        self.assertContains(response, "相邻模式")

        response = self.get_page({"red": ["01", "03"], "mode": "all"})
        red = response.context["red_result"]
        self.assertEqual(red["mode"], "all")
        self.assertEqual(red["mode_label"], "全部出现")
        self.assertEqual(red["count"], 2)
        self.assertEqual([draw.issue for draw in red["hits"]], ["2024002", "2024001"])
        self.assertContains(response, 'name="mode" value="all" checked')
        self.assertContains(response, "当前模式：")
        self.assertContains(response, "全部出现模式")

    def test_blue_results_are_unaffected_by_red_mode(self):
        for mode in ("adjacent", "all"):
            with self.subTest(mode=mode):
                response = self.get_page(
                    {"red": ["01", "03"], "blue": ["02"], "mode": mode}
                )
                blue = response.context["blue_result"]
                self.assertEqual(blue["count"], 2)
                self.assertEqual(
                    [draw.issue for draw in blue["hits"]],
                    ["2025001", "2024002"],
                )
                self.assertEqual(response.context["red_result"]["mode"], mode)

    def test_unknown_mode_falls_back_to_adjacent_without_crashing(self):
        response = self.get_page({"red": ["01", "03"], "mode": "rainbow"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["errors"], [])
        self.assertEqual(response.context["red_mode"], "adjacent")
        self.assertEqual(response.context["red_result"]["mode"], "adjacent")

    # ---------- 蓝区统计 ----------

    def test_blue_any_hit_lists_count_and_details(self):
        response = self.get_page({"blue": ["02", "16"]})
        blue = response.context["blue_result"]
        self.assertEqual(blue["selected"], [2, 16])
        self.assertEqual(blue["count"], 3)
        self.assertEqual(
            [draw.issue for draw in blue["hits"]],
            ["2025001", "2024003", "2024002"],
        )
        self.assertIsNone(response.context["red_result"])
        self.assertContains(response, "蓝区统计")
        self.assertContains(response, "未选择红球，本区不统计")

    def test_blue_with_no_hits_shows_empty_state(self):
        response = self.get_page({"blue": ["15"]})
        blue = response.context["blue_result"]
        self.assertEqual(blue["count"], 0)
        self.assertEqual(blue["hits"], [])
        self.assertContains(response, "所选蓝球在统计范围内没有命中")

    # ---------- 红蓝独立 ----------

    def test_red_and_blue_results_are_independent_and_shown_together(self):
        response = self.get_page({"red": ["01"], "blue": ["16"]})
        red = response.context["red_result"]
        blue = response.context["blue_result"]

        self.assertEqual(red["count"], 2)
        self.assertEqual([draw.issue for draw in red["hits"]], ["2024002", "2024001"])
        self.assertEqual(blue["count"], 1)
        self.assertEqual([draw.issue for draw in blue["hits"]], ["2024003"])
        self.assertNotIn("2024003", [draw.issue for draw in red["hits"]])
        self.assertNotIn("2024001", [draw.issue for draw in blue["hits"]])
        self.assertContains(response, "红区统计")
        self.assertContains(response, "蓝区统计")
        self.assertContains(response, "次命中")

    # ---------- 输入校验 ----------

    def test_invalid_red_selections_are_reported(self):
        cases = [
            ("00", "超出范围"),
            ("34", "超出范围"),
            ("abc", "不是数字"),
        ]
        for value, expected in cases:
            with self.subTest(red=value):
                response = self.get_page({"red": [value], "blue": ["01"]})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["query_ran"])
                self.assertIsNone(response.context["red_result"])
                self.assertIsNone(response.context["blue_result"])
                self.assertTrue(any(expected in error for error in response.context["errors"]))
                self.assertContains(response, expected)

    def test_more_than_six_red_balls_are_rejected(self):
        response = self.get_page({"red": ["01", "02", "03", "04", "05", "06", "07"]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["query_ran"])
        self.assertTrue(any("最多选择 6 个" in error for error in response.context["errors"]))
        self.assertContains(response, "最多选择 6 个")

    def test_seven_reds_without_blue_does_not_show_results(self):
        response = self.get_page({"red": ["01", "02", "03", "04", "05", "06", "07"]})
        self.assertFalse(response.context["query_ran"])
        self.assertIsNone(response.context["red_result"])
        self.assertIsNone(response.context["blue_result"])

    def test_invalid_blue_selections_are_reported(self):
        cases = [
            ("00", "超出范围"),
            ("17", "超出范围"),
            ("abc", "不是数字"),
        ]
        for value, expected in cases:
            with self.subTest(blue=value):
                response = self.get_page({"blue": [value], "red": ["01"]})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["query_ran"])
                self.assertTrue(any(expected in error for error in response.context["errors"]))
                self.assertContains(response, expected)

    def test_both_invalid_red_and_blue_are_reported_together(self):
        response = self.get_page({"red": ["34"], "blue": ["17"]})
        errors = response.context["errors"]
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("红球号码超出范围" in error for error in errors))
        self.assertTrue(any("蓝球号码超出范围" in error for error in errors))

    def test_duplicate_selections_are_deduplicated(self):
        response = self.get_page(
            {"red": ["01", "1", "01", "02"], "blue": ["02", "2"]}
        )
        self.assertEqual(response.context["errors"], [])
        self.assertEqual(response.context["red_result"]["selected"], [1, 2])
        self.assertEqual(response.context["blue_result"]["selected"], [2])
        self.assertEqual(response.context["red_result"]["count"], 2)
        self.assertEqual(response.context["blue_result"]["count"], 2)

    def test_comma_separated_values_are_accepted(self):
        response = self.get_page({"red": ["01,02,03"], "blue": ["02，16"]})
        self.assertEqual(response.context["errors"], [])
        self.assertEqual(response.context["red_result"]["selected"], [1, 2, 3])
        self.assertEqual(response.context["blue_result"]["selected"], [2, 16])

    def test_valid_selections_are_preserved_when_another_field_is_invalid(self):
        response = self.get_page({"red": ["34"], "blue": ["16"], "start_issue": "2024003"})
        self.assertTrue(any("红球" in error for error in response.context["errors"]))
        # 仅红球非法时，蓝球与起始期号仍被保留用于回显
        self.assertEqual(response.context["selected_blues"], [16])
        self.assertEqual(response.context["selected_start"], "2024003")
        self.assertFalse(response.context["query_ran"])
        self.assertContains(response, 'value="16" checked')

    def test_unknown_selection_parameters_do_not_crash(self):
        response = self.get_page({"red": [], "blue": [], "foo": "bar"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["hint"])

    # ---------- 回归：非 ASCII 数字与超长输入（评审 rev-att-001-01） ----------

    def test_non_ascii_digit_inputs_are_rejected_without_crashing(self):
        cases = [
            ("red", "①"),
            ("red", "²"),
            ("blue", "①"),
            ("red", "９"),
            ("blue", "²"),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                response = self.get_page({field: [value]})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["query_ran"])
                self.assertTrue(response.context["errors"])
                self.assertContains(response, "格式错误")

    def test_overlong_numeric_pick_is_rejected_without_crashing(self):
        huge = "9" * 5000
        for field in ("red", "blue"):
            with self.subTest(field=field):
                response = self.get_page({field: [huge]})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["query_ran"])
                self.assertTrue(
                    any("格式错误" in error for error in response.context["errors"])
                )
                self.assertContains(response, "格式错误")

    def test_unicode_and_overlong_start_issue_are_format_errors(self):
        for value in ("①②③④⑤⑥⑦", "9" * 5000):
            with self.subTest(value=value[:10]):
                response = self.get_page({"start_issue": value, "red": ["01"]})
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["query_ran"])
                self.assertTrue(
                    any("起始期号格式错误" in error for error in response.context["errors"])
                )
                self.assertContains(response, "起始期号格式错误")
