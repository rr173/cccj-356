"""跨版本续播接口测试。

覆盖：节目首版、切版与版号、片段对应关系校验、只继承有对应内容、
离线补报按会话所见版本解释、跨会话并集、上报幂等、待重听语义与跨版传播、
并发、重启后旧会话补报、海量采样不展开。
"""

from __future__ import annotations

import os
import tempfile
import threading

from fastapi.testclient import TestClient

from app.main import create_app
from app.store import Store


# ---------------------------------------------------------------------- #
# 辅助
# ---------------------------------------------------------------------- #
def _insert(client, request_id, base, pos, source, start, end):
    r = client.post(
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
    assert r.status_code == 200, r.text
    return r.json()


def _publish_full(client, version, total):
    r = client.post(
        "/api/reviews",
        json={"review_version": version, "range_start": 0, "range_end": total},
    )
    assert r.status_code == 200, r.text
    pub = client.post("/api/publications")
    assert pub.status_code == 200, pub.text
    return pub.json()


def _create_program(client, publication_id, request_id="prog-1", name="Show"):
    r = client.post(
        "/api/programs",
        json={
            "request_id": request_id,
            "publication_id": publication_id,
            "name": name,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _switch(client, program_id, seen, publication_id, groups, request_id="sw-1"):
    return client.post(
        f"/api/programs/{program_id}/revisions",
        json={
            "request_id": request_id,
            "seen_revision": seen,
            "target_publication_id": publication_id,
            "groups": groups,
        },
    )


def _open(client, program_id, listener):
    r = client.post(
        f"/api/programs/{program_id}/sessions", json={"listener_id": listener}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _report(client, program_id, session_id, report_no, ranges):
    return client.post(
        f"/api/programs/{program_id}/sessions/{session_id}/reports",
        json={"report_no": report_no, "ranges": ranges},
    )


def _state(client, program_id, listener):
    r = client.get(f"/api/programs/{program_id}/listeners/{listener}")
    assert r.status_code == 200, r.text
    return r.json()


def _relisten(client, program_id, request_id, listener, seen, ranges):
    return client.post(
        f"/api/programs/{program_id}/relisten",
        json={
            "request_id": request_id,
            "listener_id": listener,
            "seen_revision": seen,
            "ranges": ranges,
        },
    )


def _scenario_v1_v2(client):
    """构造两个正式发布：

    * pub1（稿件 v1）：A[0,100)，总长 100；
    * pub2（稿件 v2）：A[0,50) + B[0,20) + A[50,100)，总长 120。
    """
    _insert(client, "a", 0, 0, "A", 0, 100)
    pub1 = _publish_full(client, 1, 100)
    _insert(client, "b", 1, 50, "B", 0, 20)
    pub2 = _publish_full(client, 2, 120)
    return pub1, pub2


# ---------------------------------------------------------------------- #
# 节目与切版
# ---------------------------------------------------------------------- #
def test_create_program_from_publication_first_revision(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    program = _create_program(client, pub1["publication_id"])
    assert program["program_id"] == 1
    assert program["current_revision"] == 1
    assert program["publication_id"] == pub1["publication_id"]
    assert program["total_samples"] == 100

    detail = client.get("/api/programs/1").json()
    assert detail["revisions"] == [
        {
            "revision": 1,
            "publication_id": pub1["publication_id"],
            "total_samples": 100,
            "created_at": detail["revisions"][0]["created_at"],
        }
    ]
    assert client.get("/api/programs").json()[0]["name"] == "Show"

    # 不存在的发布不能建节目
    r = client.post(
        "/api/programs",
        json={"request_id": "bad", "publication_id": 9999, "name": "X"},
    )
    assert r.status_code == 404


def test_switch_generates_new_revision_each_time(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])

    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    r = _switch(client, 1, 1, pub2["publication_id"], groups)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["from_revision"] == 1
    assert body["switched_to_revision"] == 2
    assert body["current_revision"] == 2
    assert body["publication_id"] == pub2["publication_id"]
    assert body["total_samples"] == 120

    # 再次切到同一发布也生成新的节目版号
    r2 = _switch(client, 1, 2, pub2["publication_id"], groups, request_id="sw-2")
    assert r2.status_code == 200
    assert r2.json()["switched_to_revision"] == 3

    detail = client.get("/api/programs/1").json()
    assert [rev["revision"] for rev in detail["revisions"]] == [1, 2, 3]


def test_switch_with_stale_seen_revision_rejected(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    assert _switch(client, 1, 1, pub2["publication_id"], groups).status_code == 200
    # 所见版 1 已过期
    stale = _switch(
        client, 1, 1, pub2["publication_id"], groups, request_id="late"
    )
    assert stale.status_code == 409
    assert "过期" in stale.json()["error"]
    # 未来的版号同样拒绝
    future = _switch(
        client, 1, 99, pub2["publication_id"], groups, request_id="future"
    )
    assert future.status_code == 409


def test_switch_idempotent_and_conflict(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    first = _switch(client, 1, 1, pub2["publication_id"], groups, request_id="idem")
    again = _switch(client, 1, 1, pub2["publication_id"], groups, request_id="idem")
    assert again.status_code == 200
    assert again.json()["duplicated"] is True
    assert again.json()["switched_to_revision"] == first.json()["switched_to_revision"]
    # 同号换内容拒绝
    changed = _switch(
        client, 1, 1, pub2["publication_id"],
        [
            {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        ],
        request_id="idem",
    )
    assert changed.status_code == 409
    # 只生成了一次新版本
    assert client.get("/api/programs/1").json()["current_revision"] == 2


def test_correspondence_validation(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])

    def attempt(groups, request_id):
        return _switch(
            client, 1, 1, pub2["publication_id"], groups, request_id=request_id
        )

    # 两段不等长
    r = attempt(
        [{"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 60}],
        "bad-len",
    )
    assert r.status_code == 400
    assert "等长" in r.json()["error"]

    # 旧版内组重叠
    r = attempt(
        [
            {"source_start": 0, "source_end": 60, "target_start": 0, "target_end": 60},
            {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
        ],
        "bad-old",
    )
    assert r.status_code == 400
    assert "重叠" in r.json()["error"]

    # 新版内组重叠
    r = attempt(
        [
            {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
            {"source_start": 50, "source_end": 100, "target_start": 40, "target_end": 90},
        ],
        "bad-new",
    )
    assert r.status_code == 400

    # 超出总长
    r = attempt(
        [{"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 130}],
        "bad-bound",
    )
    assert r.status_code == 400

    # 组顺序调换是合法的
    r = attempt(
        [
            {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
            {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        ],
        "reordered",
    )
    assert r.status_code == 200, r.text
    # 存储规范化后按起点排序
    stored = client.get("/api/programs/1").json()["transitions"][0]["groups"]
    assert stored[0]["source_start"] == 0
    assert stored[1]["source_start"] == 50


# ---------------------------------------------------------------------- #
# 会话、补报、并集、幂等
# ---------------------------------------------------------------------- #
def test_session_bound_to_current_revision(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    session = _open(client, 1, "L1")
    assert session["program_revision"] == 1
    assert session["total_samples"] == 100
    fetched = client.get(f"/api/programs/1/sessions/{session['session_id']}").json()
    assert fetched["program_revision"] == 1


def test_offline_report_interpreted_in_session_version(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    session = _open(client, 1, "L1")

    # 设备离线期间节目切版到 v2
    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    assert _switch(client, 1, 1, pub2["publication_id"], groups).status_code == 200

    # 联网后用原会话补报：上报按会话所见 v1 解释，沿对应关系映射到 v2
    r = _report(client, 1, session["session_id"], "r1", [[0, 100]])
    assert r.status_code == 200, r.text
    assert r.json()["program_revision"] == 1

    state = _state(client, 1, "L1")
    assert state["program_revision"] == 2
    # [0,50) -> [0,50)；[50,100) -> [70,120)，中间 [50,70) 是新内容，未听
    assert state["listened"] == [[0, 50], [70, 120]]
    assert state["earliest_unlistened"] == 50
    assert state["completed"] is False


def test_only_corresponding_content_is_inherited(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    session = _open(client, 1, "L1")
    assert _report(client, 1, session["session_id"], "r1", [[0, 100]]).status_code == 200

    # 只标明前半段对应，后半段没对应 -> 后半段不继承
    r = _switch(
        client, 1, 1, pub2["publication_id"],
        [{"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50}],
    )
    assert r.status_code == 200
    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 50]]
    assert state["earliest_unlistened"] == 50


def test_new_content_unlistened_and_completion(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    old = _open(client, 1, "L1")
    _report(client, 1, old["session_id"], "r1", [[0, 100]])

    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    _switch(client, 1, 1, pub2["publication_id"], groups)

    # 在 v2 开新会话补听未听的新内容
    new = _open(client, 1, "L1")
    assert new["program_revision"] == 2
    _report(client, 1, new["session_id"], "r2", [[50, 70]])
    state = _state(client, 1, "L1")
    # 旧会话映射 [0,50)+[70,120)，新会话补听 [50,70)，整段 120 采样听完
    assert state["listened"] == [[0, 120]]
    assert state["earliest_unlistened"] is None
    assert state["completed"] is True


def test_reports_across_sessions_union(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    s1 = _open(client, 1, "L1")
    s2 = _open(client, 1, "L1")
    _report(client, 1, s1["session_id"], "a", [[0, 40]])
    _report(client, 1, s2["session_id"], "b", [[60, 100]])
    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 40], [60, 100]]
    assert state["earliest_unlistened"] == 40


def test_report_resend_idempotent_and_conflict(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    session = _open(client, 1, "L1")

    first = _report(client, 1, session["session_id"], "r1", [[0, 30]])
    assert first.status_code == 200
    assert first.json()["duplicated"] is False

    again = _report(client, 1, session["session_id"], "r1", [[0, 30]])
    assert again.status_code == 200
    assert again.json()["duplicated"] is True

    changed = _report(client, 1, session["session_id"], "r1", [[0, 50]])
    assert changed.status_code == 409

    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 30]]

    # 上报超出会话所见版本总长
    bad = _report(client, 1, session["session_id"], "r2", [[0, 150]])
    assert bad.status_code == 400


# ---------------------------------------------------------------------- #
# 标记待重听
# ---------------------------------------------------------------------- #
def test_relisten_clears_and_earlier_session_cannot_undo(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    early = _open(client, 1, "L1")
    _report(client, 1, early["session_id"], "r1", [[0, 100]])

    r = _relisten(client, 1, "mark-1", "L1", 1, [[0, 50]])
    assert r.status_code == 200, r.text
    state = _state(client, 1, "L1")
    # 标记区间 [0,50) 的已听立即清除，其余 [50,100) 保留
    assert state["listened"] == [[50, 100]]
    assert state["earliest_unlistened"] == 0
    assert state["pending_relisten"] == [[0, 50]]

    # 标记前开出的会话再补报这段，也不能消掉待重听
    again = _report(client, 1, early["session_id"], "r2", [[0, 50]])
    assert again.status_code == 200
    state = _state(client, 1, "L1")
    assert state["listened"] == [[50, 100]]
    assert state["earliest_unlistened"] == 0

    # 标记之后开启的会话可以重新听完
    later = _open(client, 1, "L1")
    _report(client, 1, later["session_id"], "r3", [[0, 50]])
    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 100]]
    assert state["earliest_unlistened"] is None
    assert state["completed"] is True
    assert state["pending_relisten"] == []


def test_relisten_only_affects_target_listener(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    s1 = _open(client, 1, "L1")
    s2 = _open(client, 1, "L2")
    _report(client, 1, s1["session_id"], "a", [[0, 50]])
    _report(client, 1, s2["session_id"], "b", [[0, 50]])

    assert _relisten(client, 1, "m", "L1", 1, [[0, 50]]).status_code == 200
    assert _state(client, 1, "L1")["listened"] == []
    assert _state(client, 1, "L2")["listened"] == [[0, 50]]
    # 重听记录只属于被指定的听众
    assert _state(client, 1, "L2")["marks"] == []
    assert len(_state(client, 1, "L1")["marks"]) == 1


def test_relisten_requires_current_seen_revision(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    _switch(client, 1, 1, pub2["publication_id"], groups)

    stale = _relisten(client, 1, "m", "L1", 1, [[0, 50]])
    assert stale.status_code == 409
    assert "过期" in stale.json()["error"]

    ok = _relisten(client, 1, "m", "L1", 2, [[0, 50]])
    assert ok.status_code == 200
    assert ok.json()["program_revision"] == 2


def test_relisten_idempotent(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    s1 = _open(client, 1, "L1")
    _report(client, 1, s1["session_id"], "a", [[0, 50]])

    first = _relisten(client, 1, "m", "L1", 1, [[0, 50]])
    again = _relisten(client, 1, "m", "L1", 1, [[0, 50]])
    assert first.status_code == 200
    assert again.status_code == 200
    assert again.json()["duplicated"] is True
    assert len(_state(client, 1, "L1")["marks"]) == 1

    changed = _relisten(client, 1, "m", "L1", 1, [[10, 20]])
    assert changed.status_code == 409


def test_relisten_propagates_through_switch(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    early = _open(client, 1, "L1")
    _report(client, 1, early["session_id"], "a", [[0, 100]])
    # 在 v1 标记重听 [0,50)
    assert _relisten(client, 1, "m", "L1", 1, [[0, 50]]).status_code == 200
    # 切到 v2：对应关系把旧版 [0,50) 换到新版 [70,120)，旧版 [50,100)
    # 换到新版 [0,50)。两段等长，新版内不重叠，可以调换组顺序。
    groups = [
        {"source_start": 0, "source_end": 50, "target_start": 70, "target_end": 120},
        {"source_start": 50, "source_end": 100, "target_start": 0, "target_end": 50},
    ]
    assert _switch(client, 1, 1, pub2["publication_id"], groups).status_code == 200

    state = _state(client, 1, "L1")
    # 旧会话补报 [0,100) 映射为 [70,120)+[0,50)=[0,50)+[70,120)，
    # 但 [70,120) 被待重听标记清掉，只剩 [0,50)
    assert state["listened"] == [[0, 50]]
    assert state["pending_relisten"] == [[70, 120]]
    assert state["earliest_unlistened"] == 50

    # v2 新会话补听被标区间
    later = _open(client, 1, "L1")
    _report(client, 1, later["session_id"], "b", [[70, 120]])
    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 50], [70, 120]]
    assert state["pending_relisten"] == []
    # v2 中间 [50,70) 是新内容，尚未听
    assert state["earliest_unlistened"] == 50
    _report(client, 1, later["session_id"], "c", [[50, 70]])
    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 120]]
    assert state["completed"] is True


def test_switch_after_mark_keeps_pending_for_mapped_only(client):
    pub1, pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    sess = _open(client, 1, "L1")
    _report(client, 1, sess["session_id"], "a", [[0, 100]])
    # 标记整段 [0,100) 待重听
    assert _relisten(client, 1, "m", "L1", 1, [[0, 100]]).status_code == 200
    # 对应关系只标明后半段 [50,100)->[70,120)
    groups = [
        {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
    ]
    _switch(client, 1, 1, pub2["publication_id"], groups)

    state = _state(client, 1, "L1")
    # 已听为空（旧会话只映射到 [70,120) 且被标记覆盖）
    assert state["listened"] == []
    # 标记只随有对应的部分传播到新版
    assert state["pending_relisten"] == [[70, 120]]


def test_multi_hop_mapping_lost_at_any_level(client):
    """v1 -> v2 -> v3 逐级映射；任一版没有对应的内容都不计入当前版。"""
    _insert(client, "a", 0, 0, "A", 0, 100)
    pub1 = _publish_full(client, 1, 100)
    # v2：A[0,40) + B[0,20) + A[40,100)，总长 120
    _insert(client, "b", 1, 40, "B", 0, 20)
    pub2 = _publish_full(client, 2, 120)
    # v3：在前面插 C[0,10)，总长 130
    _insert(client, "c", 2, 0, "C", 0, 10)
    pub3 = _publish_full(client, 3, 130)

    _create_program(client, pub1["publication_id"])
    session = _open(client, 1, "L1")
    _report(client, 1, session["session_id"], "r1", [[0, 100]])

    # v1 -> v2：[0,40)->[0,40)，[40,100)->[60,120)
    assert _switch(
        client, 1, 1, pub2["publication_id"],
        [
            {"source_start": 0, "source_end": 40, "target_start": 0, "target_end": 40},
            {"source_start": 40, "source_end": 100, "target_start": 60, "target_end": 120},
        ],
        request_id="sw1",
    ).status_code == 200

    state = _state(client, 1, "L1")
    assert state["program_revision"] == 2
    assert state["listened"] == [[0, 40], [60, 120]]

    # v2 -> v3：v2 的 [0,120) 整体后移 10；新插的 [0,10) 没有对应
    assert _switch(
        client, 1, 2, pub3["publication_id"],
        [{"source_start": 0, "source_end": 120, "target_start": 10, "target_end": 130}],
        request_id="sw2",
    ).status_code == 200

    state = _state(client, 1, "L1")
    assert state["program_revision"] == 3
    assert state["total_samples"] == 130
    assert state["listened"] == [[10, 50], [70, 130]]
    assert state["earliest_unlistened"] == 0

    # v2 -> v3 即使只保留一部分，旧会话经两次映射后也只保留两次都有对应的内容
    # （此处由第一条切版保证 v1 内容都映射进 v2，第二条把 v2 全量平移）


def test_multi_hop_drops_content_without_correspondence_at_later_level(client):
    _insert(client, "a", 0, 0, "A", 0, 100)
    pub1 = _publish_full(client, 1, 100)
    _insert(client, "b", 1, 100, "B", 0, 50)
    pub2 = _publish_full(client, 2, 150)
    _insert(client, "c", 2, 0, "C", 0, 10)
    pub3 = _publish_full(client, 3, 160)

    _create_program(client, pub1["publication_id"])
    session = _open(client, 1, "L1")
    _report(client, 1, session["session_id"], "r1", [[0, 100]])

    # v1 -> v2：全量平移 0，[0,100)->[0,100)
    assert _switch(
        client, 1, 1, pub2["publication_id"],
        [{"source_start": 0, "source_end": 100, "target_start": 0, "target_end": 100}],
        request_id="sw1",
    ).status_code == 200
    # v2 -> v3：只映射 v2 的 [0,40) 到 [10,50)，其余没有对应
    assert _switch(
        client, 1, 2, pub3["publication_id"],
        [{"source_start": 0, "source_end": 40, "target_start": 10, "target_end": 50}],
        request_id="sw2",
    ).status_code == 200

    state = _state(client, 1, "L1")
    # 旧会话在 v1 听过 [0,100)；经 v1->v2 仍是 [0,100)；经 v2->v3 只剩 [10,50)
    assert state["listened"] == [[10, 50]]
    assert state["earliest_unlistened"] == 0


# ---------------------------------------------------------------------- #
# 并发与重启
# ---------------------------------------------------------------------- #
def test_concurrent_mark_open_and_report_yield_consistent_results(client):
    pub1, _pub2 = _scenario_v1_v2(client)
    _create_program(client, pub1["publication_id"])
    # base 会话在并发开始 *之前* 开启并已听完 [0,50)
    base = _open(client, 1, "L1")
    _report(client, 1, base["session_id"], "a", [[0, 50]])

    errors = []
    barrier = threading.Barrier(9)

    def worker(name, fn):
        try:
            barrier.wait()
            r = fn()
            if r.status_code >= 500:
                errors.append((name, r.status_code, r.text))
        except Exception as exc:  # pragma: no cover - 诊断
            errors.append((name, repr(exc)))

    def opener():
        return client.post(
            "/api/programs/1/sessions", json={"listener_id": "L1"}
        )

    def marker(i):
        return _relisten(client, 1, f"m-{i}", "L1", 1, [[0, 50]])

    def reporter(i):
        return _report(client, 1, base["session_id"], f"r-{i}", [[0, 50]])

    threads = [threading.Thread(target=worker, args=("mark", lambda i=i: marker(i))) for i in range(3)]
    threads += [threading.Thread(target=worker, args=(f"open-{i}", opener)) for i in range(3)]
    threads += [threading.Thread(target=worker, args=(f"rep-{i}", lambda i=i: reporter(i))) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    state = _state(client, 1, "L1")
    # 三个标记都针对 base 会话开启之后，故 base 的所有补报都无法消掉待重听；
    # 并发期间新开的会话没有上报，因此 [0,50) 仍为待重听。
    assert state["listened"] == []
    assert state["pending_relisten"] == [[0, 50]]
    assert state["earliest_unlistened"] == 0
    # 所有并发操作都各自落库：3 个标记
    assert len(state["marks"]) == 3

    # 并发之后开启的会话能重新听完（这里只补听 [0,50)，[50,100) 仍未听）
    later = _open(client, 1, "L1")
    assert _report(client, 1, later["session_id"], "z", [[0, 100]]).status_code == 200
    state = _state(client, 1, "L1")
    assert state["listened"] == [[0, 100]]
    assert state["completed"] is True



def test_restart_still_accepts_old_session_reports():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "p.db")
        store = Store(db_path)
        client = TestClient(create_app(store))
        pub1, pub2 = _scenario_v1_v2(client)
        _create_program(client, pub1["publication_id"])
        early = _open(client, 1, "L1")
        _report(client, 1, early["session_id"], "a", [[0, 20]])
        groups = [
            {"source_start": 0, "source_end": 50, "target_start": 0, "target_end": 50},
            {"source_start": 50, "source_end": 100, "target_start": 70, "target_end": 120},
        ]
        _switch(client, 1, 1, pub2["publication_id"], groups)
        _relisten(client, 1, "m", "L1", 2, [[0, 20]])
        store.close()

        store2 = Store(db_path)
        client2 = TestClient(create_app(store2))
        # 重启后仍能接受旧会话（v1）的合法补报，并按历次切版映射
        r = _report(client2, 1, early["session_id"], "b", [[0, 100]])
        assert r.status_code == 200, r.text
        state = _state(client2, 1, "L1")
        assert state["program_revision"] == 2
        assert state["total_samples"] == 120
        # [0,20) 被重启前落库的待重听清除；[20,50)+[70,120) 计入
        assert state["listened"] == [[20, 50], [70, 120]]
        assert state["pending_relisten"] == [[0, 20]]
        store2.close()


def test_hundreds_of_millions_samples_never_expand():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(os.path.join(tmp, "big.db"))
        client = TestClient(create_app(store))
        _insert(client, "long", 0, 0, "LONG", 0, 300_000_000)
        pub1 = _publish_full(client, 1, 300_000_000)
        _create_program(client, pub1["publication_id"])

        session = _open(client, 1, "L1")
        r = _report(client, 1, session["session_id"], "r1", [[0, 150_000_000]])
        assert r.status_code == 200
        state = _state(client, 1, "L1")
        # 只产出少量区间
        assert state["listened"] == [[0, 150_000_000]]
        assert state["earliest_unlistened"] == 150_000_000

        # 切版到另一段巨量发布：对应关系一倍长平移
        _insert(client, "long2", 1, 300_000_000, "LONG2", 0, 300_000_000)
        pub2 = _publish_full(client, 2, 600_000_000)
        groups = [
            {
                "source_start": 0,
                "source_end": 300_000_000,
                "target_start": 0,
                "target_end": 300_000_000,
            }
        ]
        assert _switch(client, 1, 1, pub2["publication_id"], groups).status_code == 200
        state = _state(client, 1, "L1")
        assert state["total_samples"] == 600_000_000
        assert state["listened"] == [[0, 150_000_000]]
        assert state["earliest_unlistened"] == 150_000_000
        # 区间数量与采样数无关
        assert len(state["listened"]) == 1
        assert len(state["sessions"]) == 1

        r = _relisten(
            client, 1, "m", "L1", 2, [[0, 150_000_000]]
        )
        assert r.status_code == 200
        state = _state(client, 1, "L1")
        assert state["listened"] == []
        assert state["earliest_unlistened"] == 0
        store.close()
