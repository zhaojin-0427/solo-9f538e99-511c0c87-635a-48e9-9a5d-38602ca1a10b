"""月度结算共摊引擎（纯函数，不依赖数据库与 Web 框架）。

业务规则
========
* 馆员按 ``(馆, 月, 原单)`` 登记该月实展的图号与日期段；同一馆、同一图、
  同一天可能被多份核准单（图录）同时实展。
* 供图方对 ``(馆, 图, 日)`` 当天只收一笔，金额为该馆本月锁定的
  ``unit_price_fen``（每张图每天的单价，整数分）。
* 这笔钱按当天实展该图的**不同单号**均分：``q, r = divmod(单价, 单数)``，
  每单先摊 ``q`` 分；余下 ``r`` 分按**单号升序**每单补 1 分
  （升序后的前 ``r`` 个单号各多得 1 分）。
* 一张单在同一格内即便登记了多段重叠日期，也只算一次在场（按天去重）。
* 重算时以“展开到天的在场集合”为权威状态，因此日期段写法不同但实际
  展天相同的两份登记会得到相同的状态哈希，支撑重复出账幂等。
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from .scheduling import daterange

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReportItem:
    """一份登记中一张实展图及其若干日期段（闭区间）。"""

    image_id: str
    segments: tuple[tuple[date, date], ...]


@dataclass(frozen=True)
class ExhibitionReport:
    """某馆某月某原单的整份实展登记（同键重报即整份替换）。"""

    gallery_id: str
    month: str  # YYYY-MM
    order_id: str
    items: tuple[ReportItem, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class AllocationCell:
    """一个 ``(馆, 图, 日)`` 共摊格及其分摊结果。"""

    image_id: str
    day: date
    unit_price_fen: int
    order_ids: tuple[str, ...]          # 升序的不同单号
    shares_fen: dict[str, int]          # 单号 -> 该单在本格摊到的分


@dataclass(frozen=True)
class MonthAllocation:
    """一个 ``(馆, 月)`` 的完整共摊结果。"""

    gallery_id: str
    month: str
    unit_price_fen: int
    cells: tuple[AllocationCell, ...]
    totals_by_order: dict[str, int]     # 单号 -> 本月应摊金额（分）
    total_charged_fen: int              # 供图方实收总额 = 格数 * 单价
    state_hash: str


# ---------------------------------------------------------------------------
# 分摊
# ---------------------------------------------------------------------------

def split_cents(amount_fen: int, recipient_ids: Sequence[str]) -> dict[str, int]:
    """把 ``amount_fen`` 按 ``recipient_ids`` 均分。

    整除部分每单相同；余数按单号升序每单补一分（前 ``r`` 单各 +1）。
    调用方需保证单号非空且可排序；重复单号会先去重。
    """
    ids = sorted(set(recipient_ids))
    n = len(ids)
    if n == 0:
        return {}
    if amount_fen < 0:
        raise ValueError("分摊金额不能为负")
    base, remainder = divmod(amount_fen, n)
    return {
        order_id: base + (1 if rank < remainder else 0)
        for rank, order_id in enumerate(ids)
    }


def _expand_presence(
    reports: Sequence[ExhibitionReport],
) -> dict[tuple[str, date], set[str]]:
    """把各登记的日期段展开为 ``(图, 日) -> 在场单号集合``。"""
    presence: dict[tuple[str, date], set[str]] = {}
    for report in reports:
        for item in report.items:
            for start, end in item.segments:
                for day in daterange(start, end):
                    presence.setdefault((item.image_id, day), set()).add(
                        report.order_id
                    )
    return presence


def compute_state_hash(
    *,
    gallery_id: str,
    month: str,
    unit_price_fen: int,
    cells: Sequence[AllocationCell],
) -> str:
    """对“实展到天”的权威状态取哈希（内容不变则哈希不变）。"""
    payload = {
        "gallery_id": gallery_id,
        "month": month,
        "unit_price_fen": unit_price_fen,
        "cells": [
            [cell.image_id, cell.day.isoformat(), list(cell.order_ids)]
            for cell in cells
        ],
    }
    raw = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def allocate_month(
    *,
    gallery_id: str,
    month: str,
    unit_price_fen: int,
    reports: Sequence[ExhibitionReport],
) -> MonthAllocation:
    """计算一个馆一个月的全部共摊格与各核准单应摊金额。"""
    if unit_price_fen < 0:
        raise ValueError("单价（分）不能为负")

    presence = _expand_presence(reports)
    cells: list[AllocationCell] = []
    totals: dict[str, int] = {}

    for (image_id, day) in sorted(presence, key=lambda key: (key[0], key[1])):
        order_ids = sorted(presence[(image_id, day)])
        shares = split_cents(unit_price_fen, order_ids)
        for order_id, share in shares.items():
            totals[order_id] = totals.get(order_id, 0) + share
        cells.append(
            AllocationCell(
                image_id=image_id,
                day=day,
                unit_price_fen=unit_price_fen,
                order_ids=tuple(order_ids),
                shares_fen=shares,
            )
        )

    state_hash = compute_state_hash(
        gallery_id=gallery_id,
        month=month,
        unit_price_fen=unit_price_fen,
        cells=cells,
    )
    return MonthAllocation(
        gallery_id=gallery_id,
        month=month,
        unit_price_fen=unit_price_fen,
        cells=tuple(cells),
        totals_by_order=dict(sorted(totals.items())),
        total_charged_fen=len(cells) * unit_price_fen,
        state_hash=state_hash,
    )


def allocation_to_dict(allocation: MonthAllocation) -> dict:
    """把分摊结果转成可 JSON 序列化的快照结构。"""
    return {
        "gallery_id": allocation.gallery_id,
        "month": allocation.month,
        "unit_price_fen": allocation.unit_price_fen,
        "state_hash": allocation.state_hash,
        "total_charged_fen": allocation.total_charged_fen,
        "totals_by_order": dict(allocation.totals_by_order),
        "cells": [
            {
                "image_id": cell.image_id,
                "date": cell.day.isoformat(),
                "unit_price_fen": cell.unit_price_fen,
                "order_ids": list(cell.order_ids),
                "shares_fen": dict(cell.shares_fen),
            }
            for cell in allocation.cells
        ],
    }


def compute_deltas(
    posted_by_order: dict[str, int],
    target_by_order: dict[str, int],
) -> dict[str, int]:
    """目标应摊 - 已入账 = 本次更正差额（按单号排序，含 0）。"""
    order_ids = set(posted_by_order) | set(target_by_order)
    return {
        order_id: target_by_order.get(order_id, 0)
        - posted_by_order.get(order_id, 0)
        for order_id in sorted(order_ids)
    }
