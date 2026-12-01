"""本地模拟合作方渠道。

真实平台无需对接：本模块实现协议中渠道侧的两个 HTTP 操作，可独立用
uvicorn 起在本地，也可在测试里用 ASGI 内存通道挂载。

协议（编号从 0 的空目录开始）：

* ``GET  /catalog``        读取渠道当前保存的目录编号与全部条目；
* ``PUT  /catalog``        发送带编号的完整目录做整体替换：
    - 编号大于已保存编号：原子接受，返回渠道保存的编号；
    - 编号相同且内容相同：可重复接受（幂等），返回已保存编号；
    - 编号更旧，或同编号不同内容：拒绝（409）。

另含仅供测试的故障注入接口（``/test-control/...``），用于模拟超时、
5xx 与“重启清空”，验证推送重试与恢复。

独立运行：

    python3 -m app.partner --host 127.0.0.1 --port 9100
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .distribution import CatalogEntry, canonical_catalog


class CatalogPayload(BaseModel):
    number: int = Field(ge=0, description="目录编号，单调递增；0 为空目录")
    entries: List[Dict[str, Any]] = Field(
        description="完整目录条目：program_id/revision_no/publication_id"
    )


class PartnerRejected(Exception):
    """旧编号或同编号不同内容。"""


# ---------------------------------------------------------------------- #
# 渠道存储：内存版与 SQLite 版（用于验证“渠道重启”语义）
# ---------------------------------------------------------------------- #
class MemoryPartnerStore:
    """进程内渠道存储，一把锁保证替换原子可见。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.number = 0
        self.content = canonical_catalog([])
        self.request_log: List[Dict[str, Any]] = []
        self.fail_modes: List[str] = []
        self.delay_seconds = 0.0

    def reset(self) -> None:
        with self._lock:
            self.number = 0
            self.content = canonical_catalog([])
            self.request_log.clear()
            self.fail_modes.clear()
            self.delay_seconds = 0.0

    def get_catalog(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "number": self.number,
                "entries": json.loads(self.content),
            }

    def replace_catalog(
        self, number: int, entries: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        with self._lock:
            incoming = canonical_catalog(
                [CatalogEntry.from_dict(e) for e in entries]
            )
            duplicated = number == self.number
            if number < self.number:
                raise PartnerRejected(
                    f"目录编号 {number} 旧于渠道已保存编号 {self.number}，拒绝"
                )
            if number == self.number and incoming != self.content:
                raise PartnerRejected(
                    f"目录编号 {number} 已绑定不同内容，拒绝同编号不同内容"
                )
            if number > self.number:
                # 原子替换：编号与内容在同一把锁内一起生效
                self.number = number
                self.content = incoming
            return {"number": self.number, "duplicated": duplicated}


class SqlitePartnerStore(MemoryPartnerStore):
    """带 SQLite 持久化的渠道存储：模拟渠道进程重启后编号/内容仍在。"""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS partner_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        number INTEGER NOT NULL,
        content TEXT NOT NULL
    );
    """

    def __init__(self, path: str) -> None:
        super().__init__()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(self.SCHEMA)
        row = self._db.execute(
            "SELECT number, content FROM partner_state WHERE id=1"
        ).fetchone()
        if row is None:
            self._db.execute(
                "INSERT INTO partner_state(id, number, content) VALUES(1, 0, ?)",
                (canonical_catalog([]),),
            )
            self._db.commit()
            self.number, self.content = 0, canonical_catalog([])
        else:
            self.number, self.content = int(row[0]), row[1]

    def replace_catalog(
        self, number: int, entries: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        with self._lock:
            incoming = canonical_catalog(
                [CatalogEntry.from_dict(e) for e in entries]
            )
            if number < self.number:
                raise PartnerRejected(
                    f"目录编号 {number} 旧于渠道已保存编号 {self.number}，拒绝"
                )
            if number == self.number and incoming != self.content:
                raise PartnerRejected(
                    f"目录编号 {number} 已绑定不同内容，拒绝同编号不同内容"
                )
            duplicated = number == self.number
            if number > self.number:
                self._db.execute(
                    "UPDATE partner_state SET number=?, content=? WHERE id=1",
                    (number, incoming),
                )
                self._db.commit()
                self.number, self.content = number, incoming
            return {"number": self.number, "duplicated": duplicated}


# ---------------------------------------------------------------------- #
# 应用工厂
# ---------------------------------------------------------------------- #
def create_partner_app(store: Optional[MemoryPartnerStore] = None) -> FastAPI:
    store = store or MemoryPartnerStore()
    app = FastAPI(
        title="模拟合作方渠道",
        version="1.0.0",
        description="实现目录读取与带编号原子替换协议，仅供本地联调与测试。",
    )
    app.state.store = store

    @app.exception_handler(PartnerRejected)
    async def rejected_handler(_req, exc: PartnerRejected):
        return JSONResponse(
            status_code=409,
            content={"error": str(exc), "saved_number": store.number},
        )

    def _maybe_fail(method: str, path: str) -> Optional[JSONResponse]:
        """消费一次故障注入；返回非 None 表示本次请求应短路。"""
        store.request_log.append({"method": method, "path": path, "at": time.time()})
        if store.delay_seconds:
            time.sleep(store.delay_seconds)
        if store.fail_modes:
            mode = store.fail_modes.pop(0)
            if mode == "timeout":
                # 睡过客户端超时窗口，模拟请求已处理但响应不可达
                time.sleep(30)
            if mode == "error":
                return JSONResponse(
                    status_code=500, content={"error": "injected 500"}
                )
        return None

    @app.get("/catalog")
    def get_catalog():
        short = _maybe_fail("GET", "/catalog")
        if short is not None:
            return short
        return store.get_catalog()

    @app.put("/catalog")
    def put_catalog(payload: CatalogPayload):
        short = _maybe_fail("PUT", "/catalog")
        if short is not None:
            return short
        try:
            result = store.replace_catalog(payload.number, payload.entries)
        except (KeyError, TypeError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"error": f"条目格式错误: {exc}"})
        return result

    # ------------------------- 测试控制接口 ------------------------- #
    @app.post("/test-control/fail-next")
    def fail_next(mode: str = Query(description="timeout 或 error"),
                  times: int = Query(1)):
        if mode not in ("timeout", "error"):
            return JSONResponse(status_code=400, content={"error": "mode 只能是 timeout/error"})
        store.fail_modes.extend([mode] * max(1, times))
        return {"queued": list(store.fail_modes)}

    @app.post("/test-control/delay")
    def set_delay(seconds: float = Query(0.0)):
        store.delay_seconds = max(0.0, float(seconds))
        return {"delay_seconds": store.delay_seconds}

    @app.post("/test-control/reset")
    def reset_store():
        """模拟渠道被重置回编号 0 的空目录（新渠道/平台侧清空）。"""
        store.reset()
        return {"number": 0, "entries": []}

    @app.get("/test-control/requests")
    def request_log():
        return {"requests": list(store.request_log)}

    return app


def run_partner() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="本地模拟合作方渠道")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--db", default=None, help="可选 SQLite 路径；不给则纯内存")
    args = parser.parse_args()

    store = SqlitePartnerStore(args.db) if args.db else MemoryPartnerStore()
    uvicorn.run(create_partner_app(store), host=args.host, port=args.port)


if __name__ == "__main__":
    run_partner()
