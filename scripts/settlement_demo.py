#!/usr/bin/env python3
"""月度结算端到端演示 / 自检脚本（仅用标准库）。

用法：
    # 先启动服务（Docker Compose 或 uvicorn），然后：
    python3 scripts/settlement_demo.py [BASE_URL]

脚本会独立按“均分 + 余数单号升序补一分”重算期望金额，逐步核对：
共摊首结 -> 重复出账幂等 -> 补报第三单差额更正（总额不变、各单校正）
-> 撤回实展再更正 -> 冲账重开 -> 凭账单号查原账/更正账 -> 核准单累计一致
-> 错误码。任一断言失败以非零码退出。
建议在全新数据库上运行（脚本每次新建核准单，但馆月账单链会累积）。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
GALLERY = "branch-sh"
MONTH = "2026-12"
IMAGE = "photo-a"
DAY_START = "2026-12-10"
DAY_END = "2026-12-12"

failures: list[str] = []
checks = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(name)


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def seg(s: str, e: str) -> dict:
    return {"start_date": s, "end_date": e}


def report_items(days: list[tuple[str, str]]) -> list[dict]:
    return [{"image_id": IMAGE, "segments": [seg(s, e) for s, e in days]}]


def split_cents(amount: int, ids: list[str]) -> dict[str, int]:
    ids = sorted(set(ids))
    q, r = divmod(amount, len(ids))
    return {oid: q + (1 if i < r else 0) for i, oid in enumerate(ids)}


def line_map(bill: dict) -> dict[str, int]:
    return {line["order_id"]: line["amount_fen"] for line in bill["lines"]}


def main() -> int:
    section(f"0. 健康检查与 /docs 接口（{BASE}）")
    status, health = call("GET", "/health")
    check("GET /health == 200 {status: ok}", status == 200 and health.get("status") == "ok",
          f"{status} {health}")
    status, spec = call("GET", "/openapi.json")
    settle_paths = [p for p in spec.get("paths", {}) if p.startswith("/settlements")]
    check("OpenAPI 已包含全部 /settlements 路径（6 条）", len(settle_paths) == 6,
          f"{len(settle_paths)} 条路径")
    reports_ops = spec.get("paths", {}).get("/settlements/reports", {})
    check("登记同时提供 PUT/POST，撤回提供 DELETE 与 POST /withdraw",
          {"put", "post", "delete"} <= set(reports_ops)
          and "/settlements/reports/withdraw" in spec.get("paths", {}))

    section("1. 基础数据：分馆 branch-sh 登记 photo-a 许可（12-10 ~ 12-20）")
    status, lic = call("POST", "/licenses", {
        "gallery_id": GALLERY, "image_id": IMAGE,
        "start_date": "2026-12-10", "end_date": "2026-12-20",
    })
    check("许可登记 201", status == 201, f"license id={lic.get('id')}")

    def create_order(label: str) -> str:
        status, body = call("POST", "/approvals", {
            "gallery_ids": [GALLERY],
            "slots": [{"slot_id": "wall-a", "preferred_image_id": IMAGE,
                       "backup_image_id": "photo-backup"}],
            "duration_days": 3,
            "opening_range_start": DAY_START,
            "opening_range_end": DAY_START,
        })
        assert status == 201, f"核准单 {label} 创建失败: {status} {body}"
        print(f"  图录/核准单 {label}: {body['order_id']} "
              f"展期 {body['opening_date']} ~ {body['closing_date']} "
              f"入选图 {body['choices'][0]['image_id']}")
        return body["order_id"]

    section("2. 同一分馆的两份图录（两份核准单 O1/O2）展同一张照片")
    o1 = create_order("图录一 O1")
    o2 = create_order("图录二 O2")

    section("3. 馆员按馆+月+原单登记实展：两单均实展 photo-a 12-10 ~ 12-12")
    for oid, label in ((o1, "O1"), (o2, "O2")):
        status, body = call("PUT", "/settlements/reports", {
            "gallery_id": GALLERY, "month": MONTH, "order_id": oid,
            "items": report_items([(DAY_START, DAY_END)]),
        })
        check(f"{label} 实展登记 200", status == 200, f"replaced={body.get('replaced')}")

    section("4. 首结：填该馆本月每张图每天 100 分（整数），两单共摊")
    status, result = call("POST", "/settlements/bills", {
        "gallery_id": GALLERY, "month": MONTH, "unit_price_fen": 100,
        "mode": "difference",
    })
    check("首结 201 / issued_original",
          status == 201 and result.get("action") == "issued_original",
          f"status={status} action={result.get('action')} code={result.get('code')}")
    b0 = result["bill"]
    b0_id = b0["bill_id"]
    print(f"  原账账单号: {b0_id}（seq={b0['seq']} kind={b0['kind']}）")
    print(f"  原账行: {line_map(b0)}  账单合计 {b0['total_amount_fen']} 分")
    check("两单各摊 150 分（3 天 × 50）", line_map(b0) == {o1: 150, o2: 150},
          f"got {line_map(b0)}")
    check("馆月账一致", result["account"]["consistent"] is True)

    section("5. 实展没变，重复出账 -> 返回上次结果（同一账单号，不新增）")
    status, replay = call("POST", "/settlements/bills", {
        "gallery_id": GALLERY, "month": MONTH, "mode": "reissue",
    })
    check("重复出账 replayed=true 且账单号不变",
          status == 201 and replay.get("replayed") is True
          and replay["bill"]["bill_id"] == b0_id,
          f"replayed={replay.get('replayed')} bill={replay.get('bill', {}).get('bill_id')}")
    status, bills = call("GET", f"/settlements/bills?gallery_id={GALLERY}&month={MONTH}")
    check("账上仍只有原账一张", len(bills) == 1, f"{[b['bill_id'] for b in bills]}")

    section("6. 补报第三份图录 O3（仅 12-11 实展一天）-> 开差额单重算共摊")
    o3 = create_order("图录三 O3（补报）")
    status, body = call("PUT", "/settlements/reports", {
        "gallery_id": GALLERY, "month": MONTH, "order_id": o3,
        "items": report_items([("2026-12-11", "2026-12-11")]),
    })
    check("O3 补报登记 200", status == 200, f"status={status}")

    tri = sorted([o1, o2, o3])
    share_11 = split_cents(100, tri)          # 12-11 三单共摊：34/33/33
    target_supp = {
        o1: 50 + share_11[o1] + 50,          # 10、12 日 O1/O2 两单各 50
        o2: 50 + share_11[o2] + 50,
        o3: share_11[o3],
    }
    print(f"  12-11 三单分摊（单号升序 {tri}）: {share_11}")
    print(f"  补报后各单应摊: {target_supp}；供图方实收仍为 3 格 × 100 = 300 分")

    status, result = call("POST", "/settlements/bills", {
        "gallery_id": GALLERY, "month": MONTH, "mode": "difference",
    })
    check("差额单 201 / issued_difference",
          status == 201 and result.get("action") == "issued_difference",
          f"status={status} {result.get('code', '')}")
    d1 = result["bill"]
    d1_map = line_map(d1)
    expected_d1 = {
        oid: target_supp[oid] - 150
        for oid in (o1, o2)
    }
    expected_d1[o3] = target_supp[o3] - 0
    expected_d1 = {k: v for k, v in expected_d1.items() if v != 0}
    print(f"  差额单 {d1['bill_id']} 行（带符号）: {d1_map}")
    check("差额行 = 目标应摊 - 原已入账", d1_map == expected_d1,
          f"expected {expected_d1}")
    check("总费用没变（差额单净额为 0）但各单金额已校正",
          d1["total_amount_fen"] == 0 and any(v < 0 for v in d1_map.values())
          and any(v > 0 for v in d1_map.values()),
          f"net={d1['total_amount_fen']}")
    check("出账后馆月账一致", result["account"]["consistent"] is True)

    section("7. 凭账单号查原账与更正账（账链）")
    status, detail = call("GET", f"/settlements/bills/{b0_id}")
    chain = detail["chain"]
    check("按原账单号查到 [original, difference] 链",
          status == 200 and [b["kind"] for b in chain] == ["original", "difference"],
          f"{[(b['bill_id'], b['kind']) for b in chain]}")
    check("账链中的差额单即 D1", chain[1]["bill_id"] == d1["bill_id"])

    section("8. 撤回 O2 的实展登记 -> 再开差额单，O2 累计入账归零")
    status, body = call("DELETE",
                        f"/settlements/reports?gallery_id={GALLERY}"
                        f"&month={MONTH}&order_id={o2}")
    check("撤回 O2 登记 200 deleted=true", status == 200 and body.get("deleted") is True,
          f"{status} {body}")
    target_withdraw = {o1: 250, o3: 50, o2: 0}  # 10/12 O1 独摊 100；11 与 O3 各 50
    status, result = call("POST", "/settlements/bills", {
        "gallery_id": GALLERY, "month": MONTH, "mode": "difference",
    })
    check("撤回后差额单 201", status == 201, f"{status} {result.get('code','')}")
    d2 = result["bill"]
    expected_d2 = {
        oid: target_withdraw[oid] - target_supp.get(oid, 0)
        for oid in target_withdraw
        if target_withdraw[oid] - target_supp.get(oid, 0) != 0
    }
    check("第二张差额单行正确", line_map(d2) == expected_d2,
          f"got {line_map(d2)} expected {expected_d2}")
    check("馆月账一致", result["account"]["consistent"] is True)

    status, ledger_o2 = call("GET", f"/settlements/orders/{o2}/ledger")
    check("O2 台账：累计入账 = 更正后实展 0",
          ledger_o2["consistent"] is True
          and ledger_o2["posted_total_fen"] == 0
          and ledger_o2["current_allocation_fen"] == 0,
          f"posted={ledger_o2['posted_total_fen']} entries={len(ledger_o2['entries'])}")

    section("9. 补报 O2 与 O3 全三天 -> 冲掉本月已结余额再重开（reissue）")
    for oid in (o2, o3):
        days = [(DAY_START, DAY_END)]
        status, body = call("PUT", "/settlements/reports", {
            "gallery_id": GALLERY, "month": MONTH, "order_id": oid,
            "items": report_items(days),
        })
        check(f"{oid} 补报全三天 200", status == 200, f"status={status}")
    tri = sorted([o1, o2, o3])
    target_final = {tri[0]: 102, tri[1]: 99, tri[2]: 99}  # 每格 34/33/33 × 3 天

    status, result = call("POST", "/settlements/bills", {
        "gallery_id": GALLERY, "month": MONTH, "mode": "reissue",
    })
    check("冲账重开 201 / issued_reissue",
          status == 201 and result.get("action") == "issued_reissue",
          f"{status} {result.get('code','')}")
    reversal, reissue = result["reversal_bill"], result["bill"]
    print(f"  红冲单 {reversal['bill_id']} 行: {line_map(reversal)}")
    print(f"  重开单 {reissue['bill_id']} 行: {line_map(reissue)}")
    check("红冲单为负且配对重开单",
          reversal["kind"] == "reversal" and reversal["total_amount_fen"] < 0
          and reversal["paired_bill_id"] == reissue["bill_id"])
    check("重开单按最终实展全额 102/99/99", line_map(reissue) == target_final,
          f"got {line_map(reissue)}")
    check("重开后馆月账一致", result["account"]["consistent"] is True)

    section("10. 凭账单号查原账和全部更正账；各核准单累计核对")
    status, detail = call("GET", f"/settlements/bills/{b0_id}")
    kinds = [b["kind"] for b in detail["chain"]]
    print(f"  账单链（按 seq）: {[(b['bill_id'][-6:], b['kind']) for b in detail['chain']]}")
    check("账链 = original, difference, difference, reversal, reissue",
          kinds == ["original", "difference", "difference", "reversal", "reissue"],
          f"got {kinds}")
    for bill_id in (d1["bill_id"], d2["bill_id"], reversal["bill_id"], reissue["bill_id"]):
        status, _ = call("GET", f"/settlements/bills/{bill_id}")
        check(f"账单 {bill_id} 可凭号查询", status == 200, f"status={status}")

    all_ok = True
    for oid, expected in target_final.items():
        status, ledger = call("GET", f"/settlements/orders/{oid}/ledger")
        ok = (status == 200 and ledger["consistent"] is True
              and ledger["posted_total_fen"] == expected
              and ledger["current_allocation_fen"] == expected)
        all_ok &= ok
        print(f"  核准单 {oid}: 累计入账={ledger.get('posted_total_fen')} 分 "
              f"更正后应摊={ledger.get('current_allocation_fen')} 分 "
              f"账单行数={len(ledger.get('entries', []))} -> {'一致' if ok else '不一致'}")
        check(f"核准单 {oid} 累计入账与更正后实展一致", ok)
    check("三张核准单最终全部对账一致", all_ok)

    status, account = call("GET", f"/settlements/accounts/{GALLERY}/{MONTH}")
    print(f"  馆月汇总: 单价={account['unit_price_fen']} 分/图/天, "
          f"共摊格={account['cell_count']}（1 张图 × 3 天）, "
          f"供图方实收={account['total_charged_fen']} 分, "
          f"已入账合计={account['posted_total_fen']} 分, consistent={account['consistent']}")
    check("馆月汇总 consistent=true；3 个图日格各收 100，合计 300 分",
          account["consistent"] is True and account["posted_total_fen"] == 300
          and account["total_charged_fen"] == 300 and account["cell_count"] == 3,
          f"posted={account['posted_total_fen']} charged={account['total_charged_fen']} "
          f"cells={account['cell_count']}")

    section("11. 异常路径（错误码与不留脏数据）")
    status, body = call("PUT", "/settlements/reports", {
        "gallery_id": GALLERY, "month": MONTH, "order_id": o1,
        "items": report_items([("2026-12-10", "2026-12-12")]) + [
            {"image_id": "photo-not-selected", "segments": [seg("2026-12-10", "2026-12-10")]}],
    })
    check("登记未入选图 -> 409 IMAGE_NOT_SELECTED",
          status == 409 and body.get("code") == "IMAGE_NOT_SELECTED", f"{status} {body.get('code')}")
    status, body = call("POST", "/settlements/bills", {
        "gallery_id": GALLERY, "month": MONTH, "unit_price_fen": 999,
    })
    check("用不同价再次出账 -> 409 PRICE_LOCKED",
          status == 409 and body.get("code") == "PRICE_LOCKED", f"{status} {body.get('code')}")
    status, body = call("GET", "/settlements/bills/BILL-20261206-NOPE")
    check("查不存在账单 -> 404 NOT_FOUND",
          status == 404 and body.get("code") == "NOT_FOUND", f"{status}")

    section(f"结果：{checks - len(failures)}/{checks} 项通过")
    if failures:
        print("失败项：")
        for name in failures:
            print(f"  - {name}")
        return 1
    print("全部演示断言通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
