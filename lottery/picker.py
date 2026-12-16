"""自动选号：五种出号方法的校验、生成与保证说明。

本模块只做号码生成，不读写数据库、不访问官方接口；所有输入错误统一抛出
``PickError``，由视图转换成页面提示。输出顺序经过排序，便于展示和测试。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations
from typing import Iterable, Sequence

from .models import BLUE_MAX, BLUE_MIN, RED_COUNT, RED_MAX, RED_MIN

MAX_TICKETS = 500
PRICE_PER_TICKET = 2
BLUE_COUNT = BLUE_MAX - BLUE_MIN + 1
RANDOM_MAX_REDS = 6
DANTUO_MAX_DAN = 5
DUPLEX_MAX_REDS = 20
COVER_MIN_POOL = 7
COVER_MAX_POOL = 15
COVER_LEVELS = (4, 5)

METHOD_RANDOM = "random"
METHOD_DANTUO = "dantuo"
METHOD_DUPLEX = "duplex"
METHOD_COVER4 = "cover4"
METHOD_COVER5 = "cover5"
METHOD_LABELS = {
    METHOD_RANDOM: "指定号码随机出号",
    METHOD_DANTUO: "胆拖",
    METHOD_DUPLEX: "复式",
    METHOD_COVER4: "中六保四",
    METHOD_COVER5: "中六保五",
}
METHOD_ORDER = (
    METHOD_RANDOM,
    METHOD_DANTUO,
    METHOD_DUPLEX,
    METHOD_COVER4,
    METHOD_COVER5,
)

Ticket = tuple[tuple[int, ...], int]


class PickError(ValueError):
    """自动选号的输入不合法，或按规则超过单次 500 注上限。"""


class CoverLimitError(RuntimeError):
    """覆盖算法无法在 500 注内完成（内部使用）。"""


@dataclass(frozen=True)
class PickOutcome:
    method: str
    method_label: str
    tickets: tuple[Ticket, ...]
    note: str = ""

    @property
    def count(self) -> int:
        return len(self.tickets)

    @property
    def amount(self) -> int:
        return self.count * PRICE_PER_TICKET


# ---------------------------------------------------------------------------
# 公共校验 / 采样辅助
# ---------------------------------------------------------------------------


def _check_set(
    values: Iterable[int], low: int, high: int, label: str
) -> list[int]:
    items = list(values)
    if any(not isinstance(value, int) or isinstance(value, bool) for value in items):
        raise PickError(f"{label}号码必须是整数。")
    if len(set(items)) != len(items):
        raise PickError(f"{label}号码重复，请勿重复选择。")
    if any(not low <= value <= high for value in items):
        raise PickError(
            f"{label}号码超出范围（应为 {low:02d}–{high:02d}）。"
        )
    return sorted(items)


def _resolve_rng(rng: random.Random | None) -> random.Random:
    return rng if rng is not None else random.Random()


def _sample_red_completions(
    fixed_reds: Sequence[int],
    sample_count: int,
    rng: random.Random,
) -> list[tuple[int, ...]]:
    """从剩余红球中随机选 ``sample_count`` 个互不相同的补齐组合。"""
    fixed = set(fixed_reds)
    remaining = [n for n in range(RED_MIN, RED_MAX + 1) if n not in fixed]
    need = RED_COUNT - len(fixed)
    total = math.comb(len(remaining), need)
    if sample_count > total:
        raise PickError(
            f"可选红球组合不足：最多可生成 {total} 个红球组合，"
            f"当前需要 {sample_count} 个。"
        )
    if sample_count == 0:
        return []

    combos: list[tuple[int, ...]] = []
    if total <= 2000 or sample_count > total // 2:
        all_combos = [
            tuple(sorted(fixed.union(extra)))
            for extra in combinations(remaining, need)
        ]
        combos = [tuple(combo) for combo in rng.sample(all_combos, sample_count)]
    else:
        seen: set[tuple[int, ...]] = set()
        while len(combos) < sample_count:
            combo = tuple(sorted(fixed.union(rng.sample(remaining, need))))
            if combo in seen:
                continue
            seen.add(combo)
            combos.append(combo)
    return combos


def _expand_blue(
    red_combos: Sequence[tuple[int, ...]],
    blues: Sequence[int],
    rng: random.Random | None,
) -> tuple[Ticket, ...]:
    """蓝球标准完整展开；未选蓝球时每个红球组合随机取 1 个蓝球。"""
    if blues:
        tickets = [(reds, blue) for reds in red_combos for blue in blues]
    else:
        rng = _resolve_rng(rng)
        tickets = [
            (reds, rng.randint(BLUE_MIN, BLUE_MAX)) for reds in red_combos
        ]
    tickets.sort()
    return tuple(tickets)


# ---------------------------------------------------------------------------
# 1) 指定号码随机出号
# ---------------------------------------------------------------------------


def generate_random(
    reds: Sequence[int],
    blues: Sequence[int],
    count: int,
    rng: random.Random | None = None,
) -> PickOutcome:
    """生成 ``count`` 个互不重复的完整注，每注包含全部指定红球。"""
    reds = _check_set(reds, RED_MIN, RED_MAX, "红球")
    blues = _check_set(blues, BLUE_MIN, BLUE_MAX, "蓝球")
    if len(reds) > RANDOM_MAX_REDS:
        raise PickError(
            f"红球最多指定 {RANDOM_MAX_REDS} 个，当前指定了 {len(reds)} 个。"
        )
    if not isinstance(count, int) or isinstance(count, bool):
        raise PickError("注数必须是整数。")
    if not 1 <= count <= MAX_TICKETS:
        raise PickError(f"注数必须在 1–{MAX_TICKETS} 之间，当前为 {count}。")

    choose = RED_COUNT - len(reds)
    remaining_count = (RED_MAX - RED_MIN + 1) - len(reds)
    red_options = math.comb(remaining_count, choose)
    blue_options = len(blues) if blues else BLUE_COUNT
    max_tickets = red_options * blue_options
    if count > max_tickets:
        raise PickError(
            f"按当前指定号码最多可生成 {max_tickets} 注，"
            f"少于所需的 {count} 注，已停止生成。"
        )

    rng = _resolve_rng(rng)
    blue_pool = list(blues) if blues else list(range(BLUE_MIN, BLUE_MAX + 1))
    blue_count = len(blue_pool)

    # 把注数尽量均衡地分给每个可选蓝球（相差不超过 1 注）。
    base, extra = divmod(count, blue_count)
    counts = [base] * blue_count
    if extra:
        for index in rng.sample(range(blue_count), extra):
            counts[index] += 1

    tickets: list[Ticket] = []
    for blue, per_blue in zip(blue_pool, counts):
        if per_blue == 0:
            continue
        for reds_combo in _sample_red_completions(reds, per_blue, rng):
            tickets.append((reds_combo, blue))
    tickets.sort()

    note = (
        "每注均包含全部指定红球；蓝球指定 0 个时从 16 个蓝球中随机，"
        "指定 1 个时固定该蓝球，指定多个时在所选蓝球中尽量均衡分配；"
        "完整注（6 红 + 1 蓝）互不重复。"
    )
    return PickOutcome(
        method=METHOD_RANDOM,
        method_label=METHOD_LABELS[METHOD_RANDOM],
        tickets=tuple(tickets),
        note=note,
    )


# ---------------------------------------------------------------------------
# 2) 胆拖
# ---------------------------------------------------------------------------


def generate_dantuo(
    dan: Sequence[int],
    tuo: Sequence[int],
    blues: Sequence[int],
    rng: random.Random | None = None,
) -> PickOutcome:
    dan = _check_set(dan, RED_MIN, RED_MAX, "红胆")
    tuo = _check_set(tuo, RED_MIN, RED_MAX, "红拖")
    blues = _check_set(blues, BLUE_MIN, BLUE_MAX, "蓝球")

    if not 1 <= len(dan) <= DANTUO_MAX_DAN:
        raise PickError(
            f"红胆必须选择 1–{DANTUO_MAX_DAN} 个，当前选择了 {len(dan)} 个。"
        )
    overlap = sorted(set(dan) & set(tuo))
    if overlap:
        raise PickError(
            "红胆与红拖不能重复："
            + "、".join(f"{number:02d}" for number in overlap)
            + "。"
        )
    if len(dan) + len(tuo) > RED_MAX - RED_MIN + 1:
        raise PickError("红胆与红拖合计不能超过 33 个红球。")

    need = RED_COUNT - len(dan)
    if len(tuo) < need:
        raise PickError(
            f"红拖数量不足：红胆 {len(dan)} 个时至少需要 {need} 个红拖，"
            f"当前只有 {len(tuo)} 个。"
        )

    blue_multiplier = len(blues) if blues else 1
    red_combos_count = math.comb(len(tuo), need)
    total = red_combos_count * blue_multiplier
    if total > MAX_TICKETS:
        raise PickError(
            f"按当前选择将生成 {total} 注，超过单次上限 {MAX_TICKETS} 注，"
            "已停止生成；请减少红拖或蓝球数量。"
        )

    red_combos = [
        tuple(sorted(dan + list(extra)))
        for extra in combinations(tuo, need)
    ]
    tickets = _expand_blue(red_combos, blues, rng)
    note = (
        "每注包含全部红胆，其余号码由红拖补足；全部红球组合均已生成。"
        "蓝球标准完整展开：选了蓝球时每个红球组合与每个所选蓝球各成一注，"
        "未选蓝球时每个红球组合随机取 1 个蓝球。"
    )
    return PickOutcome(
        method=METHOD_DANTUO,
        method_label=METHOD_LABELS[METHOD_DANTUO],
        tickets=tickets,
        note=note,
    )


# ---------------------------------------------------------------------------
# 3) 复式
# ---------------------------------------------------------------------------


def generate_duplex(
    reds: Sequence[int],
    blues: Sequence[int],
    rng: random.Random | None = None,
) -> PickOutcome:
    reds = _check_set(reds, RED_MIN, RED_MAX, "复式红球")
    blues = _check_set(blues, BLUE_MIN, BLUE_MAX, "蓝球")

    if len(reds) < RED_COUNT:
        raise PickError(
            f"复式红球至少需要选择 {RED_COUNT} 个，当前选择了 {len(reds)} 个。"
        )
    if len(reds) > DUPLEX_MAX_REDS:
        raise PickError(
            f"复式红球最多选择 {DUPLEX_MAX_REDS} 个，当前选择了 {len(reds)} 个。"
        )
    if len(reds) == RED_COUNT and len(blues) < 2:
        raise PickError(
            "复式至少需要有一个维度超过单式：红球不少于 7 个，或蓝球不少于 2 个。"
        )

    blue_multiplier = len(blues) if blues else 1
    red_combos_count = math.comb(len(reds), RED_COUNT)
    total = red_combos_count * blue_multiplier
    if total > MAX_TICKETS:
        raise PickError(
            f"按当前选择将生成 {total} 注，超过单次上限 {MAX_TICKETS} 注，"
            "已停止生成；请减少红球或蓝球数量。"
        )

    red_combos = list(combinations(reds, RED_COUNT))
    tickets = _expand_blue(red_combos, blues, rng)
    note = (
        "已生成所选红球的全部 6 球组合。蓝球标准完整展开：选了蓝球时每个红球组合"
        "与每个所选蓝球各成一注，未选蓝球时每个红球组合随机取 1 个蓝球。"
    )
    return PickOutcome(
        method=METHOD_DUPLEX,
        method_label=METHOD_LABELS[METHOD_DUPLEX],
        tickets=tickets,
        note=note,
    )


# ---------------------------------------------------------------------------
# 4/5) 中六保四 / 中六保五：确定性覆盖算法
# ---------------------------------------------------------------------------


def _greedy_cover(
    coverages: Sequence[int], universe_size: int
) -> list[int]:
    """贪心集合覆盖：每轮选覆盖当前未覆盖对象最多的候选。

    用整数位图表示候选覆盖集合；候选按固定顺序扫描，得票相同时取编号最小者，
    因此结果完全确定。超过单次上限时抛出 ``CoverLimitError``。
    """
    uncovered = (1 << universe_size) - 1
    chosen: list[int] = []
    while uncovered:
        if len(chosen) >= MAX_TICKETS:
            raise CoverLimitError
        best_index = -1
        best_count = 0
        for index, coverage in enumerate(coverages):
            count = (coverage & uncovered).bit_count()
            if count > best_count:
                best_count = count
                best_index = index
        if best_count == 0:
            raise CoverLimitError
        chosen.append(best_index)
        uncovered &= ~coverages[best_index]
    return chosen


@lru_cache(maxsize=None)
def _cover_ticket_masks(pool_size: int, level: int) -> tuple[int, ...]:
    """直接保证模型：对池内每个 6 元开奖子集 W，存在一注 T 满足
    ``|T ∩ W| >= level``。

    待覆盖对象与候选注都是池内全部 C(N, 6) 个 6 元子集；候选 T 覆盖所有
    与其交集不少于 ``level`` 的 W。这里不做“覆盖全部 4/5 元子集”的强条件，
    而是直接按开奖 6 元子集的交集条件做 bitset 贪心集合覆盖。
    """
    elements = list(range(pool_size))
    six_combos = list(combinations(elements, RED_COUNT))
    masks = [sum(1 << element for element in combo) for combo in six_combos]
    mask_index = {mask: index for index, mask in enumerate(masks)}
    universe_size = len(masks)
    byte_count = (universe_size + 7) // 8
    bit_values = [1 << element for element in elements]

    coverages: list[int] = []
    for combo in six_combos:
        ticket_mask = sum(bit_values[element] for element in combo)
        inside = [bit_values[element] for element in combo]
        outside = [
            bit_values[element]
            for element in elements
            if not ticket_mask & bit_values[element]
        ]
        bitmap = bytearray(byte_count)
        for overlap in range(level, RED_COUNT + 1):
            for inside_part in combinations(inside, overlap):
                inside_mask = sum(inside_part)
                for outside_part in combinations(outside, RED_COUNT - overlap):
                    world_mask = inside_mask | sum(outside_part)
                    world_index = mask_index[world_mask]
                    bitmap[world_index >> 3] |= 1 << (world_index & 7)
        coverages.append(int.from_bytes(bitmap, "little"))

    try:
        chosen = _greedy_cover(coverages, universe_size)
    except CoverLimitError as exc:
        raise PickError(
            f"红球覆盖组合超过单次上限 {MAX_TICKETS} 注，已停止生成；"
            "请减少红球池号码或改选中六保四。"
        ) from exc
    return tuple(masks[index] for index in chosen)


COVER_NOTES = {
    4: (
        "中六保四保证：对所选红球池的任意 6 个开奖红球，至少有一注包含其中 "
        "4 个或以上红球。注数由确定性覆盖算法自动生成，非数学最少；"
        "蓝球不影响保底。"
    ),
    5: (
        "中六保五保证：对所选红球池的任意 6 个开奖红球，至少有一注包含其中 "
        "5 个或以上红球。注数由确定性覆盖算法自动生成，非数学最少；"
        "蓝球不影响保底。"
    ),
}


def generate_cover(
    pool: Sequence[int],
    level: int,
    blues: Sequence[int],
    rng: random.Random | None = None,
) -> PickOutcome:
    pool = _check_set(pool, RED_MIN, RED_MAX, "红球池")
    blues = _check_set(blues, BLUE_MIN, BLUE_MAX, "蓝球")
    if level not in COVER_LEVELS:
        raise PickError("保底级别只能是中六保四（4）或中六保五（5）。")
    if not COVER_MIN_POOL <= len(pool) <= COVER_MAX_POOL:
        raise PickError(
            f"红球池需要选择 {COVER_MIN_POOL}–{COVER_MAX_POOL} 个红球，"
            f"当前选择了 {len(pool)} 个。"
        )

    pool_size = len(pool)
    masks = _cover_ticket_masks(pool_size, level)
    red_combos = [
        tuple(pool[index] for index in range(pool_size) if mask >> index & 1)
        for mask in masks
    ]
    blue_multiplier = len(blues) if blues else 1
    total = len(red_combos) * blue_multiplier
    if total > MAX_TICKETS:
        raise PickError(
            f"红球覆盖需要 {len(red_combos)} 注，展开蓝球后将生成 {total} 注，"
            f"超过单次上限 {MAX_TICKETS} 注，已停止生成；请减少蓝球数量。"
        )

    tickets = _expand_blue(red_combos, blues, rng)
    method = METHOD_COVER4 if level == 4 else METHOD_COVER5
    return PickOutcome(
        method=method,
        method_label=METHOD_LABELS[method],
        tickets=tickets,
        note=COVER_NOTES[level],
    )
