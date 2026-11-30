"""复核与发布接口测试。"""

from __future__ import annotations


def _insert(client, request_id, base, pos, source, start, end):
    return client.post(
        "/api/edits/insert",
        json={
            "request_id": request_id,
            "base_version": base,
            "at_position": pos,
            "source_id": source,
            "start": start,
            "end": end,
        },
    )


def test_review_valid_through_prefix_edits(seeded):
    # 在 v1 上确认整段 A[0,100)
    r = seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    assert r.status_code == 200, r.text
    assert r.json()["valid_on_current"] is True

    # 区段之前插入 7 个采样：确认仍有效，只是窗口整体平移
    _insert(seeded, "pre", 1, 0, "P", 0, 7)
    status = seeded.get("/api/reviews/1/status").json()
    assert status["valid_on_current"] is True
    assert status["coverage_windows"] == [[7, 107]]


def test_review_invalidated_by_insertion_inside_and_restored(seeded):
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 10, "range_end": 90},
    )
    # 在确认范围内部的 50 缝插入 30 个采样 -> 被隔开，失效
    _insert(seeded, "middle", 1, 50, "M", 0, 30)
    status = seeded.get("/api/reviews/1/status").json()
    assert status["valid_on_current"] is False

    # 删掉隔开物 M（v2 坐标 50-80 只命中 M）-> 原实例恢复连续，确认重新有效
    r = seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-m", "base_version": 2, "range_start": 50, "range_end": 80},
    )
    assert r.status_code == 200
    status = seeded.get("/api/reviews/1/status").json()
    assert status["valid_on_current"] is True
    assert status["coverage_windows"] == [[10, 90]]


def test_review_invalidated_by_missing_samples(seeded):
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 10, "range_end": 90},
    )
    seeded.post(
        "/api/edits/delete",
        json={"request_id": "hole", "base_version": 1, "range_start": 40, "range_end": 45},
    )
    status = seeded.get("/api/reviews/1/status").json()
    assert status["valid_on_current"] is False
    assert any("缺样" in reason for reason in status["invalid_reasons"])


def test_review_invalidated_by_reinsert_same_source(seeded):
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    # 删掉 A 再插入相同音源编号、相同采样区间 -> 新实例，旧确认不能沿用
    seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-a", "base_version": 1, "range_start": 0, "range_end": 100},
    )
    _insert(seeded, "reinsert-a", 2, 0, "A", 0, 100)
    status = seeded.get("/api/reviews/1/status").json()
    assert status["valid_on_current"] is False


def test_coverage_and_publish_gate(seeded):
    # 只确认前 60 个采样
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 60},
    )
    cov = seeded.get("/api/coverage").json()
    assert cov["fully_covered"] is False
    assert cov["missing"] == [[60, 100]]

    # 未全覆盖禁止发布
    r = seeded.post("/api/publications")
    assert r.status_code == 409
    assert r.json()["detail"]["missing"] == [[60, 100]]

    # 补确认后 40 个采样
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 60, "range_end": 100},
    )
    cov = seeded.get("/api/coverage").json()
    assert cov["fully_covered"] is True
    assert cov["missing"] == []

    r = seeded.post("/api/publications")
    assert r.status_code == 200, r.text
    pub = r.json()
    assert pub["version"] == 1
    assert sorted(pub["evidence"]["valid_review_ids"]) == [1, 2]
    assert pub["snapshot"]["total_samples"] == 100


def test_publication_snapshot_immutable(seeded):
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    pub = seeded.post("/api/publications").json()
    pub_id = pub["publication_id"]

    # 发布后改稿：当前稿变了，旧发布快照不变
    _insert(seeded, "after-pub", 1, 0, "Z", 0, 25)
    assert seeded.get("/api/draft").json()["total_samples"] == 125
    old = seeded.get(f"/api/publications/{pub_id}").json()
    assert old["snapshot"]["total_samples"] == 100
    assert old["version"] == 1

    listed = seeded.get("/api/publications").json()
    assert len(listed) == 1


def test_publish_blocked_after_edit_invalidates_coverage(seeded):
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    assert seeded.get("/api/coverage").json()["fully_covered"] is True
    # 改稿插入新内容，原确认被隔开而失效
    _insert(seeded, "split", 1, 50, "M", 0, 10)
    cov = seeded.get("/api/coverage").json()
    assert cov["fully_covered"] is False
    assert seeded.post("/api/publications").status_code == 409


def test_review_on_old_version_after_edits(seeded):
    _insert(seeded, "middle", 1, 50, "M", 0, 10)  # v2: 110 采样
    # 复核员仍可对旧版本 v1 做确认
    r = seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    assert r.status_code == 200
    # 当前稿上该确认被 M 隔开 -> 失效
    assert r.json()["valid_on_current"] is False
    # 删掉 M 后恢复
    seeded.post(
        "/api/edits/delete",
        json={"request_id": "del-m", "base_version": 2, "range_start": 50, "range_end": 60},
    )
    assert seeded.get("/api/reviews/1/status").json()["valid_on_current"] is True
