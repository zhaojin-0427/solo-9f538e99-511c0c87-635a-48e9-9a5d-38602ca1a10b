"""月度共摊引擎纯函数测试：均分、余数按单号升序补一分、去重与哈希幂等。"""
from __future__ import annotations

from datetime import date

from app.settlement import (
    ExhibitionReport,
    ReportItem,
    allocate_month,
    compute_deltas,
    split_cents,
)

D = date.fromisoformat


def report(order_id: str, items: list[tuple[str, list[tuple[str, str]]]]) -> ExhibitionReport:
    return ExhibitionReport(
        gallery_id="g1",
        month="2026-12",
        order_id=order_id,
        items=tuple(
            ReportItem(
                image_id=image,
                segments=tuple((D(s), D(e)) for s, e in segments),
            )
            for image, segments in items
        ),
    )


# ---------------------------------------------------------------------------
# split_cents：均分 + 余数升序补一分
# ---------------------------------------------------------------------------

def test_split_evenly_when_divisible():
    shares = split_cents(100, ["ORD-B", "ORD-A"])
    assert shares == {"ORD-A": 50, "ORD-B": 50}


def test_split_remainder_goes_to_ascending_order_ids():
    # 100 分 / 3 单 = 33 余 1 -> 升序第一单补 1 分：34/33/33。
    shares = split_cents(100, ["ORD-20261206-CCC", "ORD-20261206-AAA", "ORD-20261206-BBB"])
    assert shares == {
        "ORD-20261206-AAA": 34,
        "ORD-20261206-BBB": 33,
        "ORD-20261206-CCC": 33,
    }


def test_split_remainder_one_cent_for_four_orders():
    # 101 / 4 = 25 余 1 -> 升序第一单 26，其余 25。
    shares = split_cents(101, ["O4", "O1", "O3", "O2"])
    assert shares == {"O1": 26, "O2": 25, "O3": 25, "O4": 25}


def test_split_price_smaller_than_order_count():
    # 1 分 / 3 单：只有升序第一单拿 1 分，其余 0 分。
    shares = split_cents(1, ["C", "A", "B"])
    assert shares == {"A": 1, "B": 0, "C": 0}


def test_split_single_order_gets_full_price():
    assert split_cents(123, ["ORD-ONLY"]) == {"ORD-ONLY": 123}


def test_split_dedupes_recipients():
    assert split_cents(100, ["A", "A", "B"]) == {"A": 50, "B": 50}


# ---------------------------------------------------------------------------
# allocate_month：格、累计与总额
# ---------------------------------------------------------------------------

def test_two_orders_same_image_three_days_equal_split():
    reports = [
        report("ORD-O1", [("photo-a", [("2026-12-10", "2026-12-12")])]),
        report("ORD-O2", [("photo-a", [("2026-12-10", "2026-12-12")])]),
    ]
    alloc = allocate_month(
        gallery_id="g1", month="2026-12", unit_price_fen=100, reports=reports
    )
    assert len(alloc.cells) == 3
    assert alloc.total_charged_fen == 300  # 3 个图日格 * 100，供图方只收一笔/格
    assert alloc.totals_by_order == {"ORD-O1": 150, "ORD-O2": 150}
    for cell in alloc.cells:
        assert cell.shares_fen == {"ORD-O1": 50, "ORD-O2": 50}


def test_remainder_distributed_per_cell_by_ascending_order():
    # 三单同展一天，单价 100：升序最小单号每格拿 34。
    reports = [
        report("ORD-B", [("p", [("2026-12-11", "2026-12-11")])]),
        report("ORD-A", [("p", [("2026-12-11", "2026-12-11")])]),
        report("ORD-C", [("p", [("2026-12-11", "2026-12-11")])]),
    ]
    alloc = allocate_month(
        gallery_id="g1", month="2026-12", unit_price_fen=100, reports=reports
    )
    assert alloc.totals_by_order == {"ORD-A": 34, "ORD-B": 33, "ORD-C": 33}
    assert alloc.total_charged_fen == 100


def test_overlapping_segments_same_order_counted_once_per_day():
    # 同一单对同一张图登记两段重叠日期：每天只在场一次，不重复摊。
    reports = [
        report(
            "ORD-O1",
            [
                ("p", [("2026-12-10", "2026-12-11"), ("2026-12-11", "2026-12-12")]),
            ],
        ),
        report("ORD-O2", [("p", [("2026-12-10", "2026-12-12")])]),
    ]
    alloc = allocate_month(
        gallery_id="g1", month="2026-12", unit_price_fen=100, reports=reports
    )
    assert [cell.day.isoformat() for cell in alloc.cells] == [
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
    ]
    assert all(set(cell.order_ids) == {"ORD-O1", "ORD-O2"} for cell in alloc.cells)
    assert alloc.totals_by_order == {"ORD-O1": 150, "ORD-O2": 150}


def test_different_images_are_separate_cells_and_charges():
    reports = [
        report("ORD-O1", [
            ("p1", [("2026-12-10", "2026-12-10")]),
            ("p2", [("2026-12-10", "2026-12-10")]),
        ]),
    ]
    alloc = allocate_month(
        gallery_id="g1", month="2026-12", unit_price_fen=100, reports=reports
    )
    assert len(alloc.cells) == 2
    assert alloc.total_charged_fen == 200
    assert alloc.totals_by_order == {"ORD-O1": 200}


def test_mixed_shared_and_solo_days_accumulate_correctly():
    # O1 全三天；O2 只在 11 日加入 -> 10/12 日 O1 独摊 100，11 日各 50。
    reports = [
        report("ORD-O1", [("p", [("2026-12-10", "2026-12-12")])]),
        report("ORD-O2", [("p", [("2026-12-11", "2026-12-11")])]),
    ]
    alloc = allocate_month(
        gallery_id="g1", month="2026-12", unit_price_fen=100, reports=reports
    )
    by_day = {cell.day: cell.shares_fen for cell in alloc.cells}
    assert by_day[D("2026-12-10")] == {"ORD-O1": 100}
    assert by_day[D("2026-12-11")] == {"ORD-O1": 50, "ORD-O2": 50}
    assert by_day[D("2026-12-12")] == {"ORD-O1": 100}
    assert alloc.totals_by_order == {"ORD-O1": 250, "ORD-O2": 50}


def test_state_hash_stable_for_equivalent_segment_encoding():
    r1 = [report("O1", [("p", [("2026-12-10", "2026-12-12")])])]
    # 拆成首尾相接的两段，展天集合相同。
    r2 = [report("O1", [("p", [("2026-12-10", "2026-12-10"),
                              ("2026-12-11", "2026-12-12")])])]
    a1 = allocate_month(gallery_id="g", month="2026-12", unit_price_fen=100, reports=r1)
    a2 = allocate_month(gallery_id="g", month="2026-12", unit_price_fen=100, reports=r2)
    assert a1.state_hash == a2.state_hash


def test_state_hash_changes_when_presence_changes_or_price_changes():
    base = [report("O1", [("p", [("2026-12-10", "2026-12-12")])])]
    h1 = allocate_month(gallery_id="g", month="2026-12", unit_price_fen=100, reports=base).state_hash
    added = base + [report("O2", [("p", [("2026-12-11", "2026-12-11")])])]
    h2 = allocate_month(gallery_id="g", month="2026-12", unit_price_fen=100, reports=added).state_hash
    h3 = allocate_month(gallery_id="g", month="2026-12", unit_price_fen=101, reports=base).state_hash
    assert h1 != h2 and h1 != h3


def test_compute_deltas_covers_union():
    deltas = compute_deltas(
        posted_by_order={"O1": 150, "O2": 150},
        target_by_order={"O1": 134, "O3": 33},
    )
    assert deltas == {"O1": -16, "O2": -150, "O3": 33}
