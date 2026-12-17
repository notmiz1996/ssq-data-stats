"""页面视图：自动同步、选号统计、手动更新。"""

from __future__ import annotations

import re
from typing import Any, Callable

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST, require_http_methods

from .access import (
    TOKEN_EXPIRED,
    TOKEN_INVALID,
    TOKEN_OK,
    TOKEN_REVOKED,
    TOKEN_USED,
    consume_login_token,
    establish_login_session,
    inspect_login_token,
    lottery_login_required,
)
from .models import BLUE_MAX, BLUE_MIN, MIN_ISSUE, RED_MAX, RED_MIN, Draw
from .picker import (
    COVER_MAX_POOL,
    COVER_MIN_POOL,
    DANTUO_MAX_DAN,
    DUPLEX_MAX_REDS,
    MAX_TICKETS,
    METHOD_COVER4,
    METHOD_COVER5,
    METHOD_DANTUO,
    METHOD_DUPLEX,
    METHOD_LABELS,
    METHOD_RANDOM,
    PRICE_PER_TICKET,
    RANDOM_MAX_REDS,
    PickError,
    generate_cover,
    generate_dantuo,
    generate_duplex,
    generate_random,
)
from .services import SyncError, sync_draws

MAX_RED_PICKS = 6
ISSUE_PATTERN = re.compile(r"^[0-9]{7}$")

AUTO_METHOD_OPTIONS = [
    {
        "value": METHOD_RANDOM,
        "label": METHOD_LABELS[METHOD_RANDOM],
        "help": "指定 0–6 个红球与 0–16 个蓝球，输入注数后随机生成；每注都包含全部指定红球。",
    },
    {
        "value": METHOD_DANTUO,
        "label": METHOD_LABELS[METHOD_DANTUO],
        "help": "1–5 个红胆、红拖补足 6 个，生成全部红球组合；蓝球标准完整展开。",
    },
    {
        "value": METHOD_DUPLEX,
        "label": METHOD_LABELS[METHOD_DUPLEX],
        "help": "6–20 个红球、0–16 个蓝球，至少一个维度超过单式；生成全部 6 红组合。",
    },
    {
        "value": METHOD_COVER4,
        "label": METHOD_LABELS[METHOD_COVER4],
        "help": "红球池 7–15 个，保证任意 6 个开奖红球至少有一注命中 4 个红球。",
    },
    {
        "value": METHOD_COVER5,
        "label": METHOD_LABELS[METHOD_COVER5],
        "help": "红球池 7–15 个，保证任意 6 个开奖红球至少有一注命中 5 个红球。",
    },
]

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

# 一次性登录链接失败原因对应的友好中文提示（不泄露记录细节，不 500）。
LOGIN_FAILURE_MESSAGES = {
    TOKEN_EXPIRED: (
        "登录链接已过期",
        "这个专属登录链接已超过有效期。请让家人重新生成一个新的专属链接。",
    ),
    TOKEN_USED: (
        "登录链接已使用",
        "这个专属登录链接已经使用过一次，不能再次使用。"
        "如果换了设备，请让家人为你生成新的链接。",
    ),
    TOKEN_REVOKED: (
        "登录链接已撤销",
        "这个专属登录链接已被撤销。请让家人重新生成一个专属链接。",
    ),
    TOKEN_INVALID: (
        "登录链接无效",
        "没有找到这个专属登录链接。请确认链接完整，"
        "或请家人重新生成一个专属登录链接。",
    ),
}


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


def login_help(request):
    """未登录说明页：提示使用家人发来的专属链接（公开页面，无业务数据）。"""
    return render(request, "lottery/login_help.html")


def _login_failure_response(request, result: str):
    title, message = LOGIN_FAILURE_MESSAGES.get(
        result, LOGIN_FAILURE_MESSAGES[TOKEN_INVALID]
    )
    return render(
        request,
        "lottery/login_message.html",
        {"title": title, "message": message},
    )


@require_http_methods(["GET", "POST"])
def login_enter(request, token):
    """一次性登录入口。

    GET 只展示确认页（非消费性校验），避免微信/短信/安全软件预览把链接用掉；
    用户点击“点击登录”后 POST 才原子消费 token、建立长期会话并跳转首页。
    """
    if request.method == "GET":
        result = inspect_login_token(token)
        if result != TOKEN_OK:
            return _login_failure_response(request, result)
        return render(request, "lottery/login_confirm.html")

    result = consume_login_token(token)
    if result != TOKEN_OK:
        return _login_failure_response(request, result)
    establish_login_session(request)
    # 302 跳转到首页，地址栏不再保留 /enter/<token>/。
    return redirect("lottery:index")


@lottery_login_required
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


@lottery_login_required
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


# ---------------------------------------------------------------------------
# 自动选号
# ---------------------------------------------------------------------------


def _parse_auto_picks(
    raw_values: list[str],
    label: str,
    minimum: int,
    maximum: int,
    max_count: int | None = None,
) -> list[int]:
    """解析自动选号的多值参数；重复号码视为非法输入并明确提示。"""
    picks: list[int] = []
    seen: set[int] = set()
    for raw_value in raw_values:
        for token in str(raw_value).replace("，", ",").split(","):
            token = token.strip()
            if not token:
                continue
            if not (token.isascii() and token.isdigit()):
                raise PickError(f"{label}格式错误：“{_brief(token)}”不是数字。")
            try:
                number = int(token)
            except ValueError as exc:
                raise PickError(
                    f"{label}格式错误：“{_brief(token)}”不是有效数字。"
                ) from exc
            if number in seen:
                raise PickError(
                    f"{label}号码重复：{number:02d}，请勿重复选择。"
                )
            if not minimum <= number <= maximum:
                raise PickError(
                    f"{label}号码超出范围：{_brief(token)}"
                    f"（应为 {minimum:02d}–{maximum:02d}）。"
                )
            seen.add(number)
            picks.append(number)
    if max_count is not None and len(picks) > max_count:
        raise PickError(
            f"{label}最多选择 {max_count} 个，当前选择了 {len(picks)} 个。"
        )
    return sorted(picks)


def _parse_auto_count(
    raw_value: str | None,
    label: str,
    minimum: int,
    maximum: int,
) -> int:
    token = str(raw_value or "").strip()
    if not token:
        raise PickError(f"请输入{label}。")
    if not (token.isascii() and token.isdigit()):
        raise PickError(
            f"{label}格式错误：“{_brief(token)}”应为 {minimum}–{maximum} 的整数。"
        )
    try:
        value = int(token)
    except ValueError as exc:
        raise PickError(
            f"{label}格式错误：“{_brief(token)}”不是有效数字。"
        ) from exc
    if not minimum <= value <= maximum:
        raise PickError(
            f"{label}必须在 {minimum}–{maximum} 之间，当前为 {_brief(token)}。"
        )
    return value


def _parse_auto_fields(
    parsers: list[tuple[str, Callable[[], Any]]],
    errors: list[str],
    form: dict[str, Any],
) -> dict[str, Any] | None:
    """逐项解析；收集全部字段错误，仅在所有字段都合法时返回解析结果。"""
    parsed: dict[str, Any] = {}
    all_valid = True
    for key, parser in parsers:
        try:
            value = parser()
        except PickError as exc:
            errors.append(str(exc))
            all_valid = False
        else:
            parsed[key] = value
            form[key] = value
    return parsed if all_valid else None


def _try_auto_generate(errors: list[str], generator: Callable[[], Any]):
    try:
        return generator()
    except PickError as exc:
        errors.append(str(exc))
        return None


@lottery_login_required
@require_http_methods(["GET", "POST"])
def auto_pick(request):
    """自动选号页：独立于历史开奖数据，不触发官方接口同步。"""
    method = METHOD_RANDOM
    errors: list[str] = []
    result = None
    form: dict[str, Any] = {
        "random_red": [],
        "random_blue": [],
        "random_count": "",
        "dan": [],
        "tuo": [],
        "dantuo_blue": [],
        "duplex_red": [],
        "duplex_blue": [],
        "pool_red": [],
        "cover_blue": [],
    }

    if request.method == "POST":
        raw_method = str(request.POST.get("method") or "").strip()
        if raw_method in METHOD_LABELS:
            method = raw_method
        else:
            errors.append("请选择有效的选号方法。")

        if not errors:
            if method == METHOD_RANDOM:
                form["random_count"] = str(
                    request.POST.get("random_count") or ""
                ).strip()
                parsed = _parse_auto_fields(
                    [
                        (
                            "random_red",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("random_red"),
                                "红球",
                                RED_MIN,
                                RED_MAX,
                                max_count=RANDOM_MAX_REDS,
                            ),
                        ),
                        (
                            "random_blue",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("random_blue"),
                                "蓝球",
                                BLUE_MIN,
                                BLUE_MAX,
                            ),
                        ),
                        (
                            "random_count",
                            lambda: _parse_auto_count(
                                request.POST.get("random_count"),
                                "注数",
                                1,
                                MAX_TICKETS,
                            ),
                        ),
                    ],
                    errors,
                    form,
                )
                if parsed is not None:
                    result = _try_auto_generate(
                        errors,
                        lambda: generate_random(
                            parsed["random_red"],
                            parsed["random_blue"],
                            parsed["random_count"],
                        ),
                    )
            elif method == METHOD_DANTUO:
                parsed = _parse_auto_fields(
                    [
                        (
                            "dan",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("dan"),
                                "红胆",
                                RED_MIN,
                                RED_MAX,
                                max_count=DANTUO_MAX_DAN,
                            ),
                        ),
                        (
                            "tuo",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("tuo"),
                                "红拖",
                                RED_MIN,
                                RED_MAX,
                            ),
                        ),
                        (
                            "dantuo_blue",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("dantuo_blue"),
                                "蓝球",
                                BLUE_MIN,
                                BLUE_MAX,
                            ),
                        ),
                    ],
                    errors,
                    form,
                )
                if parsed is not None:
                    result = _try_auto_generate(
                        errors,
                        lambda: generate_dantuo(
                            parsed["dan"],
                            parsed["tuo"],
                            parsed["dantuo_blue"],
                        ),
                    )
            elif method == METHOD_DUPLEX:
                parsed = _parse_auto_fields(
                    [
                        (
                            "duplex_red",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("duplex_red"),
                                "复式红球",
                                RED_MIN,
                                RED_MAX,
                                max_count=DUPLEX_MAX_REDS,
                            ),
                        ),
                        (
                            "duplex_blue",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("duplex_blue"),
                                "蓝球",
                                BLUE_MIN,
                                BLUE_MAX,
                            ),
                        ),
                    ],
                    errors,
                    form,
                )
                if parsed is not None:
                    result = _try_auto_generate(
                        errors,
                        lambda: generate_duplex(
                            parsed["duplex_red"],
                            parsed["duplex_blue"],
                        ),
                    )
            else:
                parsed = _parse_auto_fields(
                    [
                        (
                            "pool_red",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("pool_red"),
                                "红球池",
                                RED_MIN,
                                RED_MAX,
                                max_count=COVER_MAX_POOL,
                            ),
                        ),
                        (
                            "cover_blue",
                            lambda: _parse_auto_picks(
                                request.POST.getlist("cover_blue"),
                                "蓝球",
                                BLUE_MIN,
                                BLUE_MAX,
                            ),
                        ),
                    ],
                    errors,
                    form,
                )
                if parsed is not None:
                    level = 4 if method == METHOD_COVER4 else 5
                    result = _try_auto_generate(
                        errors,
                        lambda: generate_cover(
                            parsed["pool_red"],
                            level,
                            parsed["cover_blue"],
                        ),
                    )

    context = {
        "method": method,
        "method_options": AUTO_METHOD_OPTIONS,
        "form": form,
        "errors": errors,
        "result": result,
        "red_range": range(RED_MIN, RED_MAX + 1),
        "blue_range": range(BLUE_MIN, BLUE_MAX + 1),
        "max_tickets": MAX_TICKETS,
        "price_per_ticket": PRICE_PER_TICKET,
        "random_max_reds": RANDOM_MAX_REDS,
        "dantuo_max_dan": DANTUO_MAX_DAN,
        "duplex_max_reds": DUPLEX_MAX_REDS,
        "cover_min_pool": COVER_MIN_POOL,
        "cover_max_pool": COVER_MAX_POOL,
    }
    return render(request, "lottery/auto_pick.html", context)
