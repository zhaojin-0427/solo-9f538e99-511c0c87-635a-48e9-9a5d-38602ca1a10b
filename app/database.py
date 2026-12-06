"""SQLite 存储层：许可登记与核准单（含入账时的许可快照）。"""
from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .models import LicenseRecord

DEFAULT_DB_PATH = Path(os.environ.get("APP_DB_PATH", "/data/approvals.db"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class NoScheduleError(Exception):
    """按当前有效许可排不出可用展期。"""


class NotFoundError(Exception):
    """资源不存在。"""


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
