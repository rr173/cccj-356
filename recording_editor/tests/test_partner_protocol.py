"""模拟合作方渠道的协议测试。

覆盖：初始编号 0 空目录、更大编号原子接受、同编号同内容可重复接受、
旧编号拒绝、同编号不同内容拒绝、成功响应返回渠道保存编号、
条目规范化（顺序无关）以及“渠道重启”持久化语义。
"""

from __future__ import annotations

import os
import tempfile

import pytest
from starlette.testclient import TestClient

from app.partner import MemoryPartnerStore, SqlitePartnerStore, create_partner_app


@pytest.fixture()
def partner():
    store = MemoryPartnerStore()
    with TestClient(create_partner_app(store)) as c:
        yield c, store


def _entry(program_id, revision_no, publication_id):
    return {
        "program_id": program_id,
        "revision_no": revision_no,
        "publication_id": publication_id,
    }


def test_new_partner_starts_at_zero_empty(partner):
    client, _ = partner
    r = client.get("/catalog")
    assert r.status_code == 200
    assert r.json() == {"number": 0, "entries": []}


def test_accepts_greater_number_and_returns_saved_number(partner):
    client, _ = partner
    r = client.put("/catalog", json={"number": 1, "entries": [_entry(7, 1, 11)]})
    assert r.status_code == 200
    body = r.json()
    assert body["number"] == 1
    assert body["duplicated"] is False

    r = client.get("/catalog")
    assert r.json() == {"number": 1, "entries": [_entry(7, 1, 11)]}


def test_same_number_same_content_is_idempotent(partner):
    client, _ = partner
    payload = {"number": 3, "entries": [_entry(1, 1, 1), _entry(2, 2, 5)]}
    first = client.put("/catalog", json=payload)
    assert first.status_code == 200
    # 条目顺序不同但内容相同：规范化后仍视为同内容
    swapped = {
        "number": 3,
        "entries": list(reversed(payload["entries"])),
    }
    second = client.put("/catalog", json=swapped)
    assert second.status_code == 200
    assert second.json() == {"number": 3, "duplicated": True}
    assert client.get("/catalog").json()["number"] == 3


def test_stale_number_is_rejected(partner):
    client, _ = partner
    client.put("/catalog", json={"number": 5, "entries": []})
    r = client.put("/catalog", json={"number": 4, "entries": []})
    assert r.status_code == 409
    assert r.json()["saved_number"] == 5
    # 拒绝不改变已保存目录
    assert client.get("/catalog").json()["number"] == 5


def test_same_number_different_content_is_rejected(partner):
    client, _ = partner
    client.put("/catalog", json={"number": 2, "entries": [_entry(1, 1, 1)]})
    r = client.put("/catalog", json={"number": 2, "entries": [_entry(1, 2, 2)]})
    assert r.status_code == 409
    # 原内容保持不变
    assert client.get("/catalog").json() == {
        "number": 2,
        "entries": [_entry(1, 1, 1)],
    }


def test_replace_is_whole_catalog_not_merge(partner):
    client, _ = partner
    client.put("/catalog", json={"number": 1, "entries": [_entry(1, 1, 1),
                                                          _entry(2, 1, 2)]})
    client.put("/catalog", json={"number": 2, "entries": [_entry(2, 1, 2)]})
    body = client.get("/catalog").json()
    assert body["number"] == 2
    assert body["entries"] == [_entry(2, 1, 2)]


def test_malformed_entry_returns_400(partner):
    client, _ = partner
    r = client.put("/catalog", json={"number": 1, "entries": [{"program_id": 1}]})
    assert r.status_code == 400


def test_reset_returns_to_zero_empty(partner):
    client, _ = partner
    client.put("/catalog", json={"number": 9, "entries": [_entry(1, 1, 1)]})
    r = client.post("/test-control/reset")
    assert r.status_code == 200
    assert client.get("/catalog").json() == {"number": 0, "entries": []}
    # 重置后编号 1 可以再次被接受（模拟一个全新的渠道存储）
    r = client.put("/catalog", json={"number": 1, "entries": [_entry(1, 1, 1)]})
    assert r.status_code == 200


def test_sqlite_partner_survives_reconstruction():
    """渠道进程重启：同一 SQLite 文件重建后编号与内容仍在。"""
    tmp = tempfile.TemporaryDirectory()
    db = os.path.join(tmp.name, "partner.db")
    store = SqlitePartnerStore(db)
    app = create_partner_app(store)
    with TestClient(app) as c:
        c.put("/catalog", json={"number": 4, "entries": [_entry(3, 2, 8)]})

    store2 = SqlitePartnerStore(db)
    app2 = create_partner_app(store2)
    with TestClient(app2) as c:
        assert c.get("/catalog").json() == {
            "number": 4,
            "entries": [_entry(3, 2, 8)],
        }
        # 旧编号仍被拒绝
        assert c.put("/catalog", json={"number": 3, "entries": []}).status_code == 409
    tmp.cleanup()
