"""展期排期引擎（纯函数，不依赖数据库与 Web 框架）。

业务规则
========
* 一张照片在一个馆的许可 ``[start, end]`` 首尾都算，多段许可可以接续，
  中间不允许缺任何一天。
* 每个版位从「首选图 / 备图」二选一；同一方案里所有参展馆、整个展期
  共用同一张入选图（每个版位只选一张图）。
* 先按「换图版位数」（未采用首选图而改用备图的版位数）最少排序，
  换图数相同时取最早开幕日。
* 给定可选开幕日范围时只在该范围内逐日尝试；未给范围时，从「今天」
  一直试到当前有效许可的最晚到期日。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Sequence

from .models import LicenseRecord


# ---------------------------------------------------------------------------
# 日期 / 区间基础工具
# ---------------------------------------------------------------------------

def daterange(start: date, end: date) -> Iterable[date]:
    """闭区间 ``[start, end]`` 逐日产出日期。"""
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def merge_intervals(intervals: Sequence[tuple[date, date]]) -> list[tuple[date, date]]:
    """合并若干闭区间，返回互不重叠、按起点排序的区间列表。"""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda item: item[0])
    merged: list[tuple[date, date]] = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        # 闭区间首尾相接（last_end + 1 == start）也算接续，直接合并。
        if start <= last_end + timedelta(days=1):
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def coverage_gaps(
    intervals: Sequence[tuple[date, date]],
    window_start: date,
    window_end: date,
) -> list[date]:
    """返回展期窗口 ``[window_start, window_end]`` 内未被任何区间覆盖的日期。

    许可区间首尾相接即视为连续（例如 1 日到期、2 日生效不缺天）。
    """
    gaps: list[date] = []
    cursor = window_start
    for seg_start, seg_end in merge_intervals(intervals):
        if seg_end < cursor:
            continue
        if seg_start > cursor:
            gaps.extend(daterange(cursor, min(seg_start - timedelta(days=1), window_end)))
        cursor = max(cursor, seg_end + timedelta(days=1))
        if cursor > window_end:
            break
    if cursor <= window_end:
        gaps.extend(daterange(cursor, window_end))
    return gaps


def covers(
    intervals: Sequence[tuple[date, date]],
    window_start: date,
    window_end: date,
) -> bool:
    """许可区间是否完整覆盖整个展期窗口，一天不缺。"""
    return not coverage_gaps(intervals, window_start, window_end)


# ---------------------------------------------------------------------------
# 排期
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SlotChoice:
    slot_id: str
    image_id: str
    used_backup: bool


@dataclass(frozen=True)
class SchedulePlan:
    opening_date: date
    closing_date: date
    duration_days: int
    choices: tuple[SlotChoice, ...]
    swap_count: int


@dataclass(frozen=True)
class SchedulingResult:
    feasible: bool
    plan: SchedulePlan | None
    reason: str | None = None


def _licenses_for(
    licenses: Iterable[LicenseRecord], gallery_id: str, image_id: str
) -> list[tuple[date, date]]:
    return [
        (lic.start_date, lic.end_date)
        for lic in licenses
        if lic.gallery_id == gallery_id
        and lic.image_id == image_id
        and not lic.voided
    ]


def _image_feasible(
    licenses: Sequence[LicenseRecord],
    gallery_ids: Sequence[str],
    image_id: str,
    opening: date,
    closing: date,
) -> bool:
    """一张图是否在每个馆都完整覆盖整个展期。"""
    for gallery_id in gallery_ids:
        intervals = _licenses_for(licenses, gallery_id, image_id)
        if not covers(intervals, opening, closing):
            return False
    return True


def _latest_license_end(licenses: Sequence[LicenseRecord]) -> date | None:
    ends = [lic.end_date for lic in licenses if not lic.voided]
    return max(ends) if ends else None


def find_schedule(
    *,
    gallery_ids: Sequence[str],
    slots: Sequence[tuple[str, str, str]],
    duration_days: int,
    licenses: Sequence[LicenseRecord],
    opening_range_start: date | None = None,
    opening_range_end: date | None = None,
    today: date | None = None,
) -> SchedulingResult:
    """寻找最优展期方案。

    :param gallery_ids: 参展馆 ID 列表（全期共用同一版选图）。
    :param slots: ``(版位 ID, 首选图 ID, 备图 ID)`` 列表。
    :param duration_days: 展期天数（含首尾）。
    :param licenses: 入账时有效的全部许可记录。
    :param opening_range_start: 可选开幕日范围起点（含）。
    :param opening_range_end: 可选开幕日范围终点（含）。
    :param today: 注入“今天”，便于测试；默认取本机日期。
    """
    if duration_days <= 0:
        return SchedulingResult(False, None, "展期天数必须为正整数")
    if not gallery_ids:
        return SchedulingResult(False, None, "至少需要一个参展馆")
    if not slots:
        return SchedulingResult(False, None, "至少需要一个版位")

    today = today or date.today()
    latest_end = _latest_license_end(licenses)

    if opening_range_start is not None and opening_range_end is not None:
        if opening_range_end < opening_range_start:
            return SchedulingResult(False, None, "开幕日范围起点晚于终点")
        search_start, search_end = opening_range_start, opening_range_end
    else:
        if latest_end is None:
            return SchedulingResult(False, None, "当前没有任何有效许可，无法排期")
        search_start = opening_range_start or today
        search_end = opening_range_end or latest_end
        if search_end < search_start:
            return SchedulingResult(False, None, "有效许可均已到期，无法排期")

    best: SchedulePlan | None = None
    # 逐日升序扫描：换图数相同的情况下，先出现的日期自然就是最早开幕日。
    for opening in daterange(search_start, search_end):
        closing = opening + timedelta(days=duration_days - 1)
        choices: list[SlotChoice] = []
        swap_count = 0
        day_feasible = True

        for slot_id, preferred, backup in slots:
            if _image_feasible(licenses, gallery_ids, preferred, opening, closing):
                choices.append(SlotChoice(slot_id, preferred, False))
                continue
            if _image_feasible(licenses, gallery_ids, backup, opening, closing):
                choices.append(SlotChoice(slot_id, backup, True))
                swap_count += 1
                continue
            day_feasible = False
            break

        if not day_feasible:
            continue
        if best is None or swap_count < best.swap_count:
            best = SchedulePlan(
                opening_date=opening,
                closing_date=closing,
                duration_days=duration_days,
                choices=tuple(choices),
                swap_count=swap_count,
            )
            if swap_count == 0:
                break  # 换图数已达理论最小值，无需再扫更晚日期。

    if best is None:
        return SchedulingResult(
            False,
            None,
            "在给定开幕日范围内，没有任何一天能让各馆全期许可齐全",
        )
    return SchedulingResult(True, best)


# ---------------------------------------------------------------------------
# 核准单复核（许可作废 / 补录后重新评估）
# ---------------------------------------------------------------------------

def find_gaps_for_plan(
    *,
    gallery_ids: Sequence[str],
    choices: Sequence[SlotChoice],
    opening_date: date,
    closing_date: date,
    licenses: Sequence[LicenseRecord],
) -> list[dict]:
    """按当前许可复核一份已核准方案，列出每个馆 / 图的缺许可日期。"""
    issues: list[dict] = []
    for gallery_id in gallery_ids:
        for choice in choices:
            intervals = _licenses_for(licenses, gallery_id, choice.image_id)
            missing = coverage_gaps(intervals, opening_date, closing_date)
            if missing:
                issues.append(
                    {
                        "gallery_id": gallery_id,
                        "slot_id": choice.slot_id,
                        "image_id": choice.image_id,
                        "missing_dates": [day.isoformat() for day in missing],
                    }
                )
    return issues
