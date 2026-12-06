"""月度结算端到端测试：实展登记约束、共摊、首结锁价、差额更正、
冲账重开、账单链查询、核准单累计台账、幂等与失败原子性。
"""
from __future__ import annotations

import pytest

G = "g-sh"
M = "2026-12"
IMAGE = "photo-a"


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def add_license(client, gallery=G, image=IMAGE, start="2026-12-10",
                end="2026-12-20"):
    resp = client.post(
        "/licenses",
        json={"gallery_id": gallery, "image_id": image,
              "start_date": start, "end_date": end},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def create_order(
    client,
    *,
    galleries=(G,),
    image=IMAGE,
    opening="2026-12-10",
    range_end="2026-12-10",
    duration=3,
    slot_id="wall-a",
    backup="photo-backup",
):
    """登记许可并提交一份固定展期的核准单，返回原单号。"""
    for gallery in galleries:
        add_license(client, gallery, image)
    resp = client.post(
        "/approvals",
        json={
            "gallery_ids": list(galleries),
            "slots": [{"slot_id": slot_id, "preferred_image_id": image,
                       "backup_image_id": backup}],
            "duration_days": duration,
            "opening_range_start": opening,
            "opening_range_end": range_end,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["opening_date"] == opening
    assert body["choices"][0]["image_id"] == image
    return body["order_id"]


def day_segment(start: str, end: str) -> dict:
    return {"start_date": start, "end_date": end}


def image_item(image: str, segments: list[tuple[str, str]]) -> dict:
    return {
        "image_id": image,
        "segments": [day_segment(s, e) for s, e in segments],
    }


def put_report(client, order_id, items, *, gallery=G, month=M):
    return client.put(
        "/settlements/reports",
        json={"gallery_id": gallery, "month": month,
              "order_id": order_id, "items": items},
    )


def delete_report(client, order_id, *, gallery=G, month=M):
    return client.delete(
        "/settlements/reports",
        params={"gallery_id": gallery, "month": month, "order_id": order_id},
    )


def issue(client, *, gallery=G, month=M, price=None, mode="difference",
          note=None):
    body: dict = {"gallery_id": gallery, "month": month, "mode": mode}
    if price is not None:
        body["unit_price_fen"] = price
    if note is not None:
        body["note"] = note
    return client.post("/settlements/bills", json=body)


def line_map(bill: dict) -> dict[str, int]:
    return {line["order_id"]: line["amount_fen"] for line in bill["lines"]}


def sorted_ids(*ids: str) -> list[str]:
    return sorted(ids)


# ---------------------------------------------------------------------------
# 实展登记：约束与整份替换 / 撤回
# ---------------------------------------------------------------------------

def test_report_registration_scope_rules_and_full_replace(client):
    o1 = create_order(client)

    # 正常登记三天。
    resp = put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["replaced"] is False
    assert body["gallery_id"] == G and body["month"] == M
    assert body["items"][0]["segments"][0]["start_date"] == "2026-12-10"

    # 同键重报 -> 整份替换（只剩 12-10 一天）。
    resp = put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-10")])])
    assert resp.status_code == 200, resp.text
    assert resp.json()["replaced"] is True
    listed = client.get("/settlements/reports", params={"order_id": o1}).json()
    assert len(listed) == 1
    assert listed[0]["items"] == [
        {"image_id": IMAGE,
         "segments": [{"start_date": "2026-12-10", "end_date": "2026-12-10"}]}
    ]

    # 原单不存在 -> 404。
    resp = put_report(client, "ORD-20261206-NOPE",
                      [image_item(IMAGE, [("2026-12-10", "2026-12-10")])])
    assert resp.status_code == 404
    assert resp.json()["code"] == "NOT_FOUND"

    # 馆不在原单参展馆 -> 409。
    resp = put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-10")])],
                      gallery="g-bj")
    assert resp.status_code == 409
    assert resp.json()["code"] == "GALLERY_NOT_IN_ORDER"

    # 图不是原单入选图 -> 409。
    resp = put_report(client, o1, [image_item("photo-other", [("2026-12-10", "2026-12-10")])])
    assert resp.status_code == 409
    assert resp.json()["code"] == "IMAGE_NOT_SELECTED"

    # 日期段超出原单展期（原单 12-10 ~ 12-12）-> 409。
    resp = put_report(client, o1, [image_item(IMAGE, [("2026-12-13", "2026-12-14")])])
    assert resp.status_code == 409
    assert resp.json()["code"] == "SEGMENT_OUTSIDE_ORDER_PERIOD"

    # 月份格式非法 -> 422。
    resp = client.put(
        "/settlements/reports",
        json={"gallery_id": G, "month": "2026-13", "order_id": o1, "items": []},
    )
    assert resp.status_code == 422

    # 撤回 -> 删除；再撤 -> 404。
    resp = delete_report(client, o1)
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True
    assert client.get("/settlements/reports").json() == []
    resp = delete_report(client, o1)
    assert resp.status_code == 404


def test_segment_must_lie_within_declared_month(client):
    # 跨月展期：2026-12-31 开幕、3 天 -> 12-31 ~ 2027-01-02。
    add_license(client, G, IMAGE, "2026-12-01", "2027-01-31")
    resp = client.post(
        "/approvals",
        json={
            "gallery_ids": [G],
            "slots": [{"slot_id": "wall-a", "preferred_image_id": IMAGE,
                       "backup_image_id": "photo-backup"}],
            "duration_days": 3,
            "opening_range_start": "2026-12-31",
            "opening_range_end": "2026-12-31",
        },
    )
    assert resp.status_code == 201, resp.text
    o1 = resp.json()["order_id"]
    assert resp.json()["closing_date"] == "2027-01-02"

    # 登记 2026-12 月却包含 1 月日期：在原单展期内但不在登记月 -> 409。
    resp = put_report(
        client, o1,
        [image_item(IMAGE, [("2027-01-01", "2027-01-02")])],
        month="2026-12",
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "SEGMENT_OUTSIDE_MONTH"

    # 正确按 2027-01 登记 1 月段 -> 200。
    resp = put_report(
        client, o1,
        [image_item(IMAGE, [("2027-01-01", "2027-01-02")])],
        month="2027-01",
    )
    assert resp.status_code == 200, resp.text
    # 12-31 当天属于 2026-12，可单独登记到 12 月。
    resp = put_report(
        client, o1,
        [image_item(IMAGE, [("2026-12-31", "2026-12-31")])],
        month="2026-12",
    )
    assert resp.status_code == 200, resp.text


def test_post_alias_upsert_and_post_withdraw_action(client):
    o1 = create_order(client)
    payload = {
        "gallery_id": G, "month": M, "order_id": o1,
        "items": [image_item(IMAGE, [("2026-12-10", "2026-12-12")])],
    }
    # POST /reports 与 PUT 等价：首次登记。
    resp = client.post("/settlements/reports", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["replaced"] is False

    # 同键再 POST -> 整份替换。
    payload["items"] = [image_item(IMAGE, [("2026-12-10", "2026-12-10")])]
    resp = client.post("/settlements/reports", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["replaced"] is True
    assert client.get("/settlements/reports", params={"order_id": o1}).json()[0][
        "items"
    ][0]["segments"] == [{"start_date": "2026-12-10", "end_date": "2026-12-10"}]

    # POST /reports/withdraw 动作式撤回。
    resp = client.post(
        "/settlements/reports/withdraw",
        json={"gallery_id": G, "month": M, "order_id": o1},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True
    assert client.get("/settlements/reports").json() == []

    # 重复撤回 -> 404。
    resp = client.post(
        "/settlements/reports/withdraw",
        json={"gallery_id": G, "month": M, "order_id": o1},
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "NOT_FOUND"


def test_empty_items_replace_is_accepted(client):
    o1 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    resp = put_report(client, o1, [])
    assert resp.status_code == 200
    assert resp.json()["items"] == []

    resp = issue(client, price=100)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["action"] == "issued_original"
    assert body["bill"]["lines"] == []
    assert body["account"]["consistent"] is True
    assert body["account"]["target_total_fen"] == 0


# ---------------------------------------------------------------------------
# 首结：填价、锁价、幂等重复出账
# ---------------------------------------------------------------------------

def test_first_settlement_requires_price_then_locks_and_replays(client):
    o1 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])

    # 首结不带价 -> 409，且不落任何账单 / 价格。
    resp = issue(client)
    assert resp.status_code == 409
    assert resp.json()["code"] == "UNIT_PRICE_REQUIRED"
    assert client.get("/settlements/bills").json() == []
    account = client.get(f"/settlements/accounts/{G}/{M}").json()
    assert account["unit_price_fen"] is None

    # 首结带价 100 分/图/天：3 天独摊 -> 300 分。
    resp = issue(client, price=100)
    assert resp.status_code == 201, resp.text
    result = resp.json()
    assert result["replayed"] is False
    assert result["action"] == "issued_original"
    bill = result["bill"]
    assert bill["bill_id"].startswith("BILL-")
    assert bill["kind"] == "original"
    assert bill["unit_price_fen"] == 100
    assert line_map(bill) == {o1: 300}
    assert bill["total_amount_fen"] == 300
    assert len(bill["cells"]) == 3
    assert result["account"]["consistent"] is True
    assert result["account"]["orders"][0]["target_amount_fen"] == 300
    assert result["account"]["orders"][0]["posted_amount_fen"] == 300

    bill_id = bill["bill_id"]

    # 后续带不同价 -> 409 PRICE_LOCKED。
    resp = issue(client, price=200)
    assert resp.status_code == 409
    assert resp.json()["code"] == "PRICE_LOCKED"

    # 实展没变，重复出账（即便显式要 reissue）-> 返回上次原账，不新增。
    resp = issue(client, mode="reissue")
    assert resp.status_code == 201, resp.text
    replay = resp.json()
    assert replay["replayed"] is True
    assert replay["action"] == "replayed"
    assert replay["bill"]["bill_id"] == bill_id
    assert replay["reversal_bill"] is None
    bills = client.get("/settlements/bills", params={"gallery_id": G, "month": M}).json()
    assert [b["bill_id"] for b in bills] == [bill_id]


# ---------------------------------------------------------------------------
# 共摊规则：余数按单号升序各补一分
# ---------------------------------------------------------------------------

def test_remainder_split_uses_ascending_order_ids(client):
    o1 = create_order(client)
    o2 = create_order(client)
    o3 = create_order(client)
    for oid in (o1, o2, o3):
        put_report(client, oid, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])

    resp = issue(client, price=100)
    assert resp.status_code == 201, resp.text
    bill = resp.json()["bill"]

    ids = sorted_ids(o1, o2, o3)
    # 每格 100/3 -> 34 给升序首单，其余 33；三天累计 102/99/99。
    assert line_map(bill) == {ids[0]: 102, ids[1]: 99, ids[2]: 99}

    # 每个格的明细都按升序单号记录分摊。
    for cell in bill["cells"]:
        assert cell["date"] in ("2026-12-10", "2026-12-11", "2026-12-12")
        assert cell["order_ids"] == ids
        assert cell["shares_fen"] == {ids[0]: 34, ids[1]: 33, ids[2]: 33}

    # 各核准单台账累计入账 == 更正后实展应摊。
    for oid, expected in ((ids[0], 102), (ids[1], 99), (ids[2], 99)):
        ledger = client.get(f"/settlements/orders/{oid}/ledger").json()
        assert ledger["consistent"] is True
        assert ledger["posted_total_fen"] == expected
        assert ledger["current_allocation_fen"] == expected


# ---------------------------------------------------------------------------
# 核心流程：两单共摊首结 -> 补报第三单（总额不变、各单更正）-> 撤回 -> 再更正
# ---------------------------------------------------------------------------

def test_difference_corrections_after_supplement_and_withdrawal(client):
    o1 = create_order(client)
    o2 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    put_report(client, o2, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])

    # 首结：两单三天，每格 100/2 = 50，每单 150。
    b0 = issue(client, price=100).json()["bill"]
    assert line_map(b0) == {o1: 150, o2: 150}
    b0_id = b0["bill_id"]

    # 补报第三份图录 O3，且只实展 12-11 一天 -> 12-11 变成三单共摊。
    o3 = create_order(client)
    put_report(client, o3, [image_item(IMAGE, [("2026-12-11", "2026-12-11")])])

    tri = sorted_ids(o1, o2, o3)
    extra_share = {tri[0]: 34, tri[1]: 33, tri[2]: 33}  # 100/3 的余数分配
    target_after_supplement = {
        o1: 50 + extra_share[o1] + 50,   # 12-10 / 12-12 两单各 50
        o2: 50 + extra_share[o2] + 50,
        o3: extra_share[o3],
    }
    posted_before = {o1: 150, o2: 150, o3: 0}
    expected_d1 = {
        oid: target_after_supplement[oid] - posted_before.get(oid, 0)
        for oid in sorted(set(target_after_supplement) | set(posted_before))
    }
    nonzero_d1 = {k: v for k, v in expected_d1.items() if v != 0}

    resp = issue(client, mode="difference")
    assert resp.status_code == 201, resp.text
    result = resp.json()
    assert result["action"] == "issued_difference"
    d1 = result["bill"]
    assert d1["kind"] == "difference"
    assert line_map(d1) == nonzero_d1
    # 关键：供图方实收仍是 3 格 * 100 = 300（总额没变），
    # 但差额单按单校正（行金额有正有负，净额为 0）。
    assert d1["total_amount_fen"] == sum(nonzero_d1.values()) == 0
    assert any(v < 0 for v in nonzero_d1.values())
    assert any(v > 0 for v in nonzero_d1.values())
    assert result["account"]["consistent"] is True

    # 凭原账单号查账链：原账 + 差额更正账。
    detail = client.get(f"/settlements/bills/{b0_id}").json()
    assert [b["kind"] for b in detail["chain"]] == ["original", "difference"]
    assert [b["bill_id"] for b in detail["chain"]] == [b0_id, d1["bill_id"]]
    assert detail["account"]["consistent"] is True

    # 三张单的累计台账都与更正后实展一致。
    for oid, expected in target_after_supplement.items():
        ledger = client.get(f"/settlements/orders/{oid}/ledger").json()
        assert ledger["consistent"] is True, ledger
        assert ledger["posted_total_fen"] == expected
        assert ledger["current_allocation_fen"] == expected

    # 撤回 O2 的实展登记 -> 只剩 O1（10/12 独摊）与 O1+O3（11 共摊）。
    assert delete_report(client, o2).status_code == 200
    target_after_withdraw = {o1: 100 + 50 + 100, o3: 50, o2: 0}
    resp = issue(client, mode="difference")
    assert resp.status_code == 201, resp.text
    d2 = resp.json()["bill"]
    assert d2["kind"] == "difference"
    # D2 把账从“补报后目标”校正到“撤回后目标”。
    expected_d2 = {
        oid: target_after_withdraw[oid] - target_after_supplement.get(oid, 0)
        for oid in target_after_withdraw
        if target_after_withdraw[oid] - target_after_supplement.get(oid, 0) != 0
    }
    assert line_map(d2) == expected_d2
    assert resp.json()["account"]["consistent"] is True

    # O2 撤回后应摊为 0，累计入账（原账+两张差额）也必须回到 0。
    ledger_o2 = client.get(f"/settlements/orders/{o2}/ledger").json()
    assert ledger_o2["consistent"] is True
    assert ledger_o2["current_allocation_fen"] == 0
    assert ledger_o2["posted_total_fen"] == 0
    assert len(ledger_o2["entries"]) == 3  # B0、D1、D2

    # 账链完整：原账 + 两张差额单。
    detail = client.get(f"/settlements/bills/{b0_id}").json()
    assert [b["kind"] for b in detail["chain"]] == [
        "original", "difference", "difference"
    ]


# ---------------------------------------------------------------------------
# 冲账重开：红冲本月已结余额（含此前差额）+ 全额重开
# ---------------------------------------------------------------------------

def test_reissue_reverses_cumulative_balance_and_reopens(client):
    o1 = create_order(client)
    o2 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    put_report(client, o2, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    b0 = issue(client, price=100).json()["bill"]
    assert line_map(b0) == {o1: 150, o2: 150}

    # 第三单三天全部实展 -> 每格三单余数分摊。
    o3 = create_order(client)
    put_report(client, o3, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    tri = sorted_ids(o1, o2, o3)
    expected_target = {tri[0]: 102, tri[1]: 99, tri[2]: 99}

    resp = issue(client, mode="reissue")
    assert resp.status_code == 201, resp.text
    result = resp.json()
    assert result["action"] == "issued_reissue"
    reversal = result["reversal_bill"]
    reissue = result["bill"]
    assert reversal["kind"] == "reversal"
    assert reissue["kind"] == "reissue"
    # 红冲的是冲账前的累计已结余额（B0 的 150/150；O3 尚无入账）。
    assert line_map(reversal) == {o1: -150, o2: -150}
    assert reversal["total_amount_fen"] == -300
    assert reversal["paired_bill_id"] == reissue["bill_id"]
    # 重开单按更正后实展全额入账。
    assert line_map(reissue) == expected_target
    assert reissue["total_amount_fen"] == 300
    assert reissue["paired_bill_id"] == reversal["bill_id"]
    assert result["account"]["consistent"] is True

    # 三单台账一致：旧账被红冲抵消，重开全额生效。
    for oid, expected in expected_target.items():
        ledger = client.get(f"/settlements/orders/{oid}/ledger").json()
        assert ledger["consistent"] is True, ledger
        assert ledger["posted_total_fen"] == expected

    # 凭原账单号可查整条链：原账 -> 红冲 -> 重开。
    detail = client.get(f"/settlements/bills/{b0['bill_id']}").json()
    assert [b["kind"] for b in detail["chain"]] == [
        "original", "reversal", "reissue"
    ]
    assert [b["seq"] for b in detail["chain"]] == [1, 2, 3]

    # 实展没变时重复出账 -> 返回上次的重开结果（含配对红冲），不新增账。
    replay = issue(client, mode="reissue")
    assert replay.status_code == 201
    rp = replay.json()
    assert rp["replayed"] is True
    assert rp["bill"]["bill_id"] == reissue["bill_id"]
    assert rp["reversal_bill"]["bill_id"] == reversal["bill_id"]
    chain = client.get(f"/settlements/bills/{b0['bill_id']}").json()["chain"]
    assert len(chain) == 3


def test_reissue_reverses_including_prior_difference_lines(client):
    # 先开差额单（含新单 O3 的 +33），再把 O3 撤回、状态回到两单三天，
    # 然后冲账重开：红冲必须抵消“累计已结”而不只是原账。
    o1 = create_order(client)
    o2 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    put_report(client, o2, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    b0 = issue(client, price=100).json()["bill"]

    o3 = create_order(client)
    put_report(client, o3, [image_item(IMAGE, [("2026-12-11", "2026-12-11")])])
    d1 = issue(client, mode="difference").json()["bill"]
    # 汇总两张账的行（同一单多行需求和），得到冲账前的累计已结。
    cumulative: dict[str, int] = {}
    for bill in (b0, d1):
        for line in bill["lines"]:
            cumulative[line["order_id"]] = cumulative.get(line["order_id"], 0) + line["amount_fen"]

    # 撤回 O3 -> 实展回到 O1/O2 各三天。
    assert delete_report(client, o3).status_code == 200
    resp = issue(client, mode="reissue")
    assert resp.status_code == 201, resp.text
    result = resp.json()
    reversal = result["reversal_bill"]
    reissue = result["bill"]

    # 红冲行 = 此前每单累计入账的相反数（O3 也有一行 +33 被冲）。
    assert line_map(reversal) == {o: -amt for o, amt in sorted(cumulative.items())}
    assert set(line_map(reversal)) == {o1, o2, o3}
    # 重开 = 回到两单各 150。
    assert line_map(reissue) == {o1: 150, o2: 150}
    assert result["account"]["consistent"] is True

    ledger_o3 = client.get(f"/settlements/orders/{o3}/ledger").json()
    assert ledger_o3["consistent"] is True
    assert ledger_o3["posted_total_fen"] == 0
    assert ledger_o3["current_allocation_fen"] == 0


# ---------------------------------------------------------------------------
# 账单查询 / 过滤 / 404 / 跨馆台账
# ---------------------------------------------------------------------------

def test_bill_list_filter_and_not_found(client):
    o1 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])
    b0 = issue(client, price=100).json()["bill"]

    # 按核准单过滤账单。
    bills = client.get("/settlements/bills", params={"order_id": o1}).json()
    assert [b["bill_id"] for b in bills] == [b0["bill_id"]]
    assert client.get("/settlements/bills", params={"order_id": "ORD-NOPE"}).json() == []

    # 账单号查详情。
    detail = client.get(f"/settlements/bills/{b0['bill_id']}")
    assert detail.status_code == 200
    assert detail.json()["bill"]["bill_id"] == b0["bill_id"]

    # 不存在的账单 / 核准单 -> 404。
    assert client.get("/settlements/bills/BILL-20261206-NOPE").status_code == 404
    assert client.get("/settlements/orders/ORD-20261206-NOPE/ledger").status_code == 404

    # 不存在的馆月账也能给出零值对账结构。
    acc = client.get("/settlements/accounts/g-nowhere/2026-12").json()
    assert acc["consistent"] is True and acc["orders"] == [] and acc["bill_ids"] == []


def test_order_ledger_sums_across_galleries_and_months(client):
    # 一份核准单同时参展两个馆，两馆同月各自登记、各自出账。
    o1 = create_order(client, galleries=["g-sh", "g-bj"])
    assert put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])],
                      gallery="g-sh").status_code == 200
    assert put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])],
                      gallery="g-bj").status_code == 200

    r_sh = issue(client, gallery="g-sh", price=100)
    r_bj = issue(client, gallery="g-bj", price=100)
    assert r_sh.status_code == 201 and r_bj.status_code == 201

    ledger = client.get(f"/settlements/orders/{o1}/ledger").json()
    assert ledger["consistent"] is True
    assert ledger["current_allocation_fen"] == 600  # 两馆各 3 天 * 100
    assert ledger["posted_total_fen"] == 600
    assert len(ledger["entries"]) == 2
    assert {e["gallery_id"] for e in ledger["entries"]} == {"g-sh", "g-bj"}
    assert len(ledger["allocations"]) == 2
    assert {a["amount_fen"] for a in ledger["allocations"]} == {300}

    for gallery in ("g-sh", "g-bj"):
        acc = client.get(f"/settlements/accounts/{gallery}/2026-12").json()
        assert acc["consistent"] is True
        assert acc["orders"][0]["order_id"] == o1
        assert acc["orders"][0]["posted_amount_fen"] == 300


# ---------------------------------------------------------------------------
# 失败原子性：出账中途异常 -> 账单头 / 行 / 价格全部回滚
# ---------------------------------------------------------------------------

def test_billing_failure_leaves_no_half_bill(client, monkeypatch):
    o1 = create_order(client)
    put_report(client, o1, [image_item(IMAGE, [("2026-12-10", "2026-12-12")])])

    repo = client.app.state.repo

    def _boom(_conn, _bill_id, _lines):
        raise RuntimeError("injected mid-billing failure")

    # 账单头插入后、账单行插入时失败 -> 整个事务回滚。
    monkeypatch.setattr(repo, "_insert_bill_lines", _boom)
    with pytest.raises(RuntimeError, match="injected mid-billing failure"):
        repo.issue_monthly_bill(
            gallery_id=G, month=M, unit_price_fen=100, mode="difference"
        )

    assert repo.list_bills(gallery_id=G, month=M) == []
    with repo._connect() as conn:
        n_headers = conn.execute(
            "SELECT COUNT(*) AS c FROM settlement_bills"
        ).fetchone()["c"]
        n_lines = conn.execute(
            "SELECT COUNT(*) AS c FROM settlement_bill_lines"
        ).fetchone()["c"]
        n_prices = conn.execute(
            "SELECT COUNT(*) AS c FROM settlement_prices"
        ).fetchone()["c"]
    assert (n_headers, n_lines, n_prices) == (0, 0, 0)
    summary = repo.account_summary(G, M)
    assert summary["bill_ids"] == []
    assert summary["unit_price_fen"] is None
    # 实展登记不受影响。
    reports = repo.list_reports(gallery_id=G, month=M)
    assert len(reports) == 1 and reports[0]["order_id"] == o1

    # 补丁随 monkeypatch 撤销后，同一份实展可以正常首结。
    monkeypatch.undo()
    resp = issue(client, price=100)
    assert resp.status_code == 201, resp.text
    assert resp.json()["action"] == "issued_original"
    assert resp.json()["account"]["consistent"] is True
