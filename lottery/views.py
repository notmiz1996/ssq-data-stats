"""页面视图：自动同步、选号统计、手动更新。"""

from __future__ import annotations

import re

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .models import BLUE_MAX, BLUE_MIN, MIN_ISSUE, RED_MAX, RED_MIN, Draw
from .services import SyncError, sync_draws

MAX_RED_PICKS = 6
ISSUE_PATTERN = re.compile(r"^[0-9]{7}$")

RED_MODE_ALL = "all"
RED_MODE_ADJACENT = "adjacent"
DEFAULT_RED_MODE = RED_MODE_ADJACENT
RED_MODE_LABELS = {
    RED_MODE_ADJACENT: "相邻",
    RED_MODE_ALL: "全部出现",
}
RED_MODE_RULES = {
    RED_MODE_ALL: "所选红球全部出现在同一期开奖中",
    RED_MODE_ADJACENT: (
        "所选红球全部出现在当期，且在当期 6 个红球升序排列中构成一个连续块"
        "（中间不能夹入其他开奖红球，所选号码本身不必连续）"
    ),
}

DEFAULT_HINT = (
    "请在下方选择红球（1–6 个）或蓝球（可多选）后点击“开始统计”，"
    "红区和蓝区会分别给出命中次数与命中明细。"
    "红区默认按“相邻”模式统计，可切换为“全部出现”。"
)


class QueryInputError(ValueError):
    """用户输入的选号/期号不合法。"""


def _brief(text: str, limit: int = 32) -> str:
    """错误提示中展示用户输入时截断超长内容，避免回显数千字符。"""
    text = str(text)
    return text if len(text) <= limit else f"{text[:limit]}…"


def _parse_pick(
    raw_values: list[str],
    minimum: int,
    maximum: int,
    label: str,
    max_count: int | None = None,
) -> list[int]:
    """解析同名多值参数（也兼容逗号分隔），去重并升序返回。"""
    picks: list[int] = []
    for raw_value in raw_values:
        for token in str(raw_value).replace("，", ",").split(","):
            token = token.strip()
            if not token:
                continue
            # 只接受 ASCII 数字：①、²、全角数字等都不能当成号码。
            if not (token.isascii() and token.isdigit()):
                raise QueryInputError(f"{label}格式错误：“{_brief(token)}”不是数字。")
            try:
                number = int(token)
            except ValueError as exc:
                # 例如超长数字串会触发 int() 的位数上限。
                raise QueryInputError(
                    f"{label}格式错误：“{_brief(token)}”不是有效数字。"
                ) from exc
            if not minimum <= number <= maximum:
                raise QueryInputError(
                    f"{label}号码超出范围：{_brief(token)}"
                    f"（应为 {minimum:02d}–{maximum:02d}）。"
                )
            if number not in picks:
                picks.append(number)
    if max_count is not None and len(picks) > max_count:
        raise QueryInputError(
            f"红区最多选择 {max_count} 个球，当前选择了 {len(picks)} 个。"
        )
    return sorted(picks)


def _parse_red_mode(raw_mode: str) -> str:
    """解析红区统计模式；未提供或无法识别时回退到默认的“相邻”模式。"""
    mode = str(raw_mode or "").strip().lower()
    return mode if mode in RED_MODE_LABELS else DEFAULT_RED_MODE


def _is_adjacent_block(draw_reds: list[int], selected: list[int]) -> bool:
    """判断所选红球（去重升序）是否在当期 6 个红球升序序列中构成连续块。

    选 1 个时只要出现即命中（平凡命中）；选 6 个时必须与当期红球完全一致。
    """
    count = len(selected)
    if count == 0 or count > len(draw_reds):
        return False
    return any(
        draw_reds[start : start + count] == selected
        for start in range(len(draw_reds) - count + 1)
    )


def _validate_start_issue(
    raw_start: str,
    latest_issue: str | None,
    issue_set: set[str],
) -> str | None:
    """返回错误文案；合法时返回 None。"""
    if not ISSUE_PATTERN.fullmatch(raw_start):
        return f"起始期号格式错误：“{_brief(raw_start)}”应为 7 位数字期号，例如 2013001。"
    if raw_start < MIN_ISSUE:
        return f"起始期号不能早于 {MIN_ISSUE}。"
    if latest_issue is None:
        return "本地暂无开奖数据，请先点击“立即更新”或稍后刷新页面重试。"
    if raw_start > latest_issue:
        return f"起始期号不能晚于最新期号 {latest_issue}。"
    if raw_start not in issue_set:
        return f"起始期号 {raw_start} 不存在。"
    return None


def index(request):
    # 每次打开/刷新页面都自动检查并补齐最新开奖；失败时保留本地数据并提示。
    sync_report = None
    sync_error = None
    try:
        sync_report = sync_draws()
    except SyncError as exc:
        sync_error = str(exc)

    draws = list(Draw.objects.order_by("-issue"))
    total_draws = len(draws)
    latest_issue = draws[0].issue if draws else None
    latest_date = draws[0].draw_date if draws else None
    issue_set = {draw.issue for draw in draws}
    issue_options = sorted(draws, key=lambda draw: draw.issue)

    raw_start = (request.GET.get("start_issue") or "").strip() or MIN_ISSUE
    raw_red = request.GET.getlist("red")
    raw_blue = request.GET.getlist("blue")
    red_mode = _parse_red_mode(request.GET.get("mode") or "")

    errors: list[str] = []
    selected_reds: list[int] = []
    selected_blues: list[int] = []

    start_error = _validate_start_issue(raw_start, latest_issue, issue_set)
    if start_error:
        errors.append(start_error)

    try:
        selected_reds = _parse_pick(
            raw_red, RED_MIN, RED_MAX, "红球", max_count=MAX_RED_PICKS
        )
    except QueryInputError as exc:
        errors.append(str(exc))
    try:
        selected_blues = _parse_pick(raw_blue, BLUE_MIN, BLUE_MAX, "蓝球")
    except QueryInputError as exc:
        errors.append(str(exc))

    hint = None
    red_result = None
    blue_result = None
    scope = None
    query_ran = False

    if not errors:
        if not selected_reds and not selected_blues:
            hint = DEFAULT_HINT
        else:
            query_ran = True
            scope = f"{raw_start} — {latest_issue}"
            # draws 已按期号倒序（最新在前），统计范围为起始期至最新一期。
            in_scope = [draw for draw in draws if draw.issue >= raw_start]
            if selected_reds:
                if red_mode == RED_MODE_ADJACENT:
                    red_hits = [
                        draw
                        for draw in in_scope
                        if _is_adjacent_block(draw.reds, selected_reds)
                    ]
                else:
                    wanted = frozenset(selected_reds)
                    red_hits = [
                        draw for draw in in_scope if wanted.issubset(draw.red_set)
                    ]
                red_result = {
                    "selected": selected_reds,
                    "count": len(red_hits),
                    "hits": red_hits,
                    "mode": red_mode,
                    "mode_label": RED_MODE_LABELS[red_mode],
                    "rule": RED_MODE_RULES[red_mode],
                }
            if selected_blues:
                wanted_blue = set(selected_blues)
                blue_hits = [draw for draw in in_scope if draw.blue in wanted_blue]
                blue_result = {
                    "selected": selected_blues,
                    "count": len(blue_hits),
                    "hits": blue_hits,
                }

    context = {
        "sync_report": sync_report,
        "sync_error": sync_error,
        "errors": errors,
        "hint": hint,
        "latest_issue": latest_issue,
        "latest_date": latest_date,
        "total_draws": total_draws,
        "start_options": issue_options,
        "selected_start": raw_start,
        "selected_reds": selected_reds,
        "selected_blues": selected_blues,
        "red_mode": red_mode,
        "red_range": range(RED_MIN, RED_MAX + 1),
        "blue_range": range(BLUE_MIN, BLUE_MAX + 1),
        "red_result": red_result,
        "blue_result": blue_result,
        "query_ran": query_ran,
        "scope": scope,
        "min_issue": MIN_ISSUE,
        "max_red_picks": MAX_RED_PICKS,
    }
    return render(request, "lottery/index.html", context)


@require_POST
def refresh(request):
    """手动“立即更新”按钮：成功后回到首页；失败保留数据并提示。"""
    try:
        report = sync_draws()
    except SyncError as exc:
        messages.error(request, f"手动更新失败，已保留本地数据：{exc}")
    else:
        messages.success(
            request,
            "手动更新成功"
            f"（{report.mode_label}）：新增 {report.created} 期，"
            f"更新 {report.updated} 期，本地共 {report.stored} 期，"
            f"最新 {report.latest_issue or '—'}。",
        )
    return redirect("lottery:index")
