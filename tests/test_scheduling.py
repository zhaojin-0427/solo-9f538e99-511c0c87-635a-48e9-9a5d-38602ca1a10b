"""排期引擎纯函数测试。"""
from __future__ import annotations

from datetime import date

from app.models import LicenseRecord
from app.scheduling import (
    SlotChoice,
    coverage_gaps,
    find_gaps_for_plan,
    find_schedule,
    merge_intervals,
)

D = date.fromisoformat


def lic(lid: int, gallery: str, image: str, start: str, end: str) -> LicenseRecord:
    return LicenseRecord(
        id=lid,
        gallery_id=gallery,
        image_id=image,
        start_date=D(start),
        end_date=D(end),
        created_at="2026-12-01T00:00:00+00:00",
    )


# ---------------------------------------------------------------------------
# 区间工具
# ---------------------------------------------------------------------------

def test_merge_intervals_touches_when_adjacent():
    # 1 日到期、2 日生效属于接续，不缺天。
    merged = merge_intervals([(D("2026-12-01"), D("2026-12-05")),
                              (D("2026-12-06"), D("2026-12-10"))])
    assert merged == [(D("2026-12-01"), D("2026-12-10"))]


def test_coverage_gaps_detects_missing_day():
    gaps = coverage_gaps(
        [(D("2026-12-01"), D("2026-12-03")), (D("2026-12-05"), D("2026-12-07"))],
        D("2026-12-01"),
        D("2026-12-07"),
    )
    assert gaps == [D("2026-12-04")]


def test_coverage_gaps_inclusive_endpoints():
    # 窗口首尾两天都必须被覆盖。
    gaps = coverage_gaps(
        [(D("2026-12-02"), D("2026-12-09"))],
        D("2026-12-01"),
        D("2026-12-10"),
    )
    assert gaps == [D("2026-12-01"), D("2026-12-10")]


# ---------------------------------------------------------------------------
# 择期规则
# ---------------------------------------------------------------------------

def test_prefers_earliest_opening_when_same_swaps():
    # 首选图在 12-10 ~ 12-20 全段可用，7 天展期 -> 最早 12-10 开幕。
    licenses = [
        lic(1, "g1", "p1", "2026-12-10", "2026-12-20"),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1")],
        duration_days=7,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-20"),
    )
    assert result.feasible
    assert result.plan.opening_date == D("2026-12-10")
    assert result.plan.closing_date == D("2026-12-16")
    assert result.plan.swap_count == 0
    assert result.plan.choices[0].image_id == "p1"
    assert result.plan.choices[0].used_backup is False


def test_min_swaps_beats_earlier_date():
    # 12-10 开幕的窗口（10~14）里首选 p1 缺 10 号当天，只能换备图（1 次换图）；
    # 12-11 开幕的窗口（11~15）首选 p1 全程覆盖（0 次换图），虽更晚仍应胜出。
    licenses = [
        lic(1, "g1", "p1", "2026-12-11", "2026-12-20"),
        lic(2, "g1", "b1", "2026-12-10", "2026-12-20"),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1")],
        duration_days=5,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-16"),
    )
    assert result.feasible
    assert result.plan.opening_date == D("2026-12-11")
    assert result.plan.swap_count == 0
    assert result.plan.choices[0].image_id == "p1"


def test_backup_chosen_when_preferred_impossible():
    licenses = [
        lic(1, "g1", "p1", "2026-12-01", "2026-12-05"),
        lic(2, "g1", "b1", "2026-12-10", "2026-12-20"),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1")],
        duration_days=5,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-16"),
    )
    assert result.feasible
    assert result.plan.choices[0].image_id == "b1"
    assert result.plan.swap_count == 1


def test_all_galleries_must_cover_every_day():
    # g1 全程覆盖，g2 只覆盖前半段 -> 该窗口不可行。
    licenses = [
        lic(1, "g1", "p1", "2026-12-10", "2026-12-31"),
        lic(2, "g2", "p1", "2026-12-10", "2026-12-12"),
        lic(3, "g2", "b1", "2026-12-10", "2026-12-11"),
    ]
    result = find_schedule(
        gallery_ids=["g1", "g2"],
        slots=[("s1", "p1", "b1")],
        duration_days=5,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-15"),
    )
    assert not result.feasible


def test_adjacent_licenses_chain_without_gap():
    # 两段许可首尾相接，覆盖 12-10 ~ 12-16 整段 7 天。
    licenses = [
        lic(1, "g1", "p1", "2026-12-10", "2026-12-13"),
        lic(2, "g1", "p1", "2026-12-14", "2026-12-16"),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1")],
        duration_days=7,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-10"),
    )
    assert result.feasible
    assert result.plan.opening_date == D("2026-12-10")


def test_no_range_searches_from_today_to_latest_license():
    today = D("2026-12-06")
    licenses = [
        lic(1, "g1", "p1", "2026-12-01", "2026-12-15"),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1")],
        duration_days=3,
        licenses=licenses,
        today=today,
    )
    assert result.feasible
    assert result.plan.opening_date == today


def test_voided_licenses_ignored():
    licenses = [
        LicenseRecord(
            id=1, gallery_id="g1", image_id="p1",
            start_date=D("2026-12-10"), end_date=D("2026-12-20"),
            voided=True, created_at="x",
        ),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1")],
        duration_days=3,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-12"),
    )
    assert not result.feasible


def test_swap_count_aggregates_multiple_slots():
    # s1 首选可行；s2 首选不可行、备图可行 -> swap_count=1，且按版位分别记录。
    licenses = [
        lic(1, "g1", "p1", "2026-12-10", "2026-12-20"),
        lic(2, "g1", "b2", "2026-12-10", "2026-12-20"),
    ]
    result = find_schedule(
        gallery_ids=["g1"],
        slots=[("s1", "p1", "b1"), ("s2", "p2", "b2")],
        duration_days=4,
        licenses=licenses,
        opening_range_start=D("2026-12-10"),
        opening_range_end=D("2026-12-12"),
    )
    assert result.feasible
    assert result.plan.swap_count == 1
    images = {c.slot_id: c.image_id for c in result.plan.choices}
    assert images == {"s1": "p1", "s2": "b2"}


# ---------------------------------------------------------------------------
# 复核
# ---------------------------------------------------------------------------

def test_find_gaps_lists_gallery_image_and_dates():
    # 展期 12-10 ~ 12-14；g2/p1 只覆盖到 12-12，缺 13、14 两天。
    licenses = [
        lic(1, "g1", "p1", "2026-12-10", "2026-12-14"),
        lic(2, "g2", "p1", "2026-12-10", "2026-12-12"),
    ]
    choices = [SlotChoice("s1", "p1", False)]
    issues = find_gaps_for_plan(
        gallery_ids=["g1", "g2"],
        choices=choices,
        opening_date=D("2026-12-10"),
        closing_date=D("2026-12-14"),
        licenses=licenses,
    )
    assert len(issues) == 1
    assert issues[0]["gallery_id"] == "g2"
    assert issues[0]["image_id"] == "p1"
    assert issues[0]["missing_dates"] == ["2026-12-13", "2026-12-14"]


def test_find_gaps_empty_when_fully_covered():
    licenses = [lic(1, "g1", "p1", "2026-12-10", "2026-12-14")]
    issues = find_gaps_for_plan(
        gallery_ids=["g1"],
        choices=[SlotChoice("s1", "p1", False)],
        opening_date=D("2026-12-10"),
        closing_date=D("2026-12-14"),
        licenses=licenses,
    )
    assert issues == []
