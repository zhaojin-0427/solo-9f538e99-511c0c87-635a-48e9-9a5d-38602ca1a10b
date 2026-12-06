"""SQLite 存储层：许可登记、核准单（含入账时的许可快照）与月度结算。"""
from __future__ import annotations

import calendar
import json
import os
import secrets
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .models import LicenseRecord
from .settlement import (
    ExhibitionReport,
    ReportItem,
    allocation_to_dict,
    allocate_month,
    compute_deltas,
)

DEFAULT_DB_PATH = Path(os.environ.get("APP_DB_PATH", "/data/approvals.db"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _month_bounds(month: str) -> tuple[date, date]:
    """``YYYY-MM`` -> 该月第一天与最后一天（闭区间）。"""
    year, mon = (int(part) for part in month.split("-"))
    last_day = calendar.monthrange(year, mon)[1]
    return date(year, mon, 1), date(year, mon, last_day)


class NoScheduleError(Exception):
    """按当前有效许可排不出可用展期。"""


class NotFoundError(Exception):
    """资源不存在。"""


class SettlementError(Exception):
    """月度结算业务校验 / 出账失败（带稳定错误码与 HTTP 状态）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "SETTLEMENT_ERROR",
        status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class Repository:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # SQLite 的 WAL 支持多读单写；再用进程内锁串行化写事务。
        self._write_lock = threading.Lock()
        self._init_schema()

    # ------------------------------------------------------------------
    # 连接与建表
    # ------------------------------------------------------------------
    def _connect(self):
        import sqlite3

        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS licenses (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    gallery_id  TEXT NOT NULL,
                    image_id    TEXT NOT NULL,
                    start_date  TEXT NOT NULL,
                    end_date    TEXT NOT NULL,
                    voided      INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_licenses_lookup
                    ON licenses (gallery_id, image_id, voided);

                CREATE TABLE IF NOT EXISTS approvals (
                    order_id        TEXT PRIMARY KEY,
                    status          TEXT NOT NULL,
                    request_json    TEXT NOT NULL,
                    plan_json       TEXT NOT NULL,
                    license_snapshot TEXT NOT NULL,
                    swap_count      INTEGER NOT NULL,
                    scheduled_at    TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL
                );

                -- 月度结算：馆员按 (馆, 月, 原单) 登记的整份实展
                CREATE TABLE IF NOT EXISTS exhibition_reports (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    gallery_id  TEXT NOT NULL,
                    month       TEXT NOT NULL,
                    order_id    TEXT NOT NULL
                                REFERENCES approvals(order_id),
                    items_json  TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL,
                    UNIQUE (gallery_id, month, order_id)
                );
                CREATE INDEX IF NOT EXISTS idx_reports_account
                    ON exhibition_reports (gallery_id, month);
                CREATE INDEX IF NOT EXISTS idx_reports_order
                    ON exhibition_reports (order_id);

                -- 首结锁定的馆月单价（分 / 图 / 天），后续更正沿用
                CREATE TABLE IF NOT EXISTS settlement_prices (
                    gallery_id      TEXT NOT NULL,
                    month           TEXT NOT NULL,
                    unit_price_fen  INTEGER NOT NULL CHECK (unit_price_fen >= 0),
                    first_bill_id   TEXT NOT NULL,
                    created_at      TEXT NOT NULL,
                    PRIMARY KEY (gallery_id, month)
                );

                -- 账单头：original 原账 / difference 差额更正单 /
                -- reversal 冲账单 / reissue 冲账后重开单
                CREATE TABLE IF NOT EXISTS settlement_bills (
                    bill_id          TEXT PRIMARY KEY,
                    chain_id         TEXT NOT NULL,
                    gallery_id       TEXT NOT NULL,
                    month            TEXT NOT NULL,
                    seq              INTEGER NOT NULL,
                    kind             TEXT NOT NULL
                                     CHECK (kind IN ('original','difference','reversal','reissue')),
                    state_hash       TEXT NOT NULL,
                    unit_price_fen   INTEGER NOT NULL,
                    total_amount_fen INTEGER NOT NULL,
                    lines_json       TEXT NOT NULL,
                    snapshot_json    TEXT NOT NULL,
                    paired_bill_id   TEXT,
                    note             TEXT,
                    created_at       TEXT NOT NULL,
                    UNIQUE (gallery_id, month, seq)
                );
                CREATE INDEX IF NOT EXISTS idx_bills_account
                    ON settlement_bills (gallery_id, month, seq);
                CREATE INDEX IF NOT EXISTS idx_bills_chain
                    ON settlement_bills (chain_id);

                -- 账单行（冗余一份便于按核准单累计入账求和）
                CREATE TABLE IF NOT EXISTS settlement_bill_lines (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    bill_id       TEXT NOT NULL
                                  REFERENCES settlement_bills(bill_id) ON DELETE CASCADE,
                    order_id      TEXT NOT NULL,
                    amount_fen    INTEGER NOT NULL,
                    seq_in_bill   INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bill_lines_order
                    ON settlement_bill_lines (order_id);
                CREATE INDEX IF NOT EXISTS idx_bill_lines_bill
                    ON settlement_bill_lines (bill_id);
                """
            )

    # ------------------------------------------------------------------
    # 许可
    # ------------------------------------------------------------------
    def create_license(
        self, gallery_id: str, image_id: str, start: date, end: date
    ) -> LicenseRecord:
        created_at = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO licenses (gallery_id, image_id, start_date, end_date,
                                      voided, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (gallery_id, image_id, start.isoformat(), end.isoformat(), created_at),
            )
            row = conn.execute(
                "SELECT * FROM licenses WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return self._row_to_license(row)

    def void_license(self, license_id: int) -> dict[str, Any]:
        """作废误录许可，并返回因此变为缺许可的核准单号列表。"""
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM licenses WHERE id = ?", (license_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"许可 {license_id} 不存在")
            if row["voided"]:
                return {"id": license_id, "voided": True, "affected_order_ids": []}
            conn.execute(
                "UPDATE licenses SET voided = 1 WHERE id = ?", (license_id,)
            )
            affected = [
                r["order_id"]
                for r in conn.execute(
                    "SELECT order_id FROM approvals ORDER BY scheduled_at"
                ).fetchall()
            ]
        return {"id": license_id, "voided": True, "affected_order_ids": affected}

    def list_licenses(self, *, include_voided: bool = True) -> list[LicenseRecord]:
        sql = "SELECT * FROM licenses"
        if not include_voided:
            sql += " WHERE voided = 0"
        sql += " ORDER BY id"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_license(row) for row in rows]

    def active_licenses(self) -> list[LicenseRecord]:
        return self.list_licenses(include_voided=False)

    @staticmethod
    def _row_to_license(row) -> LicenseRecord:
        return LicenseRecord(
            id=row["id"],
            gallery_id=row["gallery_id"],
            image_id=row["image_id"],
            start_date=date.fromisoformat(row["start_date"]),
            end_date=date.fromisoformat(row["end_date"]),
            voided=bool(row["voided"]),
            created_at=row["created_at"],
        )

    # ------------------------------------------------------------------
    # 核准单
    # ------------------------------------------------------------------
    def create_approval(
        self,
        *,
        request_payload: dict[str, Any],
        plan: dict[str, Any],
        license_snapshot: list[dict[str, Any]],
        swap_count: int,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            order_id = self._generate_order_id(conn)
            conn.execute(
                """
                INSERT INTO approvals (order_id, status, request_json, plan_json,
                                       license_snapshot, swap_count,
                                       scheduled_at, last_checked_at)
                VALUES (?, 'valid', ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    json.dumps(request_payload, ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False),
                    json.dumps(license_snapshot, ensure_ascii=False),
                    swap_count,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM approvals WHERE order_id = ?", (order_id,)
            ).fetchone()
        return self._row_to_approval(row)

    def get_approval(self, order_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE order_id = ?", (order_id,)
            ).fetchone()
        return self._row_to_approval(row) if row else None

    def list_approvals(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals ORDER BY scheduled_at"
            ).fetchall()
        return [self._row_to_approval(row) for row in rows]

    def update_approval_status(
        self, order_id: str, status: str, checked_at: str | None = None
    ) -> str:
        checked_at = checked_at or _utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE approvals SET status = ?, last_checked_at = ? WHERE order_id = ?",
                (status, checked_at, order_id),
            )
        return checked_at

    @staticmethod
    def _row_to_approval(row) -> dict[str, Any]:
        return {
            "order_id": row["order_id"],
            "status": row["status"],
            "request": json.loads(row["request_json"]),
            "plan": json.loads(row["plan_json"]),
            "license_snapshot": json.loads(row["license_snapshot"]),
            "swap_count": row["swap_count"],
            "scheduled_at": row["scheduled_at"],
            "last_checked_at": row["last_checked_at"],
        }

    @staticmethod
    def _generate_order_id(conn) -> str:
        stamp = date.today().strftime("%Y%m%d")
        for _ in range(5):
            candidate = f"ORD-{stamp}-{secrets.token_hex(3).upper()}"
            exists = conn.execute(
                "SELECT 1 FROM approvals WHERE order_id = ?", (candidate,)
            ).fetchone()
            if not exists:
                return candidate
        raise RuntimeError("订单号生成冲突，请重试")

    # ------------------------------------------------------------------
    # 月度结算：实展登记（馆 + 月 + 原单 唯一，重报整份替换）
    # ------------------------------------------------------------------
    def _validate_report_items(
        self,
        conn,
        *,
        gallery_id: str,
        month: str,
        order_id: str,
        items: list[dict[str, Any]],
    ) -> None:
        """把登记内容限定在原单的参展馆、入选图与展期内。"""
        row = conn.execute(
            "SELECT request_json, plan_json FROM approvals WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"核准单 {order_id} 不存在，无法登记实展")

        request_payload = json.loads(row["request_json"])
        plan = json.loads(row["plan_json"])
        order_galleries = list(request_payload["gallery_ids"])
        if gallery_id not in order_galleries:
            raise SettlementError(
                f"馆 {gallery_id} 不是原单 {order_id} 的参展馆"
                f"（原单参展馆：{', '.join(order_galleries)}）",
                code="GALLERY_NOT_IN_ORDER",
            )

        selected_images = {choice["image_id"] for choice in plan["choices"]}
        period_start = date.fromisoformat(plan["opening_date"])
        period_end = date.fromisoformat(plan["closing_date"])
        month_first, month_last = _month_bounds(month)

        for item in items:
            image_id = item.get("image_id")
            if image_id not in selected_images:
                raise SettlementError(
                    f"图号 {image_id} 不在原单 {order_id} 的入选图中"
                    f"（入选图：{', '.join(sorted(selected_images))}）",
                    code="IMAGE_NOT_SELECTED",
                )
            for segment in item.get("segments", []):
                try:
                    seg_start = date.fromisoformat(segment["start_date"])
                    seg_end = date.fromisoformat(segment["end_date"])
                except (KeyError, ValueError) as exc:
                    raise SettlementError(
                        "日期段格式无效，需要 YYYY-MM-DD 的 start_date/end_date",
                        code="SEGMENT_DATE_INVALID",
                        status_code=422,
                    ) from exc
                if seg_end < seg_start:
                    raise SettlementError(
                        f"图 {image_id} 的日期段 {seg_start} ~ {seg_end} 起止颠倒",
                        code="SEGMENT_DATE_INVALID",
                        status_code=422,
                    )
                if seg_start < period_start or seg_end > period_end:
                    raise SettlementError(
                        f"图 {image_id} 的日期段 {seg_start} ~ {seg_end} 超出原单 "
                        f"{order_id} 的展期 {period_start} ~ {period_end}",
                        code="SEGMENT_OUTSIDE_ORDER_PERIOD",
                    )
                if seg_start < month_first or seg_end > month_last:
                    raise SettlementError(
                        f"图 {image_id} 的日期段 {seg_start} ~ {seg_end} 不属于登记月份 "
                        f"{month}（{month_first} ~ {month_last}）",
                        code="SEGMENT_OUTSIDE_MONTH",
                    )

    def upsert_exhibition_report(
        self,
        *,
        gallery_id: str,
        month: str,
        order_id: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """按 (馆, 月, 原单) 整份替换登记，返回落库记录。"""
        now = _utc_now_iso()
        items_json = json.dumps(items, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            self._validate_report_items(
                conn,
                gallery_id=gallery_id,
                month=month,
                order_id=order_id,
                items=items,
            )
            existing = conn.execute(
                """
                SELECT id FROM exhibition_reports
                WHERE gallery_id = ? AND month = ? AND order_id = ?
                """,
                (gallery_id, month, order_id),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE exhibition_reports
                    SET items_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (items_json, now, existing["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM exhibition_reports WHERE id = ?",
                    (existing["id"],),
                ).fetchone()
                replaced = True
            else:
                cur = conn.execute(
                    """
                    INSERT INTO exhibition_reports
                        (gallery_id, month, order_id, items_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (gallery_id, month, order_id, items_json, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM exhibition_reports WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
                replaced = False
        return self._row_to_report(row, replaced=replaced)

    def list_reports(
        self,
        *,
        gallery_id: str | None = None,
        month: str | None = None,
        order_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if gallery_id is not None:
            clauses.append("gallery_id = ?")
            params.append(gallery_id)
        if month is not None:
            clauses.append("month = ?")
            params.append(month)
        if order_id is not None:
            clauses.append("order_id = ?")
            params.append(order_id)
        sql = "SELECT * FROM exhibition_reports"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_report(row) for row in rows]

    def delete_exhibition_report(
        self, *, gallery_id: str, month: str, order_id: str
    ) -> bool:
        """撤回一份实展登记（整份删除）；返回是否删除到记录。"""
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM exhibition_reports
                WHERE gallery_id = ? AND month = ? AND order_id = ?
                """,
                (gallery_id, month, order_id),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_report(row, *, replaced: bool = False) -> dict[str, Any]:
        return {
            "id": row["id"],
            "gallery_id": row["gallery_id"],
            "month": row["month"],
            "order_id": row["order_id"],
            "items": json.loads(row["items_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "replaced": replaced,
        }

    def _load_report_objects(
        self, conn, gallery_id: str, month: str
    ) -> list[ExhibitionReport]:
        rows = conn.execute(
            """
            SELECT order_id, items_json FROM exhibition_reports
            WHERE gallery_id = ? AND month = ? ORDER BY id
            """,
            (gallery_id, month),
        ).fetchall()
        reports: list[ExhibitionReport] = []
        for row in rows:
            items: list[ReportItem] = []
            for raw_item in json.loads(row["items_json"]):
                segments = tuple(
                    (
                        date.fromisoformat(seg["start_date"]),
                        date.fromisoformat(seg["end_date"]),
                    )
                    for seg in raw_item["segments"]
                )
                items.append(
                    ReportItem(image_id=raw_item["image_id"], segments=segments)
                )
            reports.append(
                ExhibitionReport(
                    gallery_id=gallery_id,
                    month=month,
                    order_id=row["order_id"],
                    items=tuple(items),
                )
            )
        return reports

    # ------------------------------------------------------------------
    # 月度结算：账单（原账 / 差额单 / 冲账单 / 重开单）
    # ------------------------------------------------------------------
    @staticmethod
    def _generate_bill_id(conn) -> str:
        stamp = date.today().strftime("%Y%m%d")
        for _ in range(5):
            candidate = f"BILL-{stamp}-{secrets.token_hex(3).upper()}"
            exists = conn.execute(
                "SELECT 1 FROM settlement_bills WHERE bill_id = ?",
                (candidate,),
            ).fetchone()
            if not exists:
                return candidate
        raise RuntimeError("账单号生成冲突，请重试")

    @staticmethod
    def _bill_row_to_dict(row) -> dict[str, Any]:
        snapshot = json.loads(row["snapshot_json"])
        return {
            "bill_id": row["bill_id"],
            "chain_id": row["chain_id"],
            "gallery_id": row["gallery_id"],
            "month": row["month"],
            "seq": row["seq"],
            "kind": row["kind"],
            "state_hash": row["state_hash"],
            "unit_price_fen": row["unit_price_fen"],
            "total_amount_fen": row["total_amount_fen"],
            "lines": json.loads(row["lines_json"]),
            "cells": snapshot.get("allocation", {}).get("cells", []),
            "snapshot": snapshot,
            "paired_bill_id": row["paired_bill_id"],
            "note": row["note"],
            "created_at": row["created_at"],
        }

    def _insert_bill_lines(self, conn, bill_id: str, lines: list[dict]) -> None:
        for seq_in_bill, line in enumerate(lines):
            conn.execute(
                """
                INSERT INTO settlement_bill_lines
                    (bill_id, order_id, amount_fen, seq_in_bill)
                VALUES (?, ?, ?, ?)
                """,
                (bill_id, line["order_id"], int(line["amount_fen"]), seq_in_bill),
            )

    def _insert_bill(
        self,
        conn,
        *,
        bill_id: str,
        chain_id: str,
        gallery_id: str,
        month: str,
        seq: int,
        kind: str,
        state_hash: str,
        unit_price_fen: int,
        lines: list[dict[str, Any]],
        snapshot: dict[str, Any],
        paired_bill_id: str | None = None,
        note: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        now = now or _utc_now_iso()
        total = sum(int(line["amount_fen"]) for line in lines)
        conn.execute(
            """
            INSERT INTO settlement_bills (
                bill_id, chain_id, gallery_id, month, seq, kind, state_hash,
                unit_price_fen, total_amount_fen, lines_json, snapshot_json,
                paired_bill_id, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bill_id,
                chain_id,
                gallery_id,
                month,
                seq,
                kind,
                state_hash,
                unit_price_fen,
                total,
                json.dumps(lines, ensure_ascii=False),
                json.dumps(snapshot, ensure_ascii=False),
                paired_bill_id,
                note,
                now,
            ),
        )
        self._insert_bill_lines(conn, bill_id, lines)
        row = conn.execute(
            "SELECT * FROM settlement_bills WHERE bill_id = ?", (bill_id,)
        ).fetchone()
        return self._bill_row_to_dict(row)

    @staticmethod
    def _posted_by_order(
        conn, gallery_id: str, month: str
    ) -> dict[str, int]:
        rows = conn.execute(
            """
            SELECT l.order_id AS order_id,
                   COALESCE(SUM(l.amount_fen), 0) AS posted
            FROM settlement_bill_lines l
            JOIN settlement_bills b ON b.bill_id = l.bill_id
            WHERE b.gallery_id = ? AND b.month = ?
            GROUP BY l.order_id
            """,
            (gallery_id, month),
        ).fetchall()
        return {row["order_id"]: int(row["posted"]) for row in rows}

    def _account_summary_conn(
        self, conn, gallery_id: str, month: str
    ) -> dict[str, Any]:
        price_row = conn.execute(
            """
            SELECT unit_price_fen FROM settlement_prices
            WHERE gallery_id = ? AND month = ?
            """,
            (gallery_id, month),
        ).fetchone()
        price = int(price_row["unit_price_fen"]) if price_row else None

        report_count = conn.execute(
            """
            SELECT COUNT(*) AS c FROM exhibition_reports
            WHERE gallery_id = ? AND month = ?
            """,
            (gallery_id, month),
        ).fetchone()["c"]

        reports = self._load_report_objects(conn, gallery_id, month)
        # 未锁价时按 0 仅用于枚举格与单；出账流程中价格必然已解析。
        allocation = allocate_month(
            gallery_id=gallery_id,
            month=month,
            unit_price_fen=price if price is not None else 0,
            reports=reports,
        )
        posted = self._posted_by_order(conn, gallery_id, month)

        order_ids = sorted(set(allocation.totals_by_order) | set(posted))
        orders = [
            {
                "order_id": order_id,
                "target_amount_fen": allocation.totals_by_order.get(order_id, 0),
                "posted_amount_fen": posted.get(order_id, 0),
                "delta_fen": allocation.totals_by_order.get(order_id, 0)
                - posted.get(order_id, 0),
            }
            for order_id in order_ids
        ]
        bill_ids = [
            row["bill_id"]
            for row in conn.execute(
                """
                SELECT bill_id FROM settlement_bills
                WHERE gallery_id = ? AND month = ? ORDER BY seq
                """,
                (gallery_id, month),
            ).fetchall()
        ]
        target_total = sum(allocation.totals_by_order.values())
        posted_total = sum(posted.values())
        return {
            "gallery_id": gallery_id,
            "month": month,
            "unit_price_fen": price,
            "report_count": int(report_count),
            "cell_count": len(allocation.cells),
            "total_charged_fen": allocation.total_charged_fen,
            "target_total_fen": target_total,
            "posted_total_fen": posted_total,
            "consistent": target_total == posted_total
            and all(item["delta_fen"] == 0 for item in orders),
            "orders": orders,
            "bill_ids": bill_ids,
        }

    def account_summary(self, gallery_id: str, month: str) -> dict[str, Any]:
        with self._connect() as conn:
            return self._account_summary_conn(conn, gallery_id, month)

    def issue_monthly_bill(
        self,
        *,
        gallery_id: str,
        month: str,
        unit_price_fen: int | None,
        mode: str = "difference",
        note: str | None = None,
    ) -> dict[str, Any]:
        """出账（单事务）：解析锁价 -> 重算共摊 -> 幂等判定 -> 落账单行。

        任何异常都会让整个事务回滚，不会留下半笔账。
        """
        with self._write_lock, self._connect() as conn:
            # 1) 单价：首结必填，之后锁定沿用。
            price_row = conn.execute(
                """
                SELECT * FROM settlement_prices
                WHERE gallery_id = ? AND month = ?
                """,
                (gallery_id, month),
            ).fetchone()
            if price_row is None:
                if unit_price_fen is None:
                    raise SettlementError(
                        "该馆本月尚未首结：首次出账必须填写 unit_price_fen"
                        "（该馆本月每张图每天收多少分，整数）",
                        code="UNIT_PRICE_REQUIRED",
                    )
                price = int(unit_price_fen)
            else:
                price = int(price_row["unit_price_fen"])
                if (
                    unit_price_fen is not None
                    and int(unit_price_fen) != price
                ):
                    raise SettlementError(
                        f"该馆本月单价已按首结锁定为 {price} 分/图/天，"
                        f"后续更正照此价（本次传入 {unit_price_fen}）",
                        code="PRICE_LOCKED",
                    )

            # 2) 按当前全部实展登记重算共摊。
            reports = self._load_report_objects(conn, gallery_id, month)
            allocation = allocate_month(
                gallery_id=gallery_id,
                month=month,
                unit_price_fen=price,
                reports=reports,
            )

            bills = conn.execute(
                """
                SELECT * FROM settlement_bills
                WHERE gallery_id = ? AND month = ? ORDER BY seq
                """,
                (gallery_id, month),
            ).fetchall()
            last_row = bills[-1] if bills else None

            # 3) 实展（到天在场状态）与价均未变 -> 重复出账返回上次结果。
            if (
                last_row is not None
                and last_row["state_hash"] == allocation.state_hash
            ):
                last_bill = self._bill_row_to_dict(last_row)
                reversal_bill = None
                if (
                    last_bill["kind"] == "reissue"
                    and last_bill["paired_bill_id"]
                ):
                    paired = conn.execute(
                        "SELECT * FROM settlement_bills WHERE bill_id = ?",
                        (last_bill["paired_bill_id"],),
                    ).fetchone()
                    if paired is not None:
                        reversal_bill = self._bill_row_to_dict(paired)
                return {
                    "replayed": True,
                    "action": "replayed",
                    "bill": last_bill,
                    "reversal_bill": reversal_bill,
                    "account": self._account_summary_conn(
                        conn, gallery_id, month
                    ),
                }

            now = _utc_now_iso()

            # 4a) 首结 -> 原账（全额逐单入账），同时写入锁价。
            if not bills:
                bill_id = self._generate_bill_id(conn)
                lines = [
                    {"order_id": order_id, "amount_fen": amount}
                    for order_id, amount in allocation.totals_by_order.items()
                ]
                snapshot = {
                    "type": "original",
                    "allocation": allocation_to_dict(allocation),
                    "posted_before": {},
                }
                bill = self._insert_bill(
                    conn,
                    bill_id=bill_id,
                    chain_id=bill_id,
                    gallery_id=gallery_id,
                    month=month,
                    seq=1,
                    kind="original",
                    state_hash=allocation.state_hash,
                    unit_price_fen=price,
                    lines=lines,
                    snapshot=snapshot,
                    note=note,
                    now=now,
                )
                conn.execute(
                    """
                    INSERT INTO settlement_prices
                        (gallery_id, month, unit_price_fen, first_bill_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (gallery_id, month, price, bill_id, now),
                )
                return {
                    "replayed": False,
                    "action": "issued_original",
                    "bill": bill,
                    "reversal_bill": None,
                    "account": self._account_summary_conn(
                        conn, gallery_id, month
                    ),
                }

            chain_id = bills[0]["chain_id"]
            next_seq = int(bills[-1]["seq"]) + 1
            posted = self._posted_by_order(conn, gallery_id, month)

            # 4b) 差额单：每单补 target - posted（带符号，可为负）。
            if mode == "difference":
                deltas = compute_deltas(posted, allocation.totals_by_order)
                lines = [
                    {"order_id": order_id, "amount_fen": delta}
                    for order_id, delta in deltas.items()
                    if delta != 0
                ]
                snapshot = {
                    "type": "difference",
                    "allocation": allocation_to_dict(allocation),
                    "posted_before": posted,
                    "delta": deltas,
                }
                bill = self._insert_bill(
                    conn,
                    bill_id=self._generate_bill_id(conn),
                    chain_id=chain_id,
                    gallery_id=gallery_id,
                    month=month,
                    seq=next_seq,
                    kind="difference",
                    state_hash=allocation.state_hash,
                    unit_price_fen=price,
                    lines=lines,
                    snapshot=snapshot,
                    note=note,
                    now=now,
                )
                return {
                    "replayed": False,
                    "action": "issued_difference",
                    "bill": bill,
                    "reversal_bill": None,
                    "account": self._account_summary_conn(
                        conn, gallery_id, month
                    ),
                }

            # 4c) 冲账重开：同事务先红冲本月全部已结余额，再按更正后
            #     实展全额重开；两张账单互相配对。
            reversal_lines = [
                {"order_id": order_id, "amount_fen": -amount}
                for order_id, amount in sorted(posted.items())
                if amount != 0
            ]
            reversal_id = self._generate_bill_id(conn)
            reissue_id = self._generate_bill_id(conn)
            reversal = self._insert_bill(
                conn,
                bill_id=reversal_id,
                chain_id=chain_id,
                gallery_id=gallery_id,
                month=month,
                seq=next_seq,
                kind="reversal",
                state_hash=allocation.state_hash,
                unit_price_fen=price,
                lines=reversal_lines,
                snapshot={"type": "reversal", "posted_before": posted},
                paired_bill_id=reissue_id,
                note=note,
                now=now,
            )
            reissue_lines = [
                {"order_id": order_id, "amount_fen": amount}
                for order_id, amount in allocation.totals_by_order.items()
            ]
            reissue = self._insert_bill(
                conn,
                bill_id=reissue_id,
                chain_id=chain_id,
                gallery_id=gallery_id,
                month=month,
                seq=next_seq + 1,
                kind="reissue",
                state_hash=allocation.state_hash,
                unit_price_fen=price,
                lines=reissue_lines,
                snapshot={
                    "type": "reissue",
                    "allocation": allocation_to_dict(allocation),
                    "reverses_through_seq": int(bills[-1]["seq"]),
                },
                paired_bill_id=reversal_id,
                note=note,
                now=now,
            )
            return {
                "replayed": False,
                "action": "issued_reissue",
                "bill": reissue,
                "reversal_bill": reversal,
                "account": self._account_summary_conn(
                    conn, gallery_id, month
                ),
            }

    # ------------------------------------------------------------------
    # 账单 / 账链 / 核准单累计入账查询
    # ------------------------------------------------------------------
    def get_bill(self, bill_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM settlement_bills WHERE bill_id = ?",
                (bill_id,),
            ).fetchone()
        return self._bill_row_to_dict(row) if row else None

    def list_bills(
        self,
        *,
        gallery_id: str | None = None,
        month: str | None = None,
        order_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT b.* FROM settlement_bills b"
        clauses: list[str] = []
        params: list[Any] = []
        if order_id is not None:
            sql += (
                " JOIN settlement_bill_lines l"
                " ON l.bill_id = b.bill_id AND l.order_id = ?"
            )
            params.append(order_id)
        if gallery_id is not None:
            clauses.append("b.gallery_id = ?")
            params.append(gallery_id)
        if month is not None:
            clauses.append("b.month = ?")
            params.append(month)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY b.gallery_id, b.month, b.seq"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._bill_row_to_dict(row) for row in rows]

    def list_account_bills(
        self, gallery_id: str, month: str
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM settlement_bills
                WHERE gallery_id = ? AND month = ? ORDER BY seq
                """,
                (gallery_id, month),
            ).fetchall()
        return [self._bill_row_to_dict(row) for row in rows]

    def order_ledger(self, order_id: str) -> dict[str, Any]:
        """汇总一个核准单跨馆、跨月的全部账单行与当前应摊。"""
        with self._connect() as conn:
            entry_rows = conn.execute(
                """
                SELECT b.bill_id AS bill_id, b.gallery_id AS gallery_id,
                       b.month AS month, b.kind AS kind,
                       l.amount_fen AS amount_fen, b.created_at AS created_at
                FROM settlement_bill_lines l
                JOIN settlement_bills b ON b.bill_id = l.bill_id
                WHERE l.order_id = ?
                ORDER BY b.created_at, b.seq, l.id
                """,
                (order_id,),
            ).fetchall()
            entries = [dict(row) for row in entry_rows]
            posted_total = sum(int(entry["amount_fen"]) for entry in entries)

            account_rows = conn.execute(
                """
                SELECT DISTINCT gallery_id, month
                FROM exhibition_reports
                WHERE order_id = ?
                ORDER BY gallery_id, month
                """,
                (order_id,),
            ).fetchall()

            allocations: list[dict[str, Any]] = []
            current_total = 0
            all_priced = True
            for account_row in account_rows:
                gallery_id = account_row["gallery_id"]
                month = account_row["month"]
                price_row = conn.execute(
                    """
                    SELECT unit_price_fen FROM settlement_prices
                    WHERE gallery_id = ? AND month = ?
                    """,
                    (gallery_id, month),
                ).fetchone()
                price = int(price_row["unit_price_fen"]) if price_row else None
                reports = self._load_report_objects(conn, gallery_id, month)
                allocation = allocate_month(
                    gallery_id=gallery_id,
                    month=month,
                    unit_price_fen=price if price is not None else 0,
                    reports=reports,
                )
                amount = allocation.totals_by_order.get(order_id, 0)
                if price is None:
                    all_priced = False
                    amount_out: int | None = None
                else:
                    current_total += amount
                    amount_out = amount
                allocations.append(
                    {
                        "gallery_id": gallery_id,
                        "month": month,
                        "unit_price_fen": price,
                        "amount_fen": amount_out,
                        "cell_count": len(allocation.cells),
                    }
                )

        current_allocation = current_total if all_priced else None
        consistent = all_priced and posted_total == current_total
        return {
            "order_id": order_id,
            "current_allocation_fen": current_allocation,
            "posted_total_fen": posted_total,
            "consistent": consistent,
            "entries": entries,
            "allocations": allocations,
        }
