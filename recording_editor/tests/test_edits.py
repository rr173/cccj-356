"""合稿接口测试：幂等、旧版请求、同缝顺序、历史版本。"""

from __future__ import annotations


def test_initial_draft(seeded):
    r = seeded.get("/api/draft")
    assert r.status_code == 200
    data = r.json()
    assert data["version"] == 1
    assert data["total_samples"] == 100
    assert data["pieces"][0]["source_id"] == "A"
    assert data["pieces"][0]["draft_start"] == 0
    assert data["pieces"][0]["draft_end"] == 100


def test_insert_splits_and_uses_stable_seam(seeded):
    # 在 v1 的 50 缝插入 B[0,30)
    r = seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "ins-b",
            "base_version": 1,
            "at_position": 50,
            "source_id": "B",
            "start": 0,
            "end": 30,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["applied_version"] == 2

    data = seeded.get("/api/draft").json()
    order = [(p["source_id"], p["source_start"], p["source_end"]) for p in data["pieces"]]
    assert order == [("A", 0, 50), ("B", 0, 30), ("A", 50, 100)]
    assert data["total_samples"] == 130

    # 同一原缝再插入 C：v2 上该缝坐标仍是 50
    r = seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "ins-c",
            "base_version": 2,
            "at_position": 50,
            "source_id": "C",
            "start": 0,
            "end": 20,
        },
    )
    assert r.status_code == 200
    data = seeded.get("/api/draft").json()
    order = [p["source_id"] for p in data["pieces"]]
    # 同缝按服务端受理顺序：B 在 C 前
    assert order == ["A", "B", "C", "A"]


def test_same_seam_survives_neighbor_deletion(seeded):
    seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "ins-b",
            "base_version": 1,
            "at_position": 50,
            "source_id": "B",
            "start": 0,
            "end": 30,
        },
    )
    # 删掉 A 的两部分（按各请求所见版本的坐标），B 锚定在 A 的 50 缝上仍应存活
    seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-a1", "base_version": 2, "range_start": 0, "range_end": 50},
    )
    # 第一段删除后稿件缩短为 80，剩余 A 位于 v3 的 [30,80)
    seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-a2", "base_version": 3, "range_start": 30, "range_end": 80},
    )
    data = seeded.get("/api/draft").json()
    assert [(p["source_id"]) for p in data["pieces"]] == ["B"]
    assert data["total_samples"] == 30

    # 旧版本仍可查询
    v1 = seeded.get("/api/draft", params={"version": 1}).json()
    assert v1["total_samples"] == 100
    v2 = seeded.get("/api/draft", params={"version": 2}).json()
    assert v2["total_samples"] == 130


def test_idempotent_resend(seeded):
    payload = {
        "request_id": "ins-b",
        "base_version": 1,
        "at_position": 50,
        "source_id": "B",
        "start": 0,
        "end": 30,
    }
    r1 = seeded.post("/api/edits/insert", json=payload)
    r2 = seeded.post("/api/edits/insert", json=payload)
    assert r1.json()["applied_version"] == r2.json()["applied_version"]
    assert r1.json()["duplicated"] is False
    assert r2.json()["duplicated"] is True
    data = seeded.get("/api/draft").json()
    assert len(data["pieces"]) == 3  # 没有重复插入


def test_same_id_changed_content_rejected(seeded):
    payload = {
        "request_id": "ins-b",
        "base_version": 1,
        "at_position": 50,
        "source_id": "B",
        "start": 0,
        "end": 30,
    }
    assert seeded.post("/api/edits/insert", json=payload).status_code == 200
    changed = dict(payload, end=31)
    r = seeded.post("/api/edits/insert", json=changed)
    assert r.status_code == 409
    # 稿件没有被污染
    assert seeded.get("/api/draft").json()["total_samples"] == 130


def test_delete_idempotent_and_old_version_cannot_touch_new_insert(seeded):
    # v2 在缝 50 插入 B
    seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "ins-b",
            "base_version": 1,
            "at_position": 50,
            "source_id": "B",
            "start": 0,
            "end": 30,
        },
    )
    # 旧版请求：拿着 v1 的坐标删除 [20,80)。
    # v1 上那 60 个采样全是 A 的实例，B 是后来插入的，绝不能被删。
    r = seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-old", "base_version": 1, "range_start": 20, "range_end": 80},
    )
    assert r.status_code == 200
    data = seeded.get("/api/draft").json()
    sources = [p["source_id"] for p in data["pieces"]]
    assert "B" in sources
    # A 只剩 [0,20) 和 [80,100) 共 40 采样，B 完整 30 采样
    assert data["total_samples"] == 70
    a_pieces = [p for p in data["pieces"] if p["source_id"] == "A"]
    assert [(p["source_start"], p["source_end"]) for p in a_pieces] == [(0, 20), (80, 100)]

    # 重送同一删除请求：不重复生效
    r2 = seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-old", "base_version": 1, "range_start": 20, "range_end": 80},
    )
    assert r2.json()["duplicated"] is True
    assert seeded.get("/api/draft").json()["total_samples"] == 70


def test_future_base_version_rejected(seeded):
    r = seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "future",
            "base_version": 99,
            "at_position": 0,
            "source_id": "X",
            "start": 0,
            "end": 5,
        },
    )
    assert r.status_code == 409


def test_invalid_half_open_intervals_rejected(seeded):
    # 领域层半开区间校验（start >= end）由 ValueError -> 400 拒绝
    r = seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "bad",
            "base_version": 1,
            "at_position": 50,
            "source_id": "X",
            "start": 10,
            "end": 10,
        },
    )
    assert r.status_code == 400

    # 纯 schema 约束（负数、缺字段）仍由 pydantic -> 422 拒绝
    r2 = seeded.post(
        "/api/edits/insert",
        json={
            "request_id": "bad2",
            "base_version": 1,
            "at_position": 50,
            "source_id": "X",
            "start": -1,
            "end": 10,
        },
    )
    assert r2.status_code == 422


def test_delete_out_of_range(seeded):
    r = seeded.post(
        "/api/edits/delete",
        json={"request_id": "oob", "base_version": 1, "range_start": 90, "range_end": 130},
    )
    assert r.status_code == 400
