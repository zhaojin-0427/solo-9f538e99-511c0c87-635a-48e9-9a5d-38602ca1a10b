"""pytest 夹具：每个用例一个临时 SQLite 库的 FastAPI TestClient。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test_approvals.db"
    monkeypatch.setenv("APP_DB_PATH", str(db_path))

    # 延迟导入，确保 lifespan 读到夹具设置的 APP_DB_PATH。
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
