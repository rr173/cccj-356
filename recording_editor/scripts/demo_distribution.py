#!/usr/bin/env python3
"""渠道目录同步本地演示（无需真实合作方平台）。

在同一进程内启动：

* 录音服务（FastAPI，临时 SQLite）；
* 一个模拟合作方渠道（:mod:`app.partner`，内存存储）。

随后演示完整生命周期：

1. 建渠道（渠道从编号 0 空目录开始）；
2. 造发布、建节目，登记一条“未来生效”的许可 -> 目录仍为空；
3. 时钟走到生效点 -> 同步后渠道出现目录条目；
4. 切到未经许可的发布 -> 下架；切回 -> 原许可再次生效；
5. 模拟一次“已更新但响应丢失”的超时 -> 恢复后 GET 核实即一致；
6. 撤销许可 -> 目录回到空，编号单调推进；
7. 打印服务端状态（应展示目录 / 最近核实目录 / 是否一致）。

运行：

    python3 scripts/demo_distribution.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient

from app.distribution_store import PartnerClient
from app.main import create_app
from app.partner import MemoryPartnerStore, create_partner_app
from app.store import Store


class Clock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now


class DemoPartnerClient(PartnerClient):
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


def _line(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> None:
    tmp = tempfile.TemporaryDirectory()
    store = Store(os.path.join(tmp.name, "demo.db"))
    clock = Clock(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc))

    partner_store = MemoryPartnerStore()
    partner_client = TestClient(create_partner_app(partner_store))

    app = create_app(store)
    distribution = app.state.distribution
    distribution._clock = clock
    distribution._new_client = lambda _base_url: DemoPartnerClient(partner_client)

    api = TestClient(app)

    _line("1. 登记渠道（预先配置的合作方地址）")
    api.post(
        "/api/channels",
        json={"channel_id": "ch-demo", "base_url": "http://demo-partner"},
    )
    print(api.get("/api/channels/ch-demo/status").json())

    _line("2. 造发布并创建节目")
    api.post(
        "/api/edits/insert",
        json={
            "request_id": "ins-1", "base_version": 0, "at_position": 0,
            "source_id": "SRC-1", "start": 0, "end": 100,
        },
    )
    api.post(
        "/api/reviews",
        json={"review_version": 1, "range_start": 0, "range_end": 100},
    )
    pub1 = api.post("/api/publications").json()["publication_id"]

    api.post(
        "/api/edits/insert",
        json={
            "request_id": "ins-2", "base_version": 1, "at_position": 100,
            "source_id": "SRC-2", "start": 0, "end": 100,
        },
    )
    api.post(
        "/api/reviews",
        json={"review_version": 2, "range_start": 0, "range_end": 200},
    )
    pub2 = api.post("/api/publications").json()["publication_id"]

    program_id = api.post(
        "/api/programs",
        json={"request_id": "prog-1", "publication_id": pub1, "name": "Demo"},
    ).json()["program_id"]
    print(f"program={program_id}, publication v1={pub1}, v2={pub2}")

    _line("3. 登记未来 1 小时生效的许可：此刻目录应为空")
    api.post(
        f"/api/channels/ch-demo/licenses",
        json={
            "request_id": "lic-future",
            "program_id": program_id,
            "publication_id": pub1,
            "effective_start": (clock.now + timedelta(hours=1)).isoformat(),
            "effective_end": (clock.now + timedelta(days=1)).isoformat(),
        },
    )
    api.post("/api/channels/ch-demo/sync", json={"wait": True})
    print("partner:", partner_store.get_catalog())

    _line("4. 时钟走到生效点（含开始）：条目出现")
    clock.now += timedelta(hours=1)
    api.post("/api/channels/ch-demo/sync", json={"wait": True})
    print("partner:", partner_store.get_catalog())

    _line("5. 切到未经许可的发布 pub2：下架")
    api.post(
        f"/api/programs/{program_id}/revisions",
        json={
            "request_id": "sw-1", "seen_revision": 1,
            "target_publication_id": pub2,
            "groups": [
                {"source_start": 0, "source_end": 100,
                 "target_start": 0, "target_end": 100}
            ],
        },
    )
    api.post("/api/channels/ch-demo/sync", json={"wait": True})
    print("partner:", partner_store.get_catalog())

    _line("6. 切回 pub1：原许可再次生效（版号变为 3）")
    api.post(
        f"/api/programs/{program_id}/revisions",
        json={
            "request_id": "sw-2", "seen_revision": 2,
            "target_publication_id": pub1,
            "groups": [
                {"source_start": 0, "source_end": 100,
                 "target_start": 0, "target_end": 100}
            ],
        },
    )
    api.post("/api/channels/ch-demo/sync", json={"wait": True})
    print("partner:", partner_store.get_catalog())

    _line("7. 模拟“已更新但响应丢失”：先落库再超时，下一轮 GET 即核实一致")
    # 切到未经许可的 pub2 制造一个尚未推送的新目标（空目录，编号将递增）
    api.post(
        f"/api/programs/{program_id}/revisions",
        json={
            "request_id": "sw-3", "seen_revision": 3,
            "target_publication_id": pub2,
            "groups": [
                {"source_start": 0, "source_end": 100,
                 "target_start": 0, "target_end": 100}
            ],
        },
    )
    before = api.get("/api/channels/ch-demo/status").json()
    print("超时前：desired =", before["desired"]["number"],
          "verified =", before["verified"]["number"])

    flaky_state = {"fired": False}
    original_put = DemoPartnerClient.put_catalog

    def flaky_put(self, number, entries):
        if not flaky_state["fired"]:
            flaky_state["fired"] = True
            partner_store.replace_catalog(number, entries)
            import httpx

            raise httpx.ReadTimeout("response lost after apply")
        return original_put(self, number, entries)

    DemoPartnerClient.put_catalog = flaky_put
    status = api.post(
        "/api/channels/ch-demo/sync", json={"wait": True}
    ).json()
    print("超时轮次 in_sync =", status["in_sync"],
          "last_error =", status["last_error"])
    print("渠道实际编号 =", partner_store.number)
    DemoPartnerClient.put_catalog = original_put

    status = api.post(
        "/api/channels/ch-demo/sync", json={"wait": True}
    ).json()
    print("恢复轮次 in_sync =", status["in_sync"],
          "verified number =", status["verified"]["number"],
          "last_error =", status["last_error"])

    _line("8. 切回 pub1 后撤销许可：目录回空，编号单调推进")
    api.post(
        f"/api/programs/{program_id}/revisions",
        json={
            "request_id": "sw-4", "seen_revision": 4,
            "target_publication_id": pub1,
            "groups": [
                {"source_start": 0, "source_end": 100,
                 "target_start": 0, "target_end": 100}
            ],
        },
    )
    api.post("/api/channels/ch-demo/sync", json={"wait": True})
    print("撤销前 partner:", partner_store.get_catalog())
    license_id = api.get("/api/channels/ch-demo/licenses").json()[0]["license_id"]
    api.post(
        f"/api/channels/ch-demo/licenses/{license_id}/revoke",
        json={"request_id": "rev-1"},
    )
    status = api.post(
        "/api/channels/ch-demo/sync", json={"wait": True}
    ).json()
    print("desired:", status["desired"])
    print("partner:", partner_store.get_catalog())

    _line("9. 最终状态：应展示 vs 最近核实 vs 一致性")
    final = api.get("/api/channels/ch-demo/status").json()
    for key in ("desired", "verified", "in_sync", "last_error"):
        print(f"{key}: {final[key]}")

    partner_client.close()
    store.close()
    tmp.cleanup()
    print("\n演示完成。")


if __name__ == "__main__":
    main()
