"""端到端 API 测试：登记许可 -> 核准排期 -> 作废许可 -> 查单复核。"""
from __future__ import annotations


def _add_license(client, gallery, image, start, end):
    resp = client.post(
        "/licenses",
        json={
            "gallery_id": gallery,
            "image_id": image,
            "start_date": start,
            "end_date": end,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _two_gallery_licenses(client, image, start, end, galleries=("g-sh", "g-bj")):
    return [_add_license(client, g, image, start, end) for g in galleries]


def test_health_and_openapi_available(client):
    assert client.get("/health").json() == {"status": "ok"}
    spec = client.get("/openapi.json").json()
    assert "/approvals" in spec["paths"]


def test_full_flow_schedule_then_void_then_recheck(client):
    # 两馆各登记首选图 p1（覆盖 12-10 ~ 12-20）与备图 b1（覆盖 12-10 ~ 12-31）。
    p1_ids = _two_gallery_licenses(client, "p1", "2026-12-10", "2026-12-20")
    _two_gallery_licenses(client, "b1", "2026-12-10", "2026-12-31")

    payload = {
        "gallery_ids": ["g-sh", "g-bj"],
        "slots": [
            {"slot_id": "wall-a", "preferred_image_id": "p1",
             "backup_image_id": "b1"},
        ],
        "duration_days": 7,
        "opening_range_start": "2026-12-10",
        "opening_range_end": "2026-12-18",
    }
    resp = client.post("/approvals", json=payload)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    order_id = body["order_id"]
    assert order_id.startswith("ORD-")
    assert body["opening_date"] == "2026-12-10"
    assert body["closing_date"] == "2026-12-16"
    assert body["swap_count"] == 0
    assert body["choices"] == [
        {"slot_id": "wall-a", "image_id": "p1", "used_backup": False}
    ]

    # 原单查询：许可齐全 -> valid。
    status = client.get(f"/approvals/{order_id}").json()
    assert status["status"] == "valid"
    assert status["issues"] == []
    initial_checked_at = status["last_checked_at"]
    # 原排期内容保持不变。
    assert status["opening_date"] == "2026-12-10"
    assert status["choices"][0]["image_id"] == "p1"

    # 作废 g-sh 的 p1 许可（误录），原单应失效并列出馆、图、缺失日期。
    void_resp = client.post(f"/licenses/{p1_ids[0]}/void")
    assert void_resp.status_code == 200
    assert order_id in void_resp.json()["affected_order_ids"]

    status = client.get(f"/approvals/{order_id}").json()
    assert status["status"] == "invalid"
    assert len(status["issues"]) == 1
    # 本次复核应刷新 last_checked_at（状态变化即更新复核时间）。
    assert status["last_checked_at"] >= initial_checked_at
    issue = status["issues"][0]
    assert issue["gallery_id"] == "g-sh"
    assert issue["image_id"] == "p1"
    assert issue["slot_id"] == "wall-a"
    assert issue["missing_dates"] == [
        f"2026-12-{day:02d}" for day in range(10, 17)
    ]

    # 补录一段接续许可（首尾相接），原单重新有效。
    _add_license(client, "g-sh", "p1", "2026-12-10", "2026-12-16")
    status = client.get(f"/approvals/{order_id}").json()
    assert status["status"] == "valid"
    assert status["issues"] == []


def test_no_available_schedule_returns_409(client):
    # 许可只有 3 天，展期要 7 天且限定开幕窗口 -> 排不开。
    _two_gallery_licenses(client, "p1", "2026-12-10", "2026-12-12")
    payload = {
        "gallery_ids": ["g-sh", "g-bj"],
        "slots": [
            {"slot_id": "wall-a", "preferred_image_id": "p1",
             "backup_image_id": "b1"},
        ],
        "duration_days": 7,
        "opening_range_start": "2026-12-10",
        "opening_range_end": "2026-12-12",
    }
    resp = client.post("/approvals", json=payload)
    assert resp.status_code == 409
    assert resp.json()["code"] == "NO_AVAILABLE_SCHEDULE"
    # 排不开不落单。
    assert client.get("/approvals").json() == []


def test_min_swap_wins_over_earlier_date(client):
    # 12-10 开幕的窗口首选缺 10 号当天只能换备图；12-11 起首选连续 -> 选更晚但零换图的日期。
    _two_gallery_licenses(client, "p1", "2026-12-11", "2026-12-20")
    _two_gallery_licenses(client, "b1", "2026-12-10", "2026-12-20")

    resp = client.post(
        "/approvals",
        json={
            "gallery_ids": ["g-sh", "g-bj"],
            "slots": [
                {"slot_id": "wall-a", "preferred_image_id": "p1",
                 "backup_image_id": "b1"},
            ],
            "duration_days": 5,
            "opening_range_start": "2026-12-10",
            "opening_range_end": "2026-12-15",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["opening_date"] == "2026-12-11"
    assert body["swap_count"] == 0
    assert body["choices"][0]["image_id"] == "p1"


def test_backup_selection_and_multi_slot_swap_count(client):
    # s1 首选 p1 全程可用；s2 首选 p2 无许可，备图 b2 可用。
    _two_gallery_licenses(client, "p1", "2026-12-10", "2026-12-20")
    _two_gallery_licenses(client, "b2", "2026-12-10", "2026-12-20")

    resp = client.post(
        "/approvals",
        json={
            "gallery_ids": ["g-sh", "g-bj"],
            "slots": [
                {"slot_id": "wall-a", "preferred_image_id": "p1",
                 "backup_image_id": "b1"},
                {"slot_id": "wall-b", "preferred_image_id": "p2",
                 "backup_image_id": "b2"},
            ],
            "duration_days": 4,
            "opening_range_start": "2026-12-10",
            "opening_range_end": "2026-12-12",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["swap_count"] == 1
    images = {c["slot_id"]: c["image_id"] for c in body["choices"]}
    assert images == {"wall-a": "p1", "wall-b": "b2"}


def test_validation_errors(client):
    # 许可起止颠倒 -> 422。
    resp = client.post(
        "/licenses",
        json={"gallery_id": "g1", "image_id": "p1",
              "start_date": "2026-12-20", "end_date": "2026-12-10"},
    )
    assert resp.status_code == 422

    # 首选与备图相同 -> 422。
    resp = client.post(
        "/approvals",
        json={
            "gallery_ids": ["g1"],
            "slots": [{"slot_id": "s1", "preferred_image_id": "p1",
                       "backup_image_id": "p1"}],
            "duration_days": 3,
        },
    )
    assert resp.status_code == 422

    # 查不存在的单号 -> 404。
    assert client.get("/approvals/ORD-20261206-NOPE").status_code == 404
    # 作废不存在的许可 -> 404。
    assert client.post("/licenses/9999/void").status_code == 404


def test_license_listing_marks_voided(client):
    lid = _add_license(client, "g1", "p1", "2026-12-10", "2026-12-12")
    assert client.get("/licenses").json()[0]["voided"] is False
    client.post(f"/licenses/{lid}/void")
    record = client.get("/licenses").json()[0]
    assert record["voided"] is True
    # 默认含已作废；过滤后为空。
    assert client.get("/licenses", params={"include_voided": False}).json() == []


def test_snapshot_kept_but_status_uses_current_licenses(client):
    _two_gallery_licenses(client, "p1", "2026-12-10", "2026-12-20")
    resp = client.post(
        "/approvals",
        json={
            "gallery_ids": ["g-sh", "g-bj"],
            "slots": [{"slot_id": "s1", "preferred_image_id": "p1",
                       "backup_image_id": "b1"}],
            "duration_days": 3,
            "opening_range_start": "2026-12-10",
            "opening_range_end": "2026-12-10",
        },
    )
    order_id = resp.json()["order_id"]
    # 排期结果（原排期）在作废后仍可查，只是状态变化。
    client.post(f"/licenses/{_get_license_id(client, 'g-sh', 'p1')}/void")
    body = client.get(f"/approvals/{order_id}").json()
    assert body["status"] == "invalid"
    assert body["opening_date"] == "2026-12-10"
    assert body["choices"][0]["image_id"] == "p1"


def _get_license_id(client, gallery, image):
    for item in client.get("/licenses").json():
        if item["gallery_id"] == gallery and item["image_id"] == image:
            return item["id"]
    raise AssertionError("license not found")
