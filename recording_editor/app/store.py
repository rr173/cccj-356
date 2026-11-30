"""SQLite 持久化层。

单连接 + RLock 串行化所有写入：服务端受理顺序即全局确定的顺序，
合稿与发布并发时，发布在同一个写事务内完成“评估覆盖 + 落快照”，
不可能拿另一版的覆盖证明发布本版。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .engine import Anchor, Engine, Node

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
    node_id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    anchor TEXT NOT NULL,
    seq INTEGER NOT NULL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tombstones (
    node_id INTEGER NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (node_id, start, end)
);
CREATE TABLE IF NOT EXISTS edit_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    base_version INTEGER NOT NULL,
    payload TEXT NOT NULL,
    applied_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_version INTEGER NOT NULL,
    range_start INTEGER NOT NULL,
    range_end INTEGER NOT NULL,
    targets TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publications (
    publication_id INTEGER PRIMARY KEY AUTOINCREMENT,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    evidence TEXT NOT NULL,
    snapshot TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_payload(obj: Any) -> str:
    """请求内容的规范化序列化：换任何字段都会得到不同串。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class EditConflict(Exception):
    """同一 request_id 重送但内容与首次不同。"""


class StaleRequest(Exception):
    """请求依据的版本比当前稿还新。"""


class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.executescript(SCHEMA)
        self.engine = self._load_engine()

    # ------------------------------------------------------------------ #
    # 装载
    # ------------------------------------------------------------------ #
    def _load_engine(self) -> Engine:
        eng = Engine()
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key='current_version'"
        ).fetchone()
        eng.current_version = int(row["value"]) if row else 0
        for r in self._conn.execute("SELECT * FROM nodes ORDER BY node_id"):
            anchor: Anchor = tuple(json.loads(r["anchor"]))
            eng.nodes[r["node_id"]] = Node(
                node_id=r["node_id"],
                source_id=r["source_id"],
                start=r["start"],
                end=r["end"],
                anchor=anchor,
                seq=r["seq"],
                version=r["version"],
            )
        for r in self._conn.execute("SELECT * FROM tombstones ORDER BY node_id, start"):
            eng.tombstones.setdefault(r["node_id"], []).append(
                (r["start"], r["end"], r["version"])
            )
        if eng.nodes:
            eng._next_id = max(eng.nodes) + 1
            eng._next_seq = max(n.seq for n in eng.nodes.values()) + 1
        return eng

    # ------------------------------------------------------------------ #
    # 合稿（幂等）
    # ------------------------------------------------------------------ #
    def submit_edit(
        self,
        request_id: str,
        kind: str,
        base_version: int,
        payload: Dict[str, Any],
        apply_fn,
    ) -> Tuple[int, bool]:
        """受理一次剪辑请求。

        apply_fn(engine, new_version) 负责在引擎上执行具体变更并返回结果数据。
        返回 (applied_version, duplicated)。
        同 request_id 同内容：不重复生效，返回首次结果版本。
        同 request_id 异内容：抛 EditConflict。
        """
        payload_str = canonical_payload(payload)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT payload, applied_version FROM edit_requests WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                if row is not None:
                    if row["payload"] != payload_str:
                        raise EditConflict(
                            f"请求编号 {request_id} 已用于不同内容的剪辑，拒绝重复编号"
                        )
                    self._conn.execute("COMMIT")
                    return row["applied_version"], True

                if base_version > self.engine.current_version:
                    raise StaleRequest(
                        f"请求依据版本 v{base_version} 新于当前稿 "
                        f"v{self.engine.current_version}"
                    )

                new_version = self.engine.current_version + 1
                result = apply_fn(self.engine, new_version)
                self._persist_applied(kind, request_id, base_version, payload_str, new_version)
                self.engine.current_version = new_version
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES('current_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(new_version),),
                )
                self._conn.execute("COMMIT")
                return new_version, False
            except Exception:
                self._conn.execute("ROLLBACK")
                # 引擎回滚到数据库一致状态，丢弃本次内存中的半成品
                self.engine = self._load_engine()
                raise

    def _persist_applied(
        self, kind: str, request_id: str, base_version: int,
        payload_str: str, new_version: int,
    ) -> None:
        # apply_fn 已经改了内存引擎；把新增节点/墓碑落库
        eng = self.engine
        for node_id, node in eng.nodes.items():
            if node.version == new_version:
                self._conn.execute(
                    "INSERT INTO nodes(node_id, source_id, start, end, anchor, seq, version)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        node.node_id, node.source_id, node.start, node.end,
                        json.dumps(list(node.anchor)), node.seq, node.version,
                    ),
                )
        for node_id, tombs in eng.tombstones.items():
            for s, e, tv in tombs:
                if tv == new_version:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO tombstones(node_id, start, end, version)"
                        " VALUES(?,?,?,?)",
                        (node_id, s, e, tv),
                    )
        self._conn.execute(
            "INSERT INTO edit_requests(request_id, kind, base_version, payload,"
            " applied_version, created_at) VALUES(?,?,?,?,?,?)",
            (request_id, kind, base_version, payload_str, new_version, _now()),
        )

    # ------------------------------------------------------------------ #
    # 复核
    # ------------------------------------------------------------------ #
    def add_review(
        self, review_version: int, range_start: int, range_end: int,
        targets: List[Tuple[int, List[Tuple[int, int]]]],
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reviews(review_version, range_start, range_end,"
                " targets, created_at) VALUES(?,?,?,?,?)",
                (review_version, range_start, range_end,
                 json.dumps(targets), _now()),
            )
            return int(cur.lastrowid)

    def list_reviews(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reviews ORDER BY review_id"
            ).fetchall()
        return [
            {
                "review_id": r["review_id"],
                "review_version": r["review_version"],
                "range_start": r["range_start"],
                "range_end": r["range_end"],
                "targets": json.loads(r["targets"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ #
    # 发布（事务内评估，杜绝跨版本证明）
    # ------------------------------------------------------------------ #
    def publish(self, evaluation, snapshot_builder):
        """串行化发布：锁内、单事务内完成覆盖评估与快照落库。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                version = self.engine.current_version
                missing, windows, valid_ids = evaluation(self.engine)
                if missing:
                    self._conn.execute("ROLLBACK")
                    return None, missing
                snapshot = snapshot_builder(self.engine, version)
                evidence = {
                    "version": version,
                    "valid_review_ids": valid_ids,
                    "coverage_windows": windows,
                }
                cur = self._conn.execute(
                    "INSERT INTO publications(version, created_at, evidence, snapshot)"
                    " VALUES(?,?,?,?)",
                    (version, _now(), json.dumps(evidence), json.dumps(snapshot)),
                )
                publication_id = int(cur.lastrowid)
                self._conn.execute("COMMIT")
                return {
                    "publication_id": publication_id,
                    "version": version,
                    "evidence": evidence,
                    "snapshot": snapshot,
                }, []
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_publications(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT publication_id, version, created_at, evidence, snapshot"
                " FROM publications ORDER BY publication_id"
            ).fetchall()
        return [
            {
                "publication_id": r["publication_id"],
                "version": r["version"],
                "created_at": r["created_at"],
                "evidence": json.loads(r["evidence"]),
                "snapshot": json.loads(r["snapshot"]),
            }
            for r in rows
        ]

    def get_publication(self, publication_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM publications WHERE publication_id=?", (publication_id,)
            ).fetchone()
        if r is None:
            return None
        return {
            "publication_id": r["publication_id"],
            "version": r["version"],
            "created_at": r["created_at"],
            "evidence": json.loads(r["evidence"]),
            "snapshot": json.loads(r["snapshot"]),
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
