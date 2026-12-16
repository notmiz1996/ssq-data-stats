"""官方开奖接口抓取与入库同步。

数据来源：中国福利彩票发行管理中心官方接口
https://www.cwl.gov.cn/cwl_admin/front/cwlkj/search/kjxx/findDrawNotice?name=ssq

同步策略：
- 本地无数据（首次运行）时从官网最早可查期号 2013001 全量拉取至最新一期；
- 已有数据但最早一条晚于 2013001（例如旧版本只导入了 2024001 之后）时，
  从 2013001 起自动回填缺失历史，无需删库；
- 已有完整历史（最早一条为 2013001）时，从本地最新期号增量拉取（含最新期），
  再按 issue 幂等 upsert；
- 抓取、解析、校验全部在写库前完成，写库使用事务，任何失败都不会破坏已有数据。
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable
from urllib.request import Request

from django.db import transaction

from .models import BLUE_MAX, BLUE_MIN, MIN_ISSUE, RED_COUNT, RED_MAX, RED_MIN, Draw

API_URL = (
    "https://www.cwl.gov.cn/cwl_admin/front/cwlkj/search/kjxx/findDrawNotice"
)
SITE_REFERER = "https://www.cwl.gov.cn/ygkj/wqkjgg/ssq/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": SITE_REFERER,
    "Accept": "application/json, text/plain, */*",
}
PAGE_SIZE = 500
DEFAULT_TIMEOUT = 15
ISSUE_PATTERN = re.compile(r"^[0-9]{7}$")

Opener = Callable[..., Any]


class SyncError(RuntimeError):
    """官方接口不可用或返回数据不合法；调用方应保留已有数据并提示用户。"""


@dataclass(frozen=True)
class SyncReport:
    mode: str  # "full" | "backfill" | "incremental"
    start_issue: str
    fetched: int
    created: int
    updated: int
    unchanged: int
    stored: int
    latest_issue: str | None

    @property
    def mode_label(self) -> str:
        return {
            "full": "全量",
            "backfill": "历史回填",
        }.get(self.mode, "增量")


def build_url(issue_start: str) -> str:
    """构造官方接口地址；接口一次返回该起始期号之后的全部记录。"""
    params = {
        "name": "ssq",
        "issueStart": issue_start,
        "issueEnd": "",
        "dayStart": "",
        "dayEnd": "",
        "pageNo": "1",
        "pageSize": str(PAGE_SIZE),
    }
    return f"{API_URL}?{urllib.parse.urlencode(params)}"


def _request_json(
    url: str,
    opener: Opener | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    if opener is None:
        opener = urllib.request.urlopen
    request = Request(url, headers=HEADERS, method="GET")
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read()
    except Exception as exc:  # 网络超时、DNS、HTTP 错误等
        raise SyncError(f"连接官方接口失败：{exc}") from exc

    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError("官方接口返回的不是有效 JSON。") from exc
    if not isinstance(payload, dict):
        raise SyncError("官方接口返回格式异常：应为 JSON 对象。")
    return payload


def parse_draw_item(item: Any) -> dict[str, Any]:
    """把官方接口的单条记录解析成入库字段，并做完整校验。

    返回 {"issue": str, "draw_date": date, "reds": tuple[int, ...], "blue": int}。
    """
    if not isinstance(item, dict):
        raise SyncError("官方接口返回格式异常：开奖记录应为对象。")

    issue = str(item.get("code", "")).strip()
    if not ISSUE_PATTERN.fullmatch(issue):
        raise SyncError(f"开奖记录期号不合法：{item.get('code')!r}。")

    raw_date = str(item.get("date", "")).strip()
    try:
        draw_date = date.fromisoformat(raw_date[:10])
    except ValueError as exc:
        raise SyncError(f"期号 {issue} 的开奖日期不合法：{raw_date!r}。") from exc

    raw_red = item.get("red")
    if not isinstance(raw_red, str):
        raise SyncError(f"期号 {issue} 的红球数据缺失或格式异常。")
    try:
        reds = [int(part.strip()) for part in raw_red.split(",") if part.strip()]
    except ValueError as exc:
        raise SyncError(f"期号 {issue} 的红球数据不合法：{raw_red!r}。") from exc
    if (
        len(reds) != RED_COUNT
        or len(set(reds)) != RED_COUNT
        or any(not RED_MIN <= number <= RED_MAX for number in reds)
    ):
        raise SyncError(f"期号 {issue} 的红球数据不合法：{raw_red!r}。")

    raw_blue = item.get("blue")
    try:
        blue = int(str(raw_blue).strip())
    except (TypeError, ValueError) as exc:
        raise SyncError(f"期号 {issue} 的蓝球数据不合法：{raw_blue!r}。") from exc
    if not BLUE_MIN <= blue <= BLUE_MAX:
        raise SyncError(f"期号 {issue} 的蓝球数据不合法：{raw_blue!r}。")

    return {
        "issue": issue,
        "draw_date": draw_date,
        "reds": tuple(sorted(reds)),
        "blue": blue,
    }


def fetch_draw_records(
    issue_start: str = MIN_ISSUE,
    opener: Opener | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """调用官方接口并返回解析、校验后的记录（按期号升序）。"""
    if not ISSUE_PATTERN.fullmatch(issue_start):
        raise SyncError(f"起始期号不合法：{issue_start!r}。")
    if issue_start < MIN_ISSUE:
        issue_start = MIN_ISSUE

    payload = _request_json(build_url(issue_start), opener=opener, timeout=timeout)

    if payload.get("state") not in (0, "0"):
        message = payload.get("message") or "未知错误"
        raise SyncError(f"官方接口返回异常：{message}。")

    result = payload.get("result")
    if not isinstance(result, list):
        raise SyncError("官方接口返回格式异常：缺少 result 列表。")

    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in result:
        # 接口若忽略 issueStart 返回更早期号，直接忽略；早于官网最早可查期 2013001 的数据不纳入。
        code = str(item.get("code", "")).strip() if isinstance(item, dict) else ""
        if ISSUE_PATTERN.fullmatch(code) and code < MIN_ISSUE:
            continue
        record = parse_draw_item(item)
        if record["issue"] < issue_start:
            continue
        if record["issue"] in seen:
            raise SyncError(f"官方接口返回了重复期号 {record['issue']}。")
        seen.add(record["issue"])
        records.append(record)

    records.sort(key=lambda record: record["issue"])
    return records


def _draw_values(record: dict[str, Any]) -> dict[str, Any]:
    red1, red2, red3, red4, red5, red6 = record["reds"]
    return {
        "draw_date": record["draw_date"],
        "red1": red1,
        "red2": red2,
        "red3": red3,
        "red4": red4,
        "red5": red5,
        "red6": red6,
        "blue": record["blue"],
    }


def sync_draws(
    *,
    full: bool = False,
    opener: Opener | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> SyncReport:
    """把官方开奖同步到本地数据库。

    - 本地为空或 full=True：从 2013001 全量抓取；
    - 已有数据但最早期号晚于 2013001：从 2013001 起回填缺失历史（如旧库仅含 2024001 起）；
    - 否则：从本地最新期号增量抓取并幂等 upsert。
    先抓取并校验所有记录，再在单个事务内写库；失败时抛出 SyncError，已有数据不变。
    """
    latest_local = (
        Draw.objects.order_by("-issue").values_list("issue", flat=True).first()
    )
    if full or latest_local is None:
        mode = "full"
        start_issue = MIN_ISSUE
    else:
        earliest_local = (
            Draw.objects.order_by("issue").values_list("issue", flat=True).first()
        )
        if earliest_local is not None and earliest_local > MIN_ISSUE:
            mode = "backfill"
            start_issue = MIN_ISSUE
        else:
            mode = "incremental"
            start_issue = latest_local

    records = fetch_draw_records(
        issue_start=start_issue, opener=opener, timeout=timeout
    )

    created = updated = unchanged = 0
    try:
        with transaction.atomic():
            for record in records:
                values = _draw_values(record)
                existing = Draw.objects.filter(issue=record["issue"]).first()
                if existing is None:
                    Draw.objects.create(issue=record["issue"], **values)
                    created += 1
                    continue
                changed = any(
                    getattr(existing, field) != value for field, value in values.items()
                )
                if changed:
                    for field, value in values.items():
                        setattr(existing, field, value)
                    existing.save()
                    updated += 1
                else:
                    unchanged += 1
    except Exception as exc:
        # 任何写入/校验错误都整体回滚，并统一成调用方可以提示的 SyncError。
        raise SyncError(f"写入本地开奖数据失败：{exc}") from exc

    stored = Draw.objects.count()
    latest_issue = (
        Draw.objects.order_by("-issue").values_list("issue", flat=True).first()
    )
    return SyncReport(
        mode=mode,
        start_issue=start_issue,
        fetched=len(records),
        created=created,
        updated=updated,
        unchanged=unchanged,
        stored=stored,
        latest_issue=latest_issue,
    )
