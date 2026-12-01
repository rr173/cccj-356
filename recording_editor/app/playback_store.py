"""跨版本续播的持久化服务。

与 :class:`app.store.Store` 共用同一个 SQLite 连接与可重入锁：

* 切版、开会话、上报、标记待重听都在 ``BEGIN IMMEDIATE`` 事务中完成，
  服务端按锁顺序串行化，任一并发结果都是某一种合法先后顺序；
* 全部状态只在 SQLite，进程重启后仍能接受旧会话的合法补报；
* 上报按 (会话, 上报编号) 幂等：原样重送只生效一次，换内容返回 409；
* 切版/建节目/重听按请求编号幂等（重听重送若重复落点会错误地压过
  两次操作之间开启的会话，因此必须去重）。

所有映射都只在半开区间上运算，不逐采样展开。
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .intervals import merge_intervals, validate_half_open
from .playback import (
    Correspondence,
    Interval,
    earliest_unlistened,
    effective_listened,
    listened_length,
    map_through_revisions,
    pending_relisten,
    validate_correspondence,
)
from .store import Store, _now, canonical_payload

SCHEMA = """
CREATE TABLE IF NOT EXISTS programs (
    program_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    current_revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS program_revisions (
    program_id INTEGER NOT NULL,
    revision_no INTEGER NOT NULL,
    publication_id INTEGER NOT NULL,
    total_samples INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (program_id, revision_no)
);
CREATE TABLE IF NOT EXISTS program_transitions (
    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
    program_id INTEGER NOT NULL,
    from_revision INTEGER NOT NULL,
    to_revision INTEGER NOT NULL,
    groups TEXT NOT NULL,
    request_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (program_id, from_revision)
);
CREATE TABLE IF NOT EXISTS listening_sessions (
    session_id TEXT PRIMARY KEY,
    program_id INTEGER NOT NULL,
    listener_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_listener
    ON listening_sessions(program_id, listener_id);
CREATE TABLE IF NOT EXISTS listening_reports (
    session_id TEXT NOT NULL,
    report_no TEXT NOT NULL,
    payload TEXT NOT NULL,
    ranges TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, report_no)
);
CREATE TABLE IF NOT EXISTS relisten_marks (
    mark_id INTEGER PRIMARY KEY AUTOINCREMENT,
    program_id INTEGER NOT NULL,
    listener_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    ranges TEXT NOT NULL,
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (program_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_marks_listener
    ON relisten_marks(program_id, listener_id);
CREATE TABLE IF NOT EXISTS playback_idempotency (
    scope TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, idem_key)
);
CREATE TABLE IF NOT EXISTS playback_clock (
    id INTEGER PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


class PlaybackConflict(Exception):
    """同一业务编号重送但内容不同，或上报编号换内容。"""


class StaleProgramRevision(PlaybackConflict):
    """请求所见的节目版号已过期。"""


class PlaybackNotFound(Exception):
    """节目 / 发布 / 会话不存在。"""


def _ranges_json(ranges: Sequence[Interval]) -> List[List[int]]:
    return [[int(s), int(e)] for s, e in ranges]


def _groups_json(groups: Sequence[Correspondence]) -> List[Dict[str, int]]:
    # 组的排列顺序不影响语义，规范化为按起点排序。
    return [
        g.to_json()
        for g in sorted(groups, key=lambda g: (g.source_start, g.target_start))
    ]


def _parse_ranges(raw: Sequence[Sequence[int]], total: int, label: str) -> List[Interval]:
    intervals: List[Interval] = []
    for item in raw:
        if len(item) != 2:
            raise ValueError(f"{label}的区间必须是 [start, end)")
        start, end = int(item[0]), int(item[1])
        validate_half_open(start, end)
        if end > total:
            raise ValueError(
                f"{label}区间 [{start}, {end}) 超出该版本总长 {total}"
            )
        intervals.append((start, end))
    if not intervals:
        raise ValueError(f"{label}至少需要一个区间")
    return merge_intervals(intervals)


class PlaybackStore:
    def __init__(self, store: Store):
        self.store = store
        self._conn = store._conn
        self._lock = store._lock
        self._conn.executescript(SCHEMA)
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM playback_clock WHERE id=1"
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO playback_clock(id, value) VALUES(1, 0)"
                )

    # ------------------------------------------------------------------ #
    # 事务 / 幂等 / 时钟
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

    def _allocate_seq(self) -> int:
        row = self._conn.execute(
            "SELECT value FROM playback_clock WHERE id=1"
        ).fetchone()
        value = int(row["value"]) + 1
        self._conn.execute(
            "UPDATE playback_clock SET value=? WHERE id=1", (value,)
        )
        return value

    def _idem(self, scope: str, key: str, payload: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT payload, response FROM playback_idempotency "
            "WHERE scope=? AND idem_key=?",
            (scope, key),
        ).fetchone()
        if row is None:
            return None
        if row["payload"] != payload:
            raise PlaybackConflict(
                f"编号 {key} 已用于不同内容的请求，拒绝重复编号"
            )
        return json.loads(row["response"])

    def _remember(
        self, scope: str, key: str, payload: str, response: Dict[str, Any]
    ) -> None:
        self._conn.execute(
            "INSERT INTO playback_idempotency"
            "(scope, idem_key, payload, response, created_at) VALUES(?,?,?,?,?)",
            (scope, key, payload, json.dumps(response), _now()),
        )

    # ------------------------------------------------------------------ #
    # 节目与版号
    # ------------------------------------------------------------------ #
    def _publication_total(self, publication_id: int) -> int:
        pub = self.store.get_publication(publication_id)
        if pub is None:
            raise PlaybackNotFound(f"发布编号 {publication_id} 不存在")
        return int(pub["snapshot"]["total_samples"])

    def _program_row(self, program_id: int):
        row = self._conn.execute(
            "SELECT * FROM programs WHERE program_id=?", (program_id,)
        ).fetchone()
        if row is None:
            raise PlaybackNotFound(f"节目 {program_id} 不存在")
        return row

    def _revision_total(self, program_id: int, revision_no: int) -> int:
        row = self._conn.execute(
            "SELECT total_samples FROM program_revisions "
            "WHERE program_id=? AND revision_no=?",
            (program_id, revision_no),
        ).fetchone()
        if row is None:  # pragma: no cover - 内部一致性防御
            raise PlaybackNotFound(
                f"节目 {program_id} 不存在版号 {revision_no}"
            )
        return int(row["total_samples"])

    def _program_view(self, row) -> Dict[str, Any]:
        current = int(row["current_revision"])
        rev = self._conn.execute(
            "SELECT publication_id, total_samples FROM program_revisions "
            "WHERE program_id=? AND revision_no=?",
            (row["program_id"], current),
        ).fetchone()
        return {
            "program_id": row["program_id"],
            "name": row["name"],
            "created_at": row["created_at"],
            "current_revision": current,
            "publication_id": rev["publication_id"],
            "total_samples": int(rev["total_samples"]),
        }

    def create_program(
        self, request_id: str, publication_id: int, name: Optional[str]
    ) -> Dict[str, Any]:
        payload = canonical_payload(
            {
                "request_id": request_id,
                "publication_id": publication_id,
                "name": name,
            }
        )

        def run():
            replay = self._idem("program", request_id, payload)
            if replay is not None:
                view = self._program_view(self._program_row(replay["program_id"]))
                view["duplicated"] = True
                return view

            total = self._publication_total(publication_id)
            now = _now()
            display_name = name or f"节目 {publication_id}"
            cur = self._conn.execute(
                "INSERT INTO programs(name, created_at, current_revision)"
                " VALUES(?,?,1)",
                (display_name, now),
            )
            program_id = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO program_revisions"
                "(program_id, revision_no, publication_id, total_samples, created_at)"
                " VALUES(?,1,?,?,?)",
                (program_id, publication_id, total, now),
            )
            self._remember("program", request_id, payload, {"program_id": program_id})
            view = self._program_view(
                self._conn.execute(
                    "SELECT * FROM programs WHERE program_id=?", (program_id,)
                ).fetchone()
            )
            view["duplicated"] = False
            return view

        return self._write(run)

    def switch_revision(
        self,
        program_id: int,
        request_id: str,
        seen_revision: int,
        target_publication_id: int,
        groups: Sequence[Correspondence],
    ) -> Dict[str, Any]:
        normalized_groups = _groups_json(groups)
        payload = canonical_payload(
            {
                "request_id": request_id,
                "program_id": program_id,
                "seen_revision": seen_revision,
                "target_publication_id": target_publication_id,
                "groups": normalized_groups,
            }
        )

        def run():
            replay = self._idem("switch", request_id, payload)
            if replay is not None:
                view = self.program_detail(program_id)
                view["switched_to_revision"] = replay["revision"]
                view["duplicated"] = True
                return view

            program = self._program_row(program_id)
            current = int(program["current_revision"])
            if seen_revision != current:
                raise StaleProgramRevision(
                    f"所见节目版号 v{seen_revision} 已过期，当前版为 v{current}"
                )
            old_total = self._revision_total(program_id, current)
            new_total = self._publication_total(target_publication_id)
            validated = validate_correspondence(groups, old_total, new_total)

            new_revision = current + 1
            now = _now()
            self._conn.execute(
                "INSERT INTO program_revisions"
                "(program_id, revision_no, publication_id, total_samples, created_at)"
                " VALUES(?,?,?,?,?)",
                (program_id, new_revision, target_publication_id, new_total, now),
            )
            self._conn.execute(
                "INSERT INTO program_transitions"
                "(program_id, from_revision, to_revision, groups, request_id, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (
                    program_id,
                    current,
                    new_revision,
                    json.dumps(_groups_json(validated)),
                    request_id,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE programs SET current_revision=? WHERE program_id=?",
                (new_revision, program_id),
            )
            response = {
                "program_id": program_id,
                "from_revision": current,
                "revision": new_revision,
                "publication_id": target_publication_id,
                "total_samples": new_total,
            }
            self._remember("switch", request_id, payload, response)
            view = self.program_detail(program_id)
            view["from_revision"] = current
            view["switched_to_revision"] = new_revision
            view["duplicated"] = False
            return view

        return self._write(run)

    def list_programs(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM programs ORDER BY program_id"
            ).fetchall()
            return [self._program_view(r) for r in rows]

    def program_detail(self, program_id: int) -> Dict[str, Any]:
        with self._lock:
            row = self._program_row(program_id)
            view = self._program_view(row)
            view["revisions"] = [
                {
                    "revision": r["revision_no"],
                    "publication_id": r["publication_id"],
                    "total_samples": int(r["total_samples"]),
                    "created_at": r["created_at"],
                }
                for r in self._conn.execute(
                    "SELECT * FROM program_revisions WHERE program_id=? "
                    "ORDER BY revision_no",
                    (program_id,),
                ).fetchall()
            ]
            view["transitions"] = [
                {
                    "from_revision": r["from_revision"],
                    "to_revision": r["to_revision"],
                    "groups": json.loads(r["groups"]),
                    "created_at": r["created_at"],
                }
                for r in self._conn.execute(
                    "SELECT * FROM program_transitions WHERE program_id=? "
                    "ORDER BY from_revision",
                    (program_id,),
                ).fetchall()
            ]
            return view

    def _chain(
        self, program_id: int, from_revision: int, to_revision: int
    ) -> List[List[Correspondence]]:
        """取 from_revision -> to_revision 的逐次切版对应关系。"""
        if from_revision >= to_revision:
            return []
        rows = self._conn.execute(
            "SELECT * FROM program_transitions WHERE program_id=? "
            "AND from_revision>=? AND from_revision<? ORDER BY from_revision",
            (program_id, from_revision, to_revision),
        ).fetchall()
        expected = list(range(from_revision, to_revision))
        actual = [int(r["from_revision"]) for r in rows]
        if actual != expected:  # pragma: no cover - 内部一致性防御
            raise PlaybackConflict(
                f"节目 {program_id} 的切版链 v{from_revision}->v{to_revision} 不完整"
            )
        return [
            [Correspondence.from_json(g) for g in json.loads(r["groups"])]
            for r in rows
        ]

    # ------------------------------------------------------------------ #
    # 收听会话
    # ------------------------------------------------------------------ #
    def _session_row(self, session_id: str):
        row = self._conn.execute(
            "SELECT * FROM listening_sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is None:
            raise PlaybackNotFound(f"收听会话 {session_id} 不存在")
        return row

    def _session_view(self, row) -> Dict[str, Any]:
        total = self._revision_total(int(row["program_id"]), int(row["base_revision"]))
        return {
            "session_id": row["session_id"],
            "program_id": int(row["program_id"]),
            "listener_id": row["listener_id"],
            "program_revision": int(row["base_revision"]),
            "total_samples": total,
            "seq": int(row["seq"]),
            "created_at": row["created_at"],
        }

    def open_session(self, program_id: int, listener_id: str) -> Dict[str, Any]:
        def run():
            program = self._program_row(program_id)
            seq = self._allocate_seq()
            session_id = uuid.uuid4().hex
            now = _now()
            self._conn.execute(
                "INSERT INTO listening_sessions"
                "(session_id, program_id, listener_id, base_revision, seq, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (
                    session_id,
                    program_id,
                    listener_id,
                    int(program["current_revision"]),
                    seq,
                    now,
                ),
            )
            return self._session_view(self._session_row(session_id))

        return self._write(run)

    def get_session(self, program_id: int, session_id: str) -> Dict[str, Any]:
        with self._lock:
            row = self._session_row(session_id)
            if int(row["program_id"]) != program_id:
                raise PlaybackNotFound(f"会话 {session_id} 不属于节目 {program_id}")
            return self._session_view(row)

    def submit_report(
        self,
        program_id: int,
        session_id: str,
        report_no: str,
        ranges: Sequence[Sequence[int]],
    ) -> Dict[str, Any]:
        def run():
            row = self._session_row(session_id)
            if int(row["program_id"]) != program_id:
                raise PlaybackNotFound(
                    f"会话 {session_id} 不属于节目 {program_id}"
                )
            base_revision = int(row["base_revision"])
            base_total = self._revision_total(program_id, base_revision)
            # 上报始终按会话所见版本解释。
            normalized = _parse_ranges(ranges, base_total, "上报")
            payload = canonical_payload(
                {
                    "session_id": session_id,
                    "report_no": report_no,
                    "ranges": _ranges_json(normalized),
                }
            )
            existing = self._conn.execute(
                "SELECT payload FROM listening_reports "
                "WHERE session_id=? AND report_no=?",
                (session_id, report_no),
            ).fetchone()
            if existing is not None:
                if existing["payload"] != payload:
                    raise PlaybackConflict(
                        f"会话 {session_id} 的上报编号 {report_no} 已用于不同内容"
                    )
                return {
                    "session_id": session_id,
                    "report_no": report_no,
                    "duplicated": True,
                    "program_revision": base_revision,
                    "ranges": _ranges_json(normalized),
                    "session": self._session_view(row),
                }

            self._conn.execute(
                "INSERT INTO listening_reports"
                "(session_id, report_no, payload, ranges, created_at)"
                " VALUES(?,?,?,?,?)",
                (session_id, report_no, payload, json.dumps(_ranges_json(normalized)), _now()),
            )
            return {
                "session_id": session_id,
                "report_no": report_no,
                "duplicated": False,
                "program_revision": base_revision,
                "ranges": _ranges_json(normalized),
                "session": self._session_view(row),
            }

        return self._write(run)

    # ------------------------------------------------------------------ #
    # 标记待重听
    # ------------------------------------------------------------------ #
    def mark_relisten(
        self,
        program_id: int,
        request_id: str,
        listener_id: str,
        seen_revision: int,
        ranges: Sequence[Sequence[int]],
    ) -> Dict[str, Any]:
        payload = canonical_payload(
            {
                "request_id": request_id,
                "program_id": program_id,
                "listener_id": listener_id,
                "revision": seen_revision,
                "ranges": _ranges_json(ranges),
            }
        )

        def run():
            replay = self._idem("relisten", request_id, payload)
            if replay is not None:
                return {**replay, "duplicated": True}

            program = self._program_row(program_id)
            current = int(program["current_revision"])
            if seen_revision != current:
                raise StaleProgramRevision(
                    f"所见节目版号 v{seen_revision} 已过期，当前版为 v{current}"
                )
            total = self._revision_total(program_id, current)
            normalized = _parse_ranges(ranges, total, "待重听")
            seq = self._allocate_seq()
            now = _now()
            cur = self._conn.execute(
                "INSERT INTO relisten_marks"
                "(program_id, listener_id, request_id, base_revision, ranges, seq, created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    program_id,
                    listener_id,
                    request_id,
                    current,
                    json.dumps(_ranges_json(normalized)),
                    seq,
                    now,
                ),
            )
            mark = {
                "mark_id": int(cur.lastrowid),
                "program_id": program_id,
                "listener_id": listener_id,
                "program_revision": current,
                "ranges": _ranges_json(normalized),
                "created_at": now,
            }
            self._remember("relisten", request_id, payload, mark)
            return {**mark, "duplicated": False}

        return self._write(run)

    # ------------------------------------------------------------------ #
    # 听众查询
    # ------------------------------------------------------------------ #
    def listener_state(self, program_id: int, listener_id: str) -> Dict[str, Any]:
        with self._lock:
            program = self._program_row(program_id)
            current = int(program["current_revision"])
            total = self._revision_total(program_id, current)

            sessions = self._conn.execute(
                "SELECT * FROM listening_sessions WHERE program_id=? "
                "AND listener_id=? ORDER BY seq",
                (program_id, listener_id),
            ).fetchall()

            reports: List[Tuple[int, List[Interval]]] = []
            session_views: List[Dict[str, Any]] = []
            for session in sessions:
                base_revision = int(session["base_revision"])
                raw: List[Interval] = []
                report_rows = self._conn.execute(
                    "SELECT ranges FROM listening_reports WHERE session_id=? "
                    "ORDER BY report_no",
                    (session["session_id"],),
                ).fetchall()
                for report in report_rows:
                    raw.extend(
                        (int(s), int(e)) for s, e in json.loads(report["ranges"])
                    )
                base_total = self._revision_total(program_id, base_revision)
                # 同一会话的多份上报先在会话所见版本上取并集，再沿切版映射。
                merged_at_base = merge_intervals(raw)
                mapped = map_through_revisions(
                    self._chain(program_id, base_revision, current),
                    merged_at_base,
                )
                reports.append((int(session["seq"]), mapped))
                session_views.append(
                    {
                        **self._session_view(session),
                        "report_count": len(report_rows),
                        "reported_ranges": _ranges_json(merged_at_base),
                        "listened_on_current": _ranges_json(mapped),
                        "listened_samples": listened_length(mapped),
                    }
                )

            marks: List[Tuple[int, List[Interval]]] = []
            mark_views: List[Dict[str, Any]] = []
            for mark in self._conn.execute(
                "SELECT * FROM relisten_marks WHERE program_id=? "
                "AND listener_id=? ORDER BY seq",
                (program_id, listener_id),
            ).fetchall():
                base_revision = int(mark["base_revision"])
                ranges_at_base = [
                    (int(s), int(e)) for s, e in json.loads(mark["ranges"])
                ]
                mapped = map_through_revisions(
                    self._chain(program_id, base_revision, current),
                    ranges_at_base,
                )
                marks.append((int(mark["seq"]), mapped))
                mark_views.append(
                    {
                        "mark_id": mark["mark_id"],
                        "request_id": mark["request_id"],
                        "program_revision": base_revision,
                        "ranges": _ranges_json(ranges_at_base),
                        "ranges_on_current": _ranges_json(mapped),
                        "created_at": mark["created_at"],
                    }
                )

            listened = effective_listened(reports, marks, total)
            earliest = earliest_unlistened(listened, total)
            pending = pending_relisten(marks, listened)
            return {
                "program_id": program_id,
                "listener_id": listener_id,
                "program_revision": current,
                "total_samples": total,
                "listened": _ranges_json(listened),
                "listened_samples": listened_length(listened),
                "earliest_unlistened": earliest,
                "completed": earliest is None,
                "pending_relisten": _ranges_json(pending),
                "sessions": session_views,
                "marks": mark_views,
            }
