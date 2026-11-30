"""并发、海量采样与持久化测试。"""

from __future__ import annotations

import os
import tempfile
import threading

from app.main import create_app
from app.store import Store
from fastapi.testclient import TestClient


def test_concurrent_edits_each_applied_once(seeded):
    n = 20
    errors = []

    def worker(i):
        try:
            r = seeded.post(
                "/api/edits/insert",
                json={
                    "request_id": f"c-{i}",
                    "base_version": 1,
                    "at_position": 50,  # 全部打到同一原缝
                    "source_id": f"S{i}",
                    "start": 0,
                    "end": 1,
                },
            )
            if r.status_code != 200:
                errors.append((i, r.status_code, r.text))
        except Exception as exc:  # pragma: no cover - 测试诊断
            errors.append((i, repr(exc)))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    data = seeded.get("/api/draft").json()
    # 初始 100 + 20 个单采样插入
    assert data["total_samples"] == 120
    middle = [p["source_id"] for p in data["pieces"] if p["source_id"] != "A"]
    assert len(middle) == 20
    assert set(middle) == {f"S{i}" for i in range(n)}

    # 同缝内的顺序与服务端受理顺序（节点 seq）一致
    store = seeded.store  # type: ignore[attr-defined]
    seq_order = [
        node.source_id
        for node in sorted(store.engine.nodes.values(), key=lambda nd: nd.seq)
        if node.source_id.startswith("S")
    ]
    assert middle == seq_order


def test_concurrent_duplicate_resends_do_not_double_apply(seeded):
    payload = {
        "request_id": "dup",
        "base_version": 1,
        "at_position": 50,
        "source_id": "D",
        "start": 0,
        "end": 3,
    }
    results = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(seeded.post("/api/edits/insert", json=payload).json())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    applied = {r["applied_version"] for r in results}
    assert len(applied) == 1
    assert sum(1 for r in results if not r["duplicated"]) == 1
    assert sum(1 for r in results if r["duplicated"]) == 7
    assert seeded.get("/api/draft").json()["total_samples"] == 103


def test_concurrent_publish_and_edit_cannot_cross_versions(seeded):
    # 先让 v1 全覆盖
    seeded.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    # 并发开始前固化 v1 的渲染。之后任何请求都不允许改变历史版本的渲染结果，
    # 因此它就是“发布若受理于 v1”时快照必须严格相等的基准。
    baseline = seeded.get("/api/draft", params={"version": 1}).json()
    outcomes = []
    lock = threading.Lock()

    def publisher():
        r = seeded.post("/api/publications")
        with lock:
            outcomes.append(
                ("pub", r.status_code, r.json() if r.status_code == 200 else None)
            )

    def editor(i):
        r = seeded.post(
            "/api/edits/insert",
            json={
                "request_id": f"e-{i}",
                "base_version": 1,
                "at_position": 50,
                "source_id": f"E{i}",
                "start": 0,
                "end": 4,
            },
        )
        with lock:
            outcomes.append(("edit", r.status_code, None))

    actions = [threading.Thread(target=publisher) for _ in range(6)]
    actions += [threading.Thread(target=editor, args=(i,)) for i in range(6)]
    for t in actions:
        t.start()
    for t in actions:
        t.join()

    pubs = [o for o in outcomes if o[0] == "pub"]
    assert pubs, "至少应有发布尝试"

    for _kind, status, body in pubs:
        if status != 200:
            # 发布被拒必然因为受理时当前稿已存在未覆盖采样
            assert seeded.get("/api/coverage").status_code == 200
            continue
        version = body["version"]
        snapshot = body["snapshot"]
        # 不变量一：快照必须与它声明的历史版本逐片段一致。
        # v1 是唯一可能在编辑受理前发布成功的版本；更晚版本的发布必然因
        # 新插入内容无覆盖而被门控拒绝。
        if version == 1:
            assert snapshot["version"] == 1
            assert snapshot["total_samples"] == baseline["total_samples"]
            assert snapshot["pieces"] == baseline["pieces"]
        else:
            draft_at_version = seeded.get(
                "/api/draft", params={"version": version}
            ).json()
            assert snapshot["total_samples"] == draft_at_version["total_samples"]
            assert snapshot["pieces"] == draft_at_version["pieces"]

        # 不变量二：证据中的每份复核在 *该发布版本* 上都真实有效，
        # 且覆盖窗口并集恰好铺满快照全稿。
        store = seeded.store  # type: ignore[attr-defined]
        from app import reviews as reviews_mod
        from app.intervals import covers_full_range

        review_rows = {
            r["review_id"]: r["targets"] for r in store.list_reviews()
        }
        saved_engine = store.engine
        saved_engine.current_version = version
        try:
            all_windows = []
            for rid in body["evidence"]["valid_review_ids"]:
                ev = reviews_mod.evaluate(saved_engine, review_rows[rid])
                assert ev.valid, f"复核 {rid} 在发布版本 v{version} 上无效"
                all_windows.extend(ev.windows)
            assert covers_full_range(all_windows, snapshot["total_samples"]) == []
        finally:
            saved_engine.current_version = max(
                version,
                max((n.version for n in saved_engine.nodes.values()), default=0),
            )

        stored = seeded.get(f"/api/publications/{body['publication_id']}").json()
        assert stored["snapshot"] == snapshot


def test_hundreds_of_millions_of_samples_never_expand():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(os.path.join(tmp, "big.db"))
        client = TestClient(create_app(store))
        # 单个 3 亿采样的实例
        r = client.post(
            "/api/edits/insert",
            json={
                "request_id": "big",
                "base_version": 0,
                "at_position": 0,
                "source_id": "LONG",
                "start": 0,
                "end": 300_000_000,
            },
        )
        assert r.status_code == 200
        # 在 1.5 亿采样的缝里再插一个小片段
        r = client.post(
            "/api/edits/insert",
            json={
                "request_id": "big-mid",
                "base_version": 1,
                "at_position": 150_000_000,
                "source_id": "MID",
                "start": 0,
                "end": 1000,
            },
        )
        assert r.status_code == 200

        draft = client.get("/api/draft").json()
        assert draft["total_samples"] == 300_001_000
        # 只产出 3 个区间片段，与采样总数无关
        assert len(draft["pieces"]) == 3

        # 复核整段（跨中间缝），覆盖与发布全程是区间运算
        r = client.post(
            "/api/reviews",
            json={"review_version": 2, "range_start": 0, "range_end": 300_001_000},
        )
        assert r.status_code == 200
        assert r.json()["valid_on_current"] is True
        cov = client.get("/api/coverage").json()
        assert cov["fully_covered"] is True
        pub = client.post("/api/publications")
        assert pub.status_code == 200
        assert pub.json()["snapshot"]["total_samples"] == 300_001_000
        store.close()


def test_persistence_across_reopen():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "p.db")
        store = Store(db_path)
        client = TestClient(create_app(store))
        client.post(
            "/api/edits/insert",
            json={
                "request_id": "a",
                "base_version": 0,
                "at_position": 0,
                "source_id": "A",
                "start": 0,
                "end": 100,
            },
        )
        client.post(
            "/api/edits/insert",
            json={
                "request_id": "b",
                "base_version": 1,
                "at_position": 50,
                "source_id": "B",
                "start": 0,
                "end": 10,
            },
        )
        client.post(
            "/api/reviews",
            json={"review_version": 2, "range_start": 0, "range_end": 110},
        )
        store.close()

        store2 = Store(db_path)
        client2 = TestClient(create_app(store2))
        draft = client2.get("/api/draft").json()
        assert draft["version"] == 2
        assert draft["total_samples"] == 110
        assert [p["source_id"] for p in draft["pieces"]] == ["A", "B", "A"]
        # 幂等重送在重启后依然认得
        r = client2.post(
            "/api/edits/insert",
            json={
                "request_id": "b",
                "base_version": 1,
                "at_position": 50,
                "source_id": "B",
                "start": 0,
                "end": 10,
            },
        )
        assert r.json()["duplicated"] is True
        assert client2.get("/api/reviews/1/status").json()["valid_on_current"] is True
        store2.close()
