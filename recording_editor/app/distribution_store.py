"""渠道发行许可与目录同步的持久化服务。

与 :class:`app.store.Store` 共用同一个 SQLite 连接与可重入锁，
许可登记/撤销与切版等写操作按同一把锁串行化；网络请求不在库锁内进行，
因此合作方失联不会阻塞许可修改，也不会阻塞其他渠道。

关键不变量
==========

* 每个渠道各自维护目录编号，编号在库事务内单调分配，
  ``channel_generations`` 永久保存“编号 -> 内容”，同一编号永远指向同一内容；
* 同步只推送当前目标编号对应的不可变内容，迟到的旧请求不可能把
  已被较新目录移除的节目重新推回渠道（渠道侧也会拒绝旧编号）；
* “最近核实”的合作方编号只增不减：迟到的确认若编号更旧一律忽略，
  本地显示的渠道进度不会倒退；
* 一次超时可能“已更新但响应丢失”，恢复后先 GET 核实再决定是否补推，
  PUT 同编号同内容天然幂等，可安全重试；
* 每个渠道独立同步锁 + 有界线程池，单个渠道失联不影响其他渠道。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from .distribution import (
    License,
    canonical_catalog,
    canonical_entries,
    desired_catalog,
)
from .store import Store, _now, canonical_payload

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    base_url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS licenses (
    license_id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    program_id INTEGER NOT NULL,
    publication_id INTEGER NOT NULL,
    effective_start TEXT NOT NULL,
    effective_end TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    revoked_at TEXT,
    request_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (channel_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_licenses_match
    ON licenses(channel_id, program_id, publication_id);
CREATE TABLE IF NOT EXISTS channel_states (
    channel_id TEXT PRIMARY KEY,
    desired_number INTEGER NOT NULL,
    verified_number INTEGER NOT NULL,
    verified_content TEXT NOT NULL,
    last_verified_at TEXT,
    last_error TEXT,
    last_sync_at TEXT,
    in_flight_number INTEGER
);
CREATE TABLE IF NOT EXISTS channel_generations (
    channel_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, number)
);
CREATE TABLE IF NOT EXISTS distribution_idempotency (
    scope TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, idem_key)
);
"""


class DistributionConflict(Exception):
    """同一业务编号重送但内容不同。"""


class DistributionNotFound(Exception):
    """渠道 / 节目 / 许可不存在。"""


# ---------------------------------------------------------------------- #
# 时间处理：全部按 UTC 落库
# ---------------------------------------------------------------------- #
def require_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None:
        raise ValueError(f"{label} 必须带时区（UTC），不接受无时区时间")
    return value.astimezone(timezone.utc)


def _ts(value: datetime) -> str:
    return require_utc(value, "时间").isoformat()


def _parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


class PartnerClient:
    """合作方渠道 HTTP 客户端；协议只交换目录元数据。"""

    def __init__(self, base_url: str, timeout: float = 5.0,
                 transport: Optional[httpx.BaseTransport] = None):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url, timeout=timeout, transport=transport
        )

    def get_catalog(self) -> Dict[str, Any]:
        r = self._client.get("/catalog")
        r.raise_for_status()
        return r.json()

    def put_catalog(self, number: int, entries: List[Dict[str, Any]]) -> int:
        r = self._client.put(
            "/catalog", json={"number": number, "entries": entries}
        )
        if r.status_code == 409:
            # 旧编号 / 同编号不同内容：交由同步流程重新核实，不抛 5xx
            raise _StaleRejection(r.json().get("error", "渠道拒绝该目录编号"))
        r.raise_for_status()
        return int(r.json()["number"])

    def close(self) -> None:
        self._client.close()


class _StaleRejection(Exception):
    """渠道拒绝（旧编号或同编号不同内容），需要重新 GET 核实。"""


class DistributionStore:
    def __init__(self, store: Store, clock: Callable[[], datetime] = None,
                 http_timeout: float = 5.0):
        self.store = store
        self._conn = store._conn
        self._lock = store._lock
        self._conn.executescript(SCHEMA)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._http_timeout = http_timeout
        # 每个渠道一把同步锁：同一渠道的同步不会交错；渠道之间互不阻塞。
        self._sync_locks: Dict[str, threading.RLock] = {}
        self._sync_locks_guard = threading.Lock()
        # 后台跟进线程的唤醒事件
        self._wakeup = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._worker_stop = threading.Event()

    # ------------------------------------------------------------------ #
    # 事务 / 幂等
    # ------------------------------------------------------------------ #
    def _write(self, fn):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn()
                self._conn.execute("COMMIT")
                return result
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _idem(self, scope: str, key: str, payload: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT payload, response FROM distribution_idempotency "
            "WHERE scope=? AND idem_key=?",
            (scope, key),
        ).fetchone()
        if row is None:
            return None
        if row["payload"] != payload:
            raise DistributionConflict(
                f"编号 {key} 已用于不同内容的请求，拒绝重复编号"
            )
        return json.loads(row["response"])

    def _remember(self, scope: str, key: str, payload: str,
                  response: Dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO distribution_idempotency"
            "(scope, idem_key, payload, response, created_at)"
            " VALUES(?,?,?,?,?)",
            (scope, key, payload, json.dumps(response), _now()),
        )

    def _sync_lock(self, channel_id: str) -> threading.RLock:
        with self._sync_locks_guard:
            lk = self._sync_locks.get(channel_id)
            if lk is None:
                lk = threading.RLock()
                self._sync_locks[channel_id] = lk
            return lk

    # ------------------------------------------------------------------ #
    # 渠道配置
    # ------------------------------------------------------------------ #
    def create_channel(self, channel_id: str, base_url: str) -> Dict[str, Any]:
        if not channel_id or not channel_id.strip():
            raise ValueError("channel_id 不能为空")
        if not base_url or not base_url.strip():
            raise ValueError("base_url 不能为空")

        def tx():
            existing = self._conn.execute(
                "SELECT channel_id FROM channels WHERE channel_id=?",
                (channel_id,),
            ).fetchone()
            if existing is not None:
                raise DistributionConflict(f"渠道 {channel_id} 已存在")
            self._conn.execute(
                "INSERT INTO channels(channel_id, base_url, created_at)"
                " VALUES(?,?,?)",
                (channel_id, base_url.rstrip("/"), _now()),
            )
            # 新渠道从编号 0 的空目录开始：本地也以 0 号空目录为起点。
            empty = canonical_catalog([])
            self._conn.execute(
                "INSERT INTO channel_generations(channel_id, number, content,"
                " created_at) VALUES(?, 0, ?, ?)",
                (channel_id, empty, _now()),
            )
            self._conn.execute(
                "INSERT INTO channel_states(channel_id, desired_number,"
                " verified_number, verified_content, last_verified_at,"
                " last_error, last_sync_at, in_flight_number)"
                " VALUES(?, 0, 0, ?, ?, NULL, NULL, NULL)",
                (channel_id, empty, _now()),
            )
            return self._channel_view(channel_id)

        return self._write(tx)

    def list_channels(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM channels ORDER BY channel_id"
            ).fetchall()
        return [
            {
                "channel_id": r["channel_id"],
                "base_url": r["base_url"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def _channel_row(self, channel_id: str):
        row = self._conn.execute(
            "SELECT * FROM channels WHERE channel_id=?", (channel_id,)
        ).fetchone()
        if row is None:
            raise DistributionNotFound(f"渠道 {channel_id} 不存在")
        return row

    def _channel_view(self, channel_id: str) -> Dict[str, Any]:
        row = self._channel_row(channel_id)
        return {
            "channel_id": row["channel_id"],
            "base_url": row["base_url"],
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------ #
    # 许可管理
    # ------------------------------------------------------------------ #
    def _require_program(self, program_id: int) -> int:
        row = self._conn.execute(
            "SELECT current_revision FROM programs WHERE program_id=?",
            (program_id,),
        ).fetchone()
        if row is None:
            raise DistributionNotFound(f"节目 {program_id} 不存在")
        return int(row["current_revision"])

    def _require_publication(self, publication_id: int) -> None:
        row = self._conn.execute(
            "SELECT 1 FROM publications WHERE publication_id=?",
            (publication_id,),
        ).fetchone()
        if row is None:
            raise DistributionNotFound(f"正式发布 {publication_id} 不存在")

    def grant_license(
        self,
        request_id: str,
        channel_id: str,
        program_id: int,
        publication_id: int,
        effective_start: datetime,
        effective_end: datetime,
    ) -> Dict[str, Any]:
        start = require_utc(effective_start, "effective_start")
        end = require_utc(effective_end, "effective_end")
        if not start < end:
            raise ValueError("生效区间必须是含开始、不含结束的非空 UTC 区间 (start < end)")
        payload = canonical_payload(
            {
                "channel_id": channel_id,
                "program_id": program_id,
                "publication_id": publication_id,
                "effective_start": start.isoformat(),
                "effective_end": end.isoformat(),
            }
        )

        def tx():
            self._channel_row(channel_id)
            self._require_program(program_id)
            self._require_publication(publication_id)
            cached = self._idem("license-grant", request_id, payload)
            if cached is not None:
                cached["duplicated"] = True
                return cached
            cur = self._conn.execute(
                "INSERT INTO licenses(channel_id, program_id, publication_id,"
                " effective_start, effective_end, revoked, request_id,"
                " created_at) VALUES(?,?,?,?,?,0,?,?)",
                (
                    channel_id, program_id, publication_id,
                    start.isoformat(), end.isoformat(), request_id, _now(),
                ),
            )
            view = self._license_view(int(cur.lastrowid))
            view["duplicated"] = False
            self._remember("license-grant", request_id, payload, view)
            return view

        result = self._write(tx)
        self.refresh_channel(channel_id)
        return result

    def revoke_license(
        self, request_id: str, channel_id: str, license_id: int
    ) -> Dict[str, Any]:
        payload = canonical_payload(
            {"channel_id": channel_id, "license_id": license_id}
        )

        def tx():
            self._channel_row(channel_id)
            cached = self._idem("license-revoke", request_id, payload)
            if cached is not None:
                cached["duplicated"] = True
                return cached
            row = self._conn.execute(
                "SELECT * FROM licenses WHERE license_id=? AND channel_id=?",
                (license_id, channel_id),
            ).fetchone()
            if row is None:
                raise DistributionNotFound(
                    f"渠道 {channel_id} 上没有许可 {license_id}"
                )
            if int(row["revoked"]) == 0:
                self._conn.execute(
                    "UPDATE licenses SET revoked=1, revoked_at=? "
                    "WHERE license_id=?",
                    (_now(), license_id),
                )
            view = self._license_view(license_id)
            view["duplicated"] = False
            self._remember("license-revoke", request_id, payload, view)
            return view

        result = self._write(tx)
        # 撤销只取消该条许可的作用，随后重新计算并跟进该渠道目录。
        self.refresh_channel(channel_id)
        return result

    def _license_view(self, license_id: int) -> Dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM licenses WHERE license_id=?", (license_id,)
        ).fetchone()
        if row is None:  # pragma: no cover - 内部一致性防御
            raise DistributionNotFound(f"许可 {license_id} 不存在")
        return {
            "license_id": row["license_id"],
            "channel_id": row["channel_id"],
            "program_id": row["program_id"],
            "publication_id": row["publication_id"],
            "effective_start": row["effective_start"],
            "effective_end": row["effective_end"],
            "revoked": bool(row["revoked"]),
            "revoked_at": row["revoked_at"],
            "request_id": row["request_id"],
            "created_at": row["created_at"],
        }

    def get_license(self, channel_id: str, license_id: int) -> Dict[str, Any]:
        with self._lock:
            self._channel_row(channel_id)
            row = self._conn.execute(
                "SELECT license_id FROM licenses "
                "WHERE license_id=? AND channel_id=?",
                (license_id, channel_id),
            ).fetchone()
            if row is None:
                raise DistributionNotFound(
                    f"渠道 {channel_id} 上没有许可 {license_id}"
                )
            return self._license_view(license_id)

    def list_licenses(
        self, channel_id: Optional[str] = None,
        program_id: Optional[int] = None,
        include_revoked: bool = True,
    ) -> List[Dict[str, Any]]:
        sql = "SELECT license_id FROM licenses WHERE 1=1"
        args: List[Any] = []
        if channel_id is not None:
            sql += " AND channel_id=?"
            args.append(channel_id)
        if program_id is not None:
            sql += " AND program_id=?"
            args.append(program_id)
        if not include_revoked:
            sql += " AND revoked=0"
        sql += " ORDER BY license_id"
        with self._lock:
            ids = [r["license_id"] for r in self._conn.execute(sql, args)]
            return [self._license_view(i) for i in ids]

    def _load_licenses(self, channel_id: str) -> List[License]:
        rows = self._conn.execute(
            "SELECT * FROM licenses WHERE channel_id=? ORDER BY license_id",
            (channel_id,),
        ).fetchall()
        return [
            License(
                channel_id=r["channel_id"],
                program_id=int(r["program_id"]),
                publication_id=int(r["publication_id"]),
                effective_start=_parse_ts(r["effective_start"]),
                effective_end=_parse_ts(r["effective_end"]),
                revoked=bool(r["revoked"]),
            )
            for r in rows
        ]

    def _load_programs(self) -> List[Tuple[int, int, int]]:
        rows = self._conn.execute(
            "SELECT p.program_id, p.current_revision, r.publication_id "
            "FROM programs p JOIN program_revisions r "
            "ON r.program_id=p.program_id AND r.revision_no=p.current_revision "
            "ORDER BY p.program_id"
        ).fetchall()
        return [
            (int(r["program_id"]), int(r["current_revision"]),
             int(r["publication_id"]))
            for r in rows
        ]

    # ------------------------------------------------------------------ #
    # 目标目录计算与不可变编号分配
    # ------------------------------------------------------------------ #
    def refresh_channel(self, channel_id: str) -> Dict[str, Any]:
        """按当前许可/切版状态重算目标目录；内容变化才分配新编号。"""
        now = self._clock()

        def tx():
            self._channel_row(channel_id)
            entries = desired_catalog(
                self._load_programs(),
                self._load_licenses(channel_id),
                channel_id,
                now,
            )
            content = canonical_catalog(entries)
            state = self._state_row(channel_id)
            desired_number = int(state["desired_number"])
            stored = self._conn.execute(
                "SELECT content FROM channel_generations "
                "WHERE channel_id=? AND number=?",
                (channel_id, desired_number),
            ).fetchone()
            if stored["content"] != content:
                # 目标内容变了：绑定一个全新的、更大的编号；旧编号内容永不修改。
                desired_number += 1
                self._conn.execute(
                    "INSERT INTO channel_generations(channel_id, number,"
                    " content, created_at) VALUES(?,?,?,?)",
                    (channel_id, desired_number, content, _now()),
                )
                self._conn.execute(
                    "UPDATE channel_states SET desired_number=?,"
                    " last_error=NULL WHERE channel_id=?",
                    (desired_number, channel_id),
                )
            return self._status_locked(channel_id)

        status = self._write(tx)
        self.notify()
        return status

    def _state_row(self, channel_id: str):
        row = self._conn.execute(
            "SELECT * FROM channel_states WHERE channel_id=?", (channel_id,)
        ).fetchone()
        if row is None:  # pragma: no cover - 建渠道时即初始化
            raise DistributionNotFound(f"渠道 {channel_id} 状态不存在")
        return row

    def _generation_content(self, channel_id: str, number: int) -> str:
        row = self._conn.execute(
            "SELECT content FROM channel_generations "
            "WHERE channel_id=? AND number=?",
            (channel_id, number),
        ).fetchone()
        if row is None:  # pragma: no cover - 内部一致性防御
            raise DistributionNotFound(
                f"渠道 {channel_id} 没有目录编号 {number} 的内容"
            )
        return row["content"]

    # ------------------------------------------------------------------ #
    # 渠道状态：目标 vs 最近核实
    # ------------------------------------------------------------------ #
    def _catalog_view(self, number: int, content: str) -> Dict[str, Any]:
        return {"number": number, "entries": json.loads(content)}

    def _status_locked(self, channel_id: str) -> Dict[str, Any]:
        channel = self._channel_view(channel_id)
        state = self._state_row(channel_id)
        desired_number = int(state["desired_number"])
        verified_number = int(state["verified_number"])
        desired_content = self._generation_content(channel_id, desired_number)
        verified_content = state["verified_content"]
        in_sync = (
            verified_number == desired_number
            and verified_content == desired_content
        )
        return {
            "channel_id": channel["channel_id"],
            "base_url": channel["base_url"],
            "desired": self._catalog_view(desired_number, desired_content),
            "verified": self._catalog_view(verified_number, verified_content),
            "in_sync": in_sync,
            "last_verified_at": state["last_verified_at"],
            "last_sync_at": state["last_sync_at"],
            "last_error": state["last_error"],
            "synchronizing": state["in_flight_number"] is not None,
        }

    def channel_status(self, channel_id: str) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked(channel_id)

    def all_statuses(self) -> List[Dict[str, Any]]:
        with self._lock:
            ids = [
                r["channel_id"]
                for r in self._conn.execute(
                    "SELECT channel_id FROM channels ORDER BY channel_id"
                )
            ]
            return [self._status_locked(cid) for cid in ids]

    def refresh_all(self) -> List[Dict[str, Any]]:
        """重算全部渠道目标目录（供切版等全局事件调用）。"""
        with self._lock:
            ids = [
                r["channel_id"]
                for r in self._conn.execute(
                    "SELECT channel_id FROM channels ORDER BY channel_id"
                )
            ]
        statuses = [self.refresh_channel(cid) for cid in ids]
        self.notify()
        return statuses

    # ------------------------------------------------------------------ #
    # 同步引擎
    # ------------------------------------------------------------------ #
    def _new_client(self, base_url: str) -> PartnerClient:
        return PartnerClient(base_url, timeout=self._http_timeout)

    def _record_verified(self, channel_id: str, number: int,
                         content: str, clear_error: bool = True) -> None:
        """只接受不更旧的核实结果，迟到确认不能让本地进度倒退。

        渠道出现本地不认识的编号（非本服务推送）时不污染进度，
        只留痕待人工/下一轮核对。
        """
        state = self._state_row(channel_id)
        if number < int(state["verified_number"]):
            return
        if not self._has_generation(channel_id, number):
            self._conn.execute(
                "UPDATE channel_states SET last_error=? WHERE channel_id=?",
                (f"合作方出现本地未知的目录编号 {number}，已忽略该核实结果",
                 channel_id),
            )
            return
        if number == int(state["verified_number"]):
            # 同编号内容必然一致（编号内容不可变）；仅刷新核实时间。
            if clear_error:
                self._conn.execute(
                    "UPDATE channel_states SET last_verified_at=?,"
                    " last_error=NULL WHERE channel_id=?",
                    (_now(), channel_id),
                )
            else:
                self._conn.execute(
                    "UPDATE channel_states SET last_verified_at=?"
                    " WHERE channel_id=?",
                    (_now(), channel_id),
                )
            return
        self._conn.execute(
            "UPDATE channel_states SET verified_number=?, verified_content=?,"
            " last_verified_at=? WHERE channel_id=?",
            (number, content, _now(), channel_id),
        )
        if clear_error:
            self._conn.execute(
                "UPDATE channel_states SET last_error=NULL WHERE channel_id=?",
                (channel_id,),
            )

    def _has_generation(self, channel_id: str, number: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM channel_generations WHERE channel_id=? AND number=?",
            (channel_id, number),
        ).fetchone() is not None

    def sync_once(
        self, channel_id: str,
        client_factory: Optional[Callable[[str], PartnerClient]] = None,
    ) -> Dict[str, Any]:
        """对单个渠道执行一轮“先核实、再补推”的同步。

        网络请求在库锁之外进行；每渠道独立锁保证同渠道同步不交错。
        任何网络异常都被收敛为状态里的 ``last_error``，不抛出。
        PUT 出现传输层异常（超时/断连，无法确认渠道是否已落库）时，
        会再做一轮 GET 核实：已落库则核实一致，未落库则重新补推。
        """
        factory = client_factory or self._new_client
        with self._sync_lock(channel_id):
            with self._lock:
                channel = self._channel_view(channel_id)
                state = self._state_row(channel_id)
                desired_number = int(state["desired_number"])
                self._conn.execute(
                    "UPDATE channel_states SET in_flight_number=?,"
                    " last_sync_at=? WHERE channel_id=?",
                    (desired_number, _now(), channel_id),
                )
            client = factory(channel["base_url"])
            try:
                self._sync_round(channel_id, client)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # 超时/断连无法确认渠道是否已落库：先留痕，再核实一轮决定补推。
                # 第二轮核实保留本轮的错误留痕，由下一次正常同步清除。
                self._record_error(channel_id, exc)
                try:
                    self._sync_round(channel_id, client, clear_error=False)
                except Exception as inner:
                    self._record_error(channel_id, inner)
            except _StaleRejection as exc:
                # PUT 被协议拒绝（旧编号/同号异内容）：立即再核实一轮。
                self._record_error(channel_id, exc)
                try:
                    self._sync_round(channel_id, client, clear_error=False)
                except Exception as inner:
                    self._record_error(channel_id, inner)
            except Exception as exc:
                self._record_error(channel_id, exc)
            finally:
                client.close()
                with self._lock:
                    self._conn.execute(
                        "UPDATE channel_states SET in_flight_number=NULL"
                        " WHERE channel_id=?",
                        (channel_id,),
                    )
            with self._lock:
                return self._status_locked(channel_id)

    def _sync_round(self, channel_id: str, client: PartnerClient,
                    clear_error: bool = True) -> None:
        # 1) 先读取合作方实际保存的目录（处理“超时但已更新”的情形）。
        observed = client.get_catalog()
        observed_number = int(observed["number"])
        observed_content = canonical_entries(observed["entries"])
        with self._lock:
            self._record_verified(
                channel_id, observed_number, observed_content,
                clear_error=clear_error,
            )
            state = self._state_row(channel_id)
            desired_number = int(state["desired_number"])
            if desired_number == int(state["verified_number"]):
                return  # 渠道已经持有当前目标（含同号同内容重放后的核实）
            desired_content = self._generation_content(
                channel_id, desired_number
            )
            payload = json.loads(desired_content)
        # 2) 推送当前目标编号的完整目录；同号同内容可安全重放。
        saved = client.put_catalog(desired_number, payload)
        with self._lock:
            # 只推送当前目标编号，渠道成功保存的编号本地必有对应不可变内容。
            # 不清除 last_error：传输层若曾出现超时，留痕应保留到下一轮 GET。
            self._record_verified(
                channel_id, saved,
                self._generation_content(channel_id, saved),
                clear_error=False,
            )

    def _record_error(self, channel_id: str, exc: Exception) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE channel_states SET last_error=?, last_sync_at=?"
                " WHERE channel_id=?",
                (f"{type(exc).__name__}: {exc}", _now(), channel_id),
            )

    def sync_all(self, max_workers: int = 8) -> List[Dict[str, Any]]:
        """并行跟进所有渠道：一个渠道失联不阻塞其他渠道。"""
        with self._lock:
            ids = [
                r["channel_id"]
                for r in self._conn.execute(
                    "SELECT channel_id FROM channels ORDER BY channel_id"
                )
            ]
        if not ids:
            return []
        results: List[Dict[str, Any]] = []
        threads: List[threading.Thread] = []
        result_lock = threading.Lock()

        def worker(cid: str) -> None:
            status = self.sync_once(cid)
            with result_lock:
                results.append(status)

        # 有界线程池，避免渠道数量极大时线程爆炸
        slots = threading.Semaphore(max_workers)

        def bounded(cid: str) -> None:
            with slots:
                worker(cid)

        for cid in ids:
            t = threading.Thread(target=bounded, args=(cid,), daemon=True)
            threads.append(t)
            t.start()
        for t in threads:
            t.join()
        return sorted(results, key=lambda s: s["channel_id"])

    # ------------------------------------------------------------------ #
    # 后台自动跟进：许可开始/到期、撤销、切版
    # ------------------------------------------------------------------ #
    def start_worker(self, interval_seconds: float = 1.0) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker_stop.clear()

        def loop() -> None:
            while not self._worker_stop.is_set():
                try:
                    with self._lock:
                        ids = [
                            r["channel_id"]
                            for r in self._conn.execute(
                                "SELECT channel_id FROM channels"
                            )
                        ]
                    for cid in ids:
                        try:
                            self.refresh_channel(cid)
                        except Exception:
                            pass
                        try:
                            self.sync_once(cid)
                        except Exception:
                            pass
                        if self._worker_stop.is_set():
                            break
                except Exception:
                    pass
                # 可被许可/切版事件立即唤醒，也按间隔轮询处理许可起止。
                self._wakeup.wait(timeout=interval_seconds)
                self._wakeup.clear()

        self._worker = threading.Thread(
            target=loop, name="distribution-worker", daemon=True
        )
        self._worker.start()

    def stop_worker(self) -> None:
        self._worker_stop.set()
        self._wakeup.set()
        if self._worker is not None:
            self._worker.join(timeout=5)
        self._worker = None

    def notify(self) -> None:
        """许可变更/切版后唤醒后台跟进。"""
        self._wakeup.set()
