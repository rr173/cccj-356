"""接口级测试夹具：每个测试用独立临时数据库。"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402


@pytest.fixture()
def client():
    tmp = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmp.name, "test.db")
    store = Store(db_path)
    app = create_app(store)
    with TestClient(app) as c:
        c.store = store  # type: ignore[attr-defined]
        c.tmp = tmp  # type: ignore[attr-defined]
        yield c
    store.close()
    tmp.cleanup()


@pytest.fixture()
def seeded(client):
    """初始稿件 v1：音源 A 的 [0,100)，共 100 采样。"""
    r = client.post(
        "/api/edits/insert",
        json={
            "request_id": "init-A",
            "base_version": 0,
            "at_position": 0,
            "source_id": "A",
            "start": 0,
            "end": 100,
        },
    )
    assert r.status_code == 200, r.text
    return client
