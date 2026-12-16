import json
import urllib.error
from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from lottery.models import Draw
from lottery.services import (
    MIN_ISSUE,
    SyncError,
    fetch_draw_records,
    parse_draw_item,
    sync_draws,
)


def api_item(issue="2024001", day="2024-01-02", reds="01,05,12,20,28,33", blue="08"):
    return {
        "code": issue,
        "date": f"{day}(二)",
        "red": reds,
        "blue": blue,
    }


def api_payload(result, state=0, message="查询成功"):
    return {"state": state, "message": message, "Tflag": 1, "result": result}


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeOpener:
    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        payload = self.payloads.pop(0)
        if isinstance(payload, bytes):
            return FakeResponse(payload)
        return FakeResponse(json.dumps(payload).encode("utf-8"))


def stored_record(issue, day, reds, blue):
    return {
        "issue": issue,
        "draw_date": date.fromisoformat(day),
        "reds": tuple(sorted(reds)),
        "blue": blue,
    }


def persist(record):
    """把一条同步记录直接写入数据库，用于模拟升级前的旧库。"""
    reds = record["reds"]
    return Draw.objects.create(
        issue=record["issue"],
        draw_date=record["draw_date"],
        red1=reds[0],
        red2=reds[1],
        red3=reds[2],
        red4=reds[3],
        red5=reds[4],
        red6=reds[5],
        blue=record["blue"],
    )


class FetchTests(TestCase):
    def test_parse_draw_item_normalizes_fields(self):
        record = parse_draw_item(
            api_item(issue="2024001", day="2024-01-02", reds="33,01,14,05,08,02", blue="08")
        )
        self.assertEqual(record["issue"], "2024001")
        self.assertEqual(record["draw_date"], date(2024, 1, 2))
        self.assertEqual(record["reds"], (1, 2, 5, 8, 14, 33))
        self.assertEqual(record["blue"], 8)

    def test_parse_draw_item_rejects_invalid_records(self):
        cases = [
            ("bad issue", {"code": "2024", "date": "2024-01-02", "red": "01,02,03,04,05,06", "blue": "08"}),
            ("bad date", {"code": "2024001", "date": "2024-13-40", "red": "01,02,03,04,05,06", "blue": "08"}),
            ("short reds", {"code": "2024001", "date": "2024-01-02", "red": "01,02,03,04,05", "blue": "08"}),
            ("duplicate reds", {"code": "2024001", "date": "2024-01-02", "red": "01,01,03,04,05,06", "blue": "08"}),
            ("red out of range", {"code": "2024001", "date": "2024-01-02", "red": "01,02,03,04,05,34", "blue": "08"}),
            ("red not string", {"code": "2024001", "date": "2024-01-02", "red": [1, 2, 3, 4, 5, 6], "blue": "08"}),
            ("red not numbers", {"code": "2024001", "date": "2024-01-02", "red": "x,02,03,04,05,06", "blue": "08"}),
            ("blue out of range", {"code": "2024001", "date": "2024-01-02", "red": "01,02,03,04,05,06", "blue": "17"}),
            ("blue zero", {"code": "2024001", "date": "2024-01-02", "red": "01,02,03,04,05,06", "blue": "00"}),
            ("blue not a number", {"code": "2024001", "date": "2024-01-02", "red": "01,02,03,04,05,06", "blue": "x"}),
            ("missing blue", {"code": "2024001", "date": "2024-01-02", "red": "01,02,03,04,05,06"}),
        ]
        for label, item in cases:
            with self.subTest(label=label), self.assertRaises(SyncError):
                parse_draw_item(item)

    def test_parse_draw_item_rejects_non_object(self):
        with self.assertRaises(SyncError):
            parse_draw_item(["not", "an", "object"])

    def test_fetch_builds_request_and_returns_sorted_records(self):
        opener = FakeOpener(api_payload([api_item(issue="2024002"), api_item(issue="2024001")]))
        records = fetch_draw_records(issue_start=MIN_ISSUE, opener=opener)
        self.assertEqual([record["issue"] for record in records], ["2024001", "2024002"])
        request = opener.requests[0]
        self.assertIn("name=ssq", request.full_url)
        self.assertIn("issueStart=2013001", request.full_url)
        self.assertIn("pageSize=500", request.full_url)
        self.assertIn("cwl.gov.cn", request.full_url)
        self.assertIn("Mozilla", request.get_header("User-agent"))
        self.assertIn("cwl.gov.cn", request.get_header("Referer"))

    def test_min_issue_is_official_earliest_2013001(self):
        self.assertEqual(MIN_ISSUE, "2013001")

    def test_fetch_defaults_to_earliest_issue_and_accepts_2013001(self):
        opener = FakeOpener(
            api_payload(
                [
                    api_item(issue="2013001", day="2013-01-01", reds="01,02,03,04,05,06", blue="08"),
                ]
            )
        )
        records = fetch_draw_records(opener=opener)
        self.assertEqual([record["issue"] for record in records], ["2013001"])
        self.assertIn("issueStart=2013001", opener.requests[0].full_url)

    def test_fetch_ignores_records_before_min_issue(self):
        opener = FakeOpener(
            api_payload(
                [
                    api_item(issue="2012150", day="2012-12-30", reds="99,99,99,99,99,99", blue="99"),
                    api_item(issue="2013001", day="2013-01-01"),
                ]
            )
        )
        records = fetch_draw_records(opener=opener)
        self.assertEqual([record["issue"] for record in records], ["2013001"])

    def test_fetch_ignores_records_before_requested_start(self):
        opener = FakeOpener(
            api_payload(
                [
                    api_item(issue="2024001"),
                    api_item(issue="2024002"),
                ]
            )
        )
        records = fetch_draw_records(issue_start="2024002", opener=opener)
        self.assertEqual([record["issue"] for record in records], ["2024002"])

    def test_fetch_rejects_api_error_state(self):
        opener = FakeOpener(api_payload([], state=1, message="系统繁忙，请稍后再试"))
        with self.assertRaisesMessage(SyncError, "系统繁忙"):
            fetch_draw_records(opener=opener)

    def test_fetch_rejects_missing_result_list(self):
        opener = FakeOpener({"state": 0, "message": "查询成功"})
        with self.assertRaisesMessage(SyncError, "result"):
            fetch_draw_records(opener=opener)

    def test_fetch_rejects_network_errors(self):
        def failing_opener(request, timeout=None):
            raise urllib.error.URLError("network unreachable")

        with self.assertRaisesMessage(SyncError, "连接官方接口失败"):
            fetch_draw_records(opener=failing_opener)

    def test_fetch_rejects_invalid_json(self):
        opener = FakeOpener(b"<html>502 Bad Gateway</html>")
        with self.assertRaisesMessage(SyncError, "有效 JSON"):
            fetch_draw_records(opener=opener)

    def test_fetch_rejects_duplicate_issues(self):
        opener = FakeOpener(api_payload([api_item(), api_item()]))
        with self.assertRaisesMessage(SyncError, "重复期号"):
            fetch_draw_records(opener=opener)


class SyncTests(TestCase):
    def test_first_sync_is_full_and_stores_normalized_records(self):
        records = [
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024002", "2024-01-04", [5, 6, 7, 8, 9, 10], 12),
        ]
        with patch("lottery.services.fetch_draw_records", return_value=records) as fetch:
            report = sync_draws()

        self.assertEqual(fetch.call_args.kwargs["issue_start"], MIN_ISSUE)
        self.assertEqual(report.mode, "full")
        self.assertEqual(report.mode_label, "全量")
        self.assertEqual(report.start_issue, "2013001")
        self.assertEqual(report.fetched, 2)
        self.assertEqual(report.created, 2)
        self.assertEqual(report.updated, 0)
        self.assertEqual(report.stored, 2)
        self.assertEqual(report.latest_issue, "2024002")
        draw = Draw.objects.get(issue="2024001")
        self.assertEqual(draw.reds, [1, 2, 3, 4, 5, 6])
        self.assertEqual(draw.blue, 8)
        self.assertEqual(draw.draw_date, date(2024, 1, 2))

    def test_second_sync_is_incremental_and_idempotent(self):
        first = [
            stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024002", "2024-01-04", [5, 6, 7, 8, 9, 10], 12),
        ]
        second = [first[-1]]
        with patch("lottery.services.fetch_draw_records", side_effect=[first, second]) as fetch:
            sync_draws()
            report = sync_draws()

        self.assertEqual(
            [call.kwargs["issue_start"] for call in fetch.call_args_list],
            ["2013001", "2024002"],
        )
        self.assertEqual(report.mode, "incremental")
        self.assertEqual(report.mode_label, "增量")
        self.assertEqual(report.created, 0)
        self.assertEqual(report.updated, 0)
        self.assertEqual(report.unchanged, 1)
        self.assertEqual(Draw.objects.count(), 3)
        self.assertEqual(
            list(Draw.objects.values_list("issue", flat=True)),
            ["2024002", "2024001", "2013001"],
        )

    def test_incremental_sync_appends_new_issue_only(self):
        first = [
            stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
        ]
        second = [
            first[-1],
            stored_record("2024002", "2024-01-04", [5, 6, 7, 8, 9, 10], 12),
        ]
        with patch("lottery.services.fetch_draw_records", side_effect=[first, second]):
            sync_draws()
            report = sync_draws()

        self.assertEqual(report.created, 1)
        self.assertEqual(report.updated, 0)
        self.assertEqual(report.unchanged, 1)
        self.assertEqual(report.stored, 3)
        self.assertEqual(report.latest_issue, "2024002")
        self.assertEqual(
            list(Draw.objects.order_by("issue").values_list("issue", flat=True)),
            ["2013001", "2024001", "2024002"],
        )

    def test_incremental_sync_updates_changed_record(self):
        first = [
            stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
        ]
        changed = [
            first[0],
            stored_record("2024001", "2024-01-03", [1, 2, 3, 4, 5, 7], 16),
        ]
        with patch("lottery.services.fetch_draw_records", side_effect=[first, changed]):
            sync_draws()
            report = sync_draws()

        self.assertEqual(report.mode, "incremental")
        self.assertEqual(report.created, 0)
        self.assertEqual(report.updated, 1)
        self.assertEqual(report.unchanged, 1)
        self.assertEqual(report.stored, 2)
        draw = Draw.objects.get(issue="2024001")
        self.assertEqual(draw.draw_date, date(2024, 1, 3))
        self.assertEqual(draw.reds, [1, 2, 3, 4, 5, 7])
        self.assertEqual(draw.blue, 16)

    def test_full_flag_always_refetches_from_2013001(self):
        first = [
            stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
        ]
        with patch("lottery.services.fetch_draw_records", side_effect=[first, first]) as fetch:
            sync_draws()
            report = sync_draws(full=True)

        self.assertEqual(report.mode, "full")
        self.assertEqual(fetch.call_args.kwargs["issue_start"], "2013001")
        self.assertEqual(report.unchanged, 2)

    def test_fetch_failure_keeps_existing_data(self):
        first = [
            stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
        ]
        with patch("lottery.services.fetch_draw_records", side_effect=[first, SyncError("offline")]):
            sync_draws()
            with self.assertRaisesMessage(SyncError, "offline"):
                sync_draws()

        self.assertEqual(Draw.objects.count(), 2)
        self.assertEqual(
            Draw.objects.order_by("issue").values_list("issue", flat=True).first(),
            "2013001",
        )

    def test_invalid_record_rolls_back_whole_transaction(self):
        valid = stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8)
        invalid = {
            "issue": "2024002",
            "draw_date": date(2024, 1, 4),
            "reds": (1, 1, 2, 3, 4, 5),
            "blue": 8,
        }
        with patch("lottery.services.fetch_draw_records", return_value=[valid, invalid]):
            with self.assertRaises(SyncError):
                sync_draws()

        self.assertEqual(Draw.objects.count(), 0)

    def test_empty_api_result_does_not_create_or_delete(self):
        with patch("lottery.services.fetch_draw_records", return_value=[]):
            report = sync_draws()
        self.assertEqual(report.stored, 0)
        self.assertIsNone(report.latest_issue)
        self.assertEqual(report.created, 0)


class BackfillTests(TestCase):
    """旧库（仅含 2024001 及之后）升级后自动回填 2013001 起的历史。"""

    def setUp(self):
        self.old = [
            stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8),
            stored_record("2024002", "2024-01-04", [5, 6, 7, 8, 9, 10], 12),
        ]
        for record in self.old:
            persist(record)

    def test_old_database_backfills_from_2013001_and_remains_idempotent(self):
        history = stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 1)
        newest = stored_record("2024003", "2024-01-07", [2, 3, 4, 5, 6, 7], 16)
        first_batch = [history, *self.old, newest]
        second_batch = [newest]
        with patch(
            "lottery.services.fetch_draw_records",
            side_effect=[first_batch, second_batch],
        ) as fetch:
            report = sync_draws()
            self.assertEqual(fetch.call_args.kwargs["issue_start"], "2013001")
            self.assertEqual(report.mode, "backfill")
            self.assertEqual(report.mode_label, "历史回填")
            self.assertEqual(report.start_issue, "2013001")
            self.assertEqual(report.created, 2)
            self.assertEqual(report.updated, 0)
            self.assertEqual(report.unchanged, 2)
            self.assertEqual(report.stored, 4)
            self.assertEqual(report.latest_issue, "2024003")

            again = sync_draws()
            self.assertEqual(fetch.call_args.kwargs["issue_start"], "2024003")
            self.assertEqual(again.mode, "incremental")
            self.assertEqual(again.created, 0)
            self.assertEqual(again.unchanged, 1)
            self.assertEqual(again.stored, 4)

        self.assertEqual(
            list(Draw.objects.order_by("issue").values_list("issue", flat=True)),
            ["2013001", "2024001", "2024002", "2024003"],
        )

    def test_backfill_failure_keeps_old_data(self):
        with patch(
            "lottery.services.fetch_draw_records",
            side_effect=SyncError("连接官方接口失败：offline"),
        ):
            with self.assertRaisesMessage(SyncError, "offline"):
                sync_draws()

        self.assertEqual(Draw.objects.count(), 2)
        self.assertEqual(
            Draw.objects.order_by("issue").values_list("issue", flat=True).first(),
            "2024001",
        )

    def test_invalid_history_record_rolls_back_whole_backfill(self):
        history = stored_record("2013001", "2013-01-01", [1, 2, 3, 4, 5, 6], 1)
        invalid = {
            "issue": "2013002",
            "draw_date": date(2013, 1, 3),
            "reds": (1, 1, 2, 3, 4, 5),
            "blue": 1,
        }
        with patch(
            "lottery.services.fetch_draw_records",
            return_value=[history, invalid],
        ):
            with self.assertRaises(SyncError):
                sync_draws()

        self.assertEqual(Draw.objects.count(), 2)
        self.assertFalse(Draw.objects.filter(issue="2013001").exists())
        self.assertEqual(
            Draw.objects.order_by("issue").values_list("issue", flat=True).first(),
            "2024001",
        )


class ManagementCommandTests(TestCase):
    def test_command_syncs_and_reports(self):
        records = [stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8)]
        out = StringIO()
        with patch("lottery.services.fetch_draw_records", return_value=records):
            call_command("sync_ssq", stdout=out)

        self.assertIn("同步完成（全量", out.getvalue())
        self.assertEqual(Draw.objects.count(), 1)

    def test_command_reports_failure_without_touching_data(self):
        existing = [stored_record("2024001", "2024-01-02", [1, 2, 3, 4, 5, 6], 8)]
        with patch("lottery.services.fetch_draw_records", return_value=existing):
            sync_draws()
        with patch("lottery.services.fetch_draw_records", side_effect=SyncError("offline")):
            with self.assertRaisesMessage(CommandError, "已保留本地已有数据"):
                call_command("sync_ssq", stdout=StringIO())
        self.assertEqual(Draw.objects.count(), 1)
