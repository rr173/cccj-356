"""渠道发行许可与目录同步的端到端测试。

覆盖：
* 许可生效窗口（开始含、结束不含）、未到期不生效、撤销只取消该条许可；
* 切版到未经许可的发布即下架，切回后原许可再次生效；
* 每个渠道各自维护目录编号，同一编号永远绑定同一内容；
* 超时（可能已更新）后的 GET 核实与幂等补推、5xx 重试恢复；
* 迟到确认不能让本地进度倒退、迟到旧请求不能恢复已移除节目；
* 渠道失联不阻塞许可修改与其他渠道；
* 重启后按 SQLite 状态继续同步；后台 worker 自动跟进许可起止。
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from app.distribution_store import DistributionStore, PartnerClient
from app.main import create_app
from app.partner import MemoryPartnerStore, create_partner_app
from app.store import Store


# ---------------------------------------------------------------------- #
# 时钟与测试栈
# ---------------------------------------------------------------------- #
class MutableClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture()
def stack():
    tmp = tempfile.TemporaryDirectory()
    store = Store(os.path.join(tmp.name, "test.db"))
    clock = MutableClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
    app = create_app(store)
    distribution: DistributionStore = app.state.distribution
    distribution._clock = clock

    partner_stores = {}
    partners = {}

    def make_partner(channel_id):
        pstore = MemoryPartnerStore()
        partner_stores[channel_id] = pstore
        client = TestClient(create_partner_app(pstore))
        partners[channel_id] = client
        return client

    # 把渠道 base_url 末段映射到对应模拟渠道客户端
    def client_factory(base_url: str) -> PartnerClient:
        channel_id = base_url.rstrip("/").rsplit("/", 1)[-1]
        return _AsgiPartnerClient(partners[channel_id])

    distribution._new_client = client_factory
    distribution._orig_factory = client_factory

    from fastapi.testclient import TestClient

    api = TestClient(app)
    api.store = store
    api.distribution = distribution
    api.clock = clock
    api.make_partner = make_partner
    api.partner_stores = partner_stores
    api.partners = partners
    api.tmp = tmp
    yield api
    for c in partners.values():
        c.close()
    distribution.stop_worker()
    store.close()
    tmp.cleanup()


class _AsgiPartnerClient(PartnerClient):
    """用已构造的同步测试客户端访问模拟渠道。"""

    def __init__(self, bound: TestClient):
        self._bound = bound
        self.base_url = str(bound.base_url)

    def get_catalog(self):
        r = self._bound.get("/catalog")
        r.raise_for_status()
        return r.json()

    def put_catalog(self, number, entries):
        r = self._bound.put(
            "/catalog", json={"number": number, "entries": entries}
        )
        if r.status_code == 409:
            from app.distribution_store import _StaleRejection

            raise _StaleRejection(r.json().get("error", "rejected"))
        r.raise_for_status()
        return int(r.json()["number"])

    def close(self):
        pass


# ---------------------------------------------------------------------- #
# 业务辅助：造发布、建节目
# ---------------------------------------------------------------------- #
def _make_publication(client, source, request_prefix):
    r = client.post(
        "/api/edits/insert",
        json={
            "request_id": f"{request_prefix}-ins",
            "base_version": client.store.engine.current_version,
            "at_position": client.store.engine.length(),
            "source_id": source,
            "start": 0,
            "end": 100,
        },
    )
    assert r.status_code == 200, r.text
    version = r.json()["applied_version"]
    total = client.store.engine.length()
    r = client.post(
        "/api/reviews",
        json={"review_version": version, "range_start": 0, "range_end": total},
    )
    assert r.status_code == 200, r.text
    r = client.post("/api/publications")
    assert r.status_code == 200, r.text
    return r.json()["publication_id"], version


def _setup_program_with_two_publications(client):
    pub1, _ = _make_publication(client, "SRC-1", "p1")
    pub2, _ = _make_publication(client, "SRC-2", "p2")
    r = client.post(
        "/api/programs",
        json={"request_id": "prog-1", "publication_id": pub1, "name": "Show"},
    )
    assert r.status_code == 200, r.text
    program_id = r.json()["program_id"]
    return program_id, pub1, pub2


def _switch(client, program_id, seen, publication_id, request_id):
    r = client.post(
        f"/api/programs/{program_id}/revisions",
        json={
            "request_id": request_id,
            "seen_revision": seen,
            "target_publication_id": publication_id,
            "groups": [
                {"source_start": 0, "source_end": 100,
                 "target_start": 0, "target_end": 100}
            ],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _create_channel(client, channel_id):
    client.make_partner(channel_id)
    r = client.post(
        "/api/channels",
        json={"channel_id": channel_id, "base_url": f"http://x/{channel_id}"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _grant(client, channel_id, request_id, program_id, publication_id,
           start, end):
    r = client.post(
        f"/api/channels/{channel_id}/licenses",
        json={
            "request_id": request_id,
            "program_id": program_id,
            "publication_id": publication_id,
            "effective_start": start.isoformat(),
            "effective_end": end.isoformat(),
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _sync(client, channel_id):
    r = client.post(f"/api/channels/{channel_id}/sync", json={"wait": True})
    assert r.status_code == 200, r.text
    return r.json()


def _partner_catalog(client, channel_id):
    return client.partners[channel_id].get("/catalog").json()


def _entry(program_id, revision_no, publication_id):
    return {
        "program_id": program_id,
        "revision_no": revision_no,
        "publication_id": publication_id,
    }


# ---------------------------------------------------------------------- #
# 渠道配置
# ---------------------------------------------------------------------- #
def test_new_channel_starts_at_zero_empty_and_in_sync(stack):
    client = stack
    _create_channel(client, "ch-a")
    status = client.get("/api/channels/ch-a/status").json()
    assert status["desired"] == {"number": 0, "entries": []}
    assert status["verified"] == {"number": 0, "entries": []}
    assert status["in_sync"] is True
    assert _partner_catalog(client, "ch-a") == {"number": 0, "entries": []}


def test_duplicate_channel_conflicts(stack):
    client = stack
    _create_channel(client, "ch-a")
    r = client.post(
        "/api/channels",
        json={"channel_id": "ch-a", "base_url": "http://x/ch-a"},
    )
    assert r.status_code == 409


def test_unknown_channel_license_is_404(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    now = client.clock.now
    r = client.post(
        "/api/channels/nope/licenses",
        json={
            "request_id": "lic-1",
            "program_id": program_id,
            "publication_id": pub1,
            "effective_start": now.isoformat(),
            "effective_end": (now + timedelta(days=1)).isoformat(),
        },
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------- #
# 许可窗口语义
# ---------------------------------------------------------------------- #
def test_license_not_yet_effective_keeps_empty_catalog(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(
        client, "ch-a", "lic-future", program_id, pub1,
        now + timedelta(hours=1), now + timedelta(days=1),
    )
    status = _sync(client, "ch-a")
    assert status["desired"]["entries"] == []
    assert _partner_catalog(client, "ch-a")["entries"] == []

    # 时间走到生效点（含开始）
    client.clock.now = now + timedelta(hours=1)
    status = _sync(client, "ch-a")
    assert status["desired"]["number"] == 1
    assert status["desired"]["entries"] == [_entry(program_id, 1, pub1)]
    assert status["in_sync"] is True
    assert _partner_catalog(client, "ch-a")["entries"] == [
        _entry(program_id, 1, pub1)
    ]


def test_license_expires_at_end_half_open(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(
        client, "ch-a", "lic-1", program_id, pub1,
        now, now + timedelta(hours=2),
    )
    _sync(client, "ch-a")
    assert _partner_catalog(client, "ch-a")["number"] == 1

    # 结束时刻不含：到达 end 立即下架
    client.clock.now = now + timedelta(hours=2)
    status = _sync(client, "ch-a")
    assert status["desired"]["entries"] == []
    assert status["desired"]["number"] == 2
    assert status["in_sync"] is True
    assert _partner_catalog(client, "ch-a") == {"number": 2, "entries": []}


def test_naive_datetime_rejected(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    r = client.post(
        "/api/channels/ch-a/licenses",
        json={
            "request_id": "lic-bad",
            "program_id": program_id,
            "publication_id": pub1,
            "effective_start": "2026-01-01T00:00:00",
            "effective_end": "2026-01-02T00:00:00",
        },
    )
    assert r.status_code == 422


def test_reverse_window_rejected(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    r = client.post(
        "/api/channels/ch-a/licenses",
        json={
            "request_id": "lic-bad2",
            "program_id": program_id,
            "publication_id": pub1,
            "effective_start": (now + timedelta(days=1)).isoformat(),
            "effective_end": now.isoformat(),
        },
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------- #
# 撤销与切版
# ---------------------------------------------------------------------- #
def test_revoke_only_cancels_that_license(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    lic1 = _grant(client, "ch-a", "lic-1", program_id, pub1,
                  now, now + timedelta(days=2))
    _grant(client, "ch-a", "lic-2", program_id, pub1,
           now, now + timedelta(days=3))
    _sync(client, "ch-a")
    assert len(_partner_catalog(client, "ch-a")["entries"]) == 1

    r = client.post(
        f"/api/channels/ch-a/licenses/{lic1['license_id']}/revoke",
        json={"request_id": "rev-1"},
    )
    assert r.status_code == 200
    assert r.json()["revoked"] is True
    _sync(client, "ch-a")
    # 另一条许可仍有效，条目继续存在（内容未变，编号不增加）
    catalog = _partner_catalog(client, "ch-a")
    assert catalog["entries"] == [_entry(program_id, 1, pub1)]
    assert catalog["number"] == 1

    # 再撤销第二条：目录清空并递增编号
    lic2 = client.get(
        "/api/channels/ch-a/licenses",
    ).json()
    remaining = [x for x in lic2 if not x["revoked"]][0]
    client.post(
        f"/api/channels/ch-a/licenses/{remaining['license_id']}/revoke",
        json={"request_id": "rev-2"},
    )
    status = _sync(client, "ch-a")
    assert status["desired"]["entries"] == []
    assert _partner_catalog(client, "ch-a")["number"] == 2


def test_revoke_idempotent_same_request_id(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    lic = _grant(client, "ch-a", "lic-1", program_id, pub1,
                 now, now + timedelta(days=2))
    body = {"request_id": "rev-1"}
    first = client.post(
        f"/api/channels/ch-a/licenses/{lic['license_id']}/revoke", json=body
    )
    second = client.post(
        f"/api/channels/ch-a/licenses/{lic['license_id']}/revoke", json=body
    )
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["duplicated"] is False
    assert second.json()["duplicated"] is True


def test_switch_to_unlicensed_publication_takes_down_and_switch_back_restores(stack):
    client = stack
    program_id, pub1, pub2 = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-p1", program_id, pub1,
           now, now + timedelta(days=5))
    _sync(client, "ch-a")
    assert _partner_catalog(client, "ch-a")["entries"] == [
        _entry(program_id, 1, pub1)
    ]

    # 切到没有许可的 pub2：下架
    _switch(client, program_id, 1, pub2, "sw-1")
    status = _sync(client, "ch-a")
    assert status["desired"]["entries"] == []
    assert _partner_catalog(client, "ch-a")["entries"] == []

    # 切回 pub1：原许可仍有效，条目恢复，版号变为 3
    _switch(client, program_id, 2, pub1, "sw-2")
    status = _sync(client, "ch-a")
    assert status["desired"]["entries"] == [_entry(program_id, 3, pub1)]
    assert _partner_catalog(client, "ch-a")["entries"] == [
        _entry(program_id, 3, pub1)
    ]


def test_license_for_other_publication_does_not_match(stack):
    client = stack
    program_id, pub1, pub2 = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    # 许可指向 pub2，但节目当前版用 pub1
    _grant(client, "ch-a", "lic-other", program_id, pub2,
           now, now + timedelta(days=5))
    status = _sync(client, "ch-a")
    assert status["desired"]["entries"] == []
    assert status["in_sync"] is True


def test_one_entry_per_program_even_with_many_licenses(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=1))
    _grant(client, "ch-a", "lic-2", program_id, pub1,
           now, now + timedelta(days=2))
    status = _sync(client, "ch-a")
    assert len(status["desired"]["entries"]) == 1


# ---------------------------------------------------------------------- #
# 编号不变量与状态视图
# ---------------------------------------------------------------------- #
def test_same_number_always_same_content(stack):
    client = stack
    program_id, pub1, pub2 = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    _sync(client, "ch-a")
    gen1 = client.store._conn.execute(
        "SELECT content FROM channel_generations WHERE channel_id='ch-a' AND number=1"
    ).fetchone()["content"]

    _switch(client, program_id, 1, pub2, "sw-1")
    _sync(client, "ch-a")
    # 1 号内容原封不动，2 号是空目录
    gen1_after = client.store._conn.execute(
        "SELECT content FROM channel_generations WHERE channel_id='ch-a' AND number=1"
    ).fetchone()["content"]
    assert gen1 == gen1_after
    status = client.get("/api/channels/ch-a/status").json()
    assert status["desired"]["number"] == 2
    assert status["verified"]["number"] == 2
    assert status["in_sync"] is True


def test_no_change_does_not_allocate_new_number(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    _sync(client, "ch-a")
    n1 = client.get("/api/channels/ch-a/status").json()["desired"]["number"]
    # 无关节目/许可变化不影响该渠道内容
    client.post(
        "/api/programs",
        json={"request_id": "prog-other", "publication_id": pub1, "name": "X"},
    )
    _sync(client, "ch-a")
    n2 = client.get("/api/channels/ch-a/status").json()["desired"]["number"]
    assert n1 == n2


# ---------------------------------------------------------------------- #
# 超时 / 故障恢复
# ---------------------------------------------------------------------- #
def test_timeout_then_get_discovers_already_applied_update(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))

    pstore = client.partner_stores["ch-a"]
    # 用自定义客户端模拟“渠道已更新但响应丢失”：先落库再抛 ReadTimeout
    bound = client.partners["ch-a"]

    class _TimeoutClient(_AsgiPartnerClient):
        def put_catalog(self, number, entries):
            # 先直接落库，模拟“渠道已更新但响应丢失”
            pstore.replace_catalog(number, entries)
            import httpx as _httpx

            raise _httpx.ReadTimeout("simulated lost response")

    distribution = client.distribution
    original = distribution._new_client
    distribution._new_client = lambda base_url: _TimeoutClient(bound)
    try:
        status = _sync(client, "ch-a")
    finally:
        distribution._new_client = original

    # PUT 已落库但响应丢失：本轮再 GET 核实后即一致，同时保留超时留痕
    assert pstore.number == 1
    assert status["in_sync"] is True
    assert status["verified"]["number"] == 1
    assert "ReadTimeout" in (status["last_error"] or "")

    # 再同步一轮：只有 GET 核实，没有新的 PUT，错误留痕被清除
    status = _sync(client, "ch-a")
    assert status["in_sync"] is True
    assert status["verified"]["number"] == 1
    assert status["last_error"] is None
    request_methods = [r["method"] for r in pstore.request_log]
    assert request_methods[-1] == "GET"


def test_5xx_then_retry_recovers(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))

    pstore = client.partner_stores["ch-a"]
    # 仅第一次同步遇到 5xx；故障耗尽后下一轮应恢复
    pstore.fail_modes = ["error"]
    status = _sync(client, "ch-a")
    assert status["in_sync"] is False
    assert "500" in status["last_error"]
    assert pstore.number == 0

    # 合作方恢复后同步到应展示目录
    status = _sync(client, "ch-a")
    assert status["in_sync"] is True
    assert pstore.number == 1
    assert pstore.get_catalog()["entries"] == [_entry(program_id, 1, pub1)]


def test_idempotent_reput_after_uncertain_timeout(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    pstore = client.partner_stores["ch-a"]

    # 第一次 PUT 超时且“不确定是否落库”（这里模拟未到达渠道）
    state = {"attempt": 0}

    class _FlakyClient(_AsgiPartnerClient):
        def put_catalog(self, number, entries):
            state["attempt"] += 1
            if state["attempt"] == 1:
                import httpx as _httpx

                raise _httpx.ConnectTimeout("unreachable")
            return super().put_catalog(number, entries)

    distribution = client.distribution
    bound = client.partners["ch-a"]
    distribution._new_client = lambda base_url: _FlakyClient(bound)
    # 首轮 PUT 传输失败后，同一轮内再核实发现未落库并补推成功
    first = _sync(client, "ch-a")
    assert first["in_sync"] is True
    assert "ConnectTimeout" in (first["last_error"] or "")
    second = _sync(client, "ch-a")
    assert second["in_sync"] is True
    assert second["last_error"] is None
    # 渠道只接受了一次 1 号目录
    assert pstore.number == 1


# ---------------------------------------------------------------------- #
# 迟到请求 / 迟到确认
# ---------------------------------------------------------------------- #
def test_late_ack_cannot_move_local_progress_backwards(stack):
    client = stack
    program_id, pub1, pub2 = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    _sync(client, "ch-a")  # verified=1

    _switch(client, program_id, 1, pub2, "sw-1")
    _sync(client, "ch-a")  # verified=2（空目录）

    # 一个迟到的、针对旧编号 1 的确认到达：必须被忽略
    distribution = client.distribution
    with distribution._lock:
        distribution._record_verified("ch-a", 1, "[]")
    status = client.get("/api/channels/ch-a/status").json()
    assert status["verified"]["number"] == 2
    assert status["in_sync"] is True


def test_late_old_request_cannot_restore_removed_program(stack):
    client = stack
    program_id, pub1, pub2 = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    _sync(client, "ch-a")
    old_content = client.store._conn.execute(
        "SELECT content FROM channel_generations WHERE channel_id='ch-a' AND number=1"
    ).fetchone()["content"]

    _switch(client, program_id, 1, pub2, "sw-1")
    _sync(client, "ch-a")  # 渠道已保存 2 号空目录
    pstore = client.partner_stores["ch-a"]
    assert pstore.number == 2

    # 迟到的旧请求重放 1 号目录：渠道协议直接拒绝，节目不会被恢复
    r = client.partners["ch-a"].put(
        "/catalog", json={"number": 1, "entries": __import__("json").loads(old_content)}
    )
    assert r.status_code == 409
    assert pstore.get_catalog()["entries"] == []


def test_unknown_partner_number_does_not_corrupt_progress(stack):
    """合作方返回本地不认识的编号时，只留痕，不推进本地核实进度。"""
    client = stack
    program_id, pub1, pub2 = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    _sync(client, "ch-a")
    assert client.get("/api/channels/ch-a/status").json()["verified"]["number"] == 1

    # 切版让目标推进到 2 号（尚未推送），同时外部把渠道写成未知高编号
    _switch(client, program_id, 1, pub2, "sw-unknown")
    client.partner_stores["ch-a"].replace_catalog(
        99, [_entry(program_id, 9, 999)]
    )
    status = _sync(client, "ch-a")
    # 核实进度仍停在 1，目标已是 2；未知编号只留痕不污染
    assert status["verified"]["number"] == 1
    assert status["desired"]["number"] == 2
    assert status["in_sync"] is False
    # 留痕体现“未知编号”或随后推送被渠道以旧编号拒绝
    assert status["last_error"]
    assert ("未知" in status["last_error"]
            or "StaleRejection" in status["last_error"])


def test_stale_rejection_triggers_reconciliation(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))
    pstore = client.partner_stores["ch-a"]

    # 渠道被外部重置到 0 号空目录（模拟平台侧清空/重建）
    pstore.reset()
    status = _sync(client, "ch-a")
    # GET 核实到 0 后补推目标 1 号，重新一致
    assert status["in_sync"] is True
    assert pstore.number == 1


# ---------------------------------------------------------------------- #
# 并发 / 失联隔离 / 重启
# ---------------------------------------------------------------------- #
def test_concurrent_syncs_same_channel_do_not_interleave(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))

    distribution = client.distribution
    errors = []
    results = []

    def run():
        try:
            results.append(distribution.sync_once("ch-a"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert all(s["in_sync"] for s in results)
    assert client.partner_stores["ch-a"].number == 1


def test_offline_channel_does_not_block_others_or_license_changes(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-dead")
    _create_channel(client, "ch-live")
    now = client.clock.now

    # ch-dead 永远连不上
    class _DeadClient(PartnerClient):
        def __init__(self, base_url):
            pass

        def get_catalog(self):
            import httpx as _httpx

            raise _httpx.ConnectError("partner offline")

        def put_catalog(self, number, entries):  # pragma: no cover
            import httpx as _httpx

            raise _httpx.ConnectError("partner offline")

        def close(self):
            pass

    distribution = client.distribution

    def factory(base_url):
        if base_url.endswith("ch-dead"):
            return _DeadClient(base_url)
        return distribution._orig_factory(base_url)

    distribution._new_client = factory

    _grant(client, "ch-dead", "lic-dead", program_id, pub1,
           now, now + timedelta(days=5))
    _grant(client, "ch-live", "lic-live", program_id, pub1,
           now, now + timedelta(days=5))

    start = time.time()
    statuses = client.post("/api/channels/sync-all").json()
    elapsed = time.time() - start
    by = {s["channel_id"]: s for s in statuses}
    assert by["ch-dead"]["in_sync"] is False
    assert "ConnectError" in by["ch-dead"]["last_error"]
    assert by["ch-live"]["in_sync"] is True
    assert elapsed < 10  # 失联渠道没有拖垮整轮同步

    # 失联期间许可与切版仍可修改
    _switch(client, program_id, 1, pub1, "sw-x")
    r = client.post(
        "/api/channels/ch-dead/licenses",
        json={
            "request_id": "lic-dead-2",
            "program_id": program_id,
            "publication_id": pub1,
            "effective_start": now.isoformat(),
            "effective_end": (now + timedelta(days=9)).isoformat(),
        },
    )
    assert r.status_code == 200


def test_state_persists_across_restart_and_resumes_sync(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    _grant(client, "ch-a", "lic-1", program_id, pub1,
           now, now + timedelta(days=5))

    # 渠道失联：目标推进到 1，但核实仍停在 0
    get_calls = {"n": 0}

    class _DeadThenAlive(_AsgiPartnerClient):
        def get_catalog(self):
            get_calls["n"] += 1
            if get_calls["n"] <= 2:  # 首轮 GET 与重试 GET 都失败
                import httpx as _httpx

                raise _httpx.ConnectError("offline")
            return super().get_catalog()

    distribution = client.distribution
    bound = client.partners["ch-a"]
    distribution._new_client = lambda base_url: _DeadThenAlive(bound)
    bad = _sync(client, "ch-a")
    assert bad["in_sync"] is False
    assert bad["verified"]["number"] == 0
    assert "ConnectError" in (bad["last_error"] or "")

    # 重启：用同一个 SQLite 文件重建服务与存储
    db_path = client.store.path
    client.store.close()
    store2 = Store(db_path)
    app2 = create_app(store2)
    dist2: DistributionStore = app2.state.distribution
    dist2._clock = client.clock
    dist2._new_client = lambda base_url: _AsgiPartnerClient(bound)

    status = dist2.sync_once("ch-a")
    assert status["desired"]["number"] == 1
    assert status["verified"]["number"] == 1
    assert status["in_sync"] is True
    store2.close()


def test_background_worker_follows_license_start_and_expiry(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    distribution = client.distribution
    distribution._clock = client.clock
    distribution.start_worker(interval_seconds=0.05)
    try:
        _grant(client, "ch-a", "lic-future", program_id, pub1,
               now + timedelta(hours=1), now + timedelta(hours=2))
        # 生效前
        time.sleep(0.25)
        assert client.partner_stores["ch-a"].number == 0

        client.clock.now = now + timedelta(hours=1)
        distribution.notify()
        deadline = time.time() + 5
        while time.time() < deadline and client.partner_stores["ch-a"].number < 1:
            time.sleep(0.05)
        assert client.partner_stores["ch-a"].number == 1

        client.clock.now = now + timedelta(hours=2)  # 到期（不含结束）
        distribution.notify()
        deadline = time.time() + 5
        while time.time() < deadline and client.partner_stores["ch-a"].get_catalog()["entries"]:
            time.sleep(0.05)
        assert client.partner_stores["ch-a"].get_catalog()["entries"] == []
    finally:
        distribution.stop_worker()


def test_grant_idempotency_same_request_duplicated(stack):
    client = stack
    program_id, pub1, _ = _setup_program_with_two_publications(client)
    _create_channel(client, "ch-a")
    now = client.clock.now
    body = {
        "request_id": "lic-idem",
        "program_id": program_id,
        "publication_id": pub1,
        "effective_start": now.isoformat(),
        "effective_end": (now + timedelta(days=1)).isoformat(),
    }
    first = client.post("/api/channels/ch-a/licenses", json=body)
    second = client.post("/api/channels/ch-a/licenses", json=body)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["duplicated"] is False
    assert second.json()["duplicated"] is True

    changed = dict(body)
    changed["effective_end"] = (now + timedelta(days=2)).isoformat()
    conflict = client.post("/api/channels/ch-a/licenses", json=changed)
    assert conflict.status_code == 409
