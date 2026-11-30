"""收益结算持久化服务。

与 :class:`app.store.Store` 共用同一个 SQLite 连接与可重入锁：

* 所有写操作都在 ``BEGIN IMMEDIATE`` 事务中完成，服务端串行化并发更正、
  开单与回执，任一并发结果都是某一种合法先后顺序；
* 状态只存数据库，进程重启后从表里重新计算，不依赖内存缓存；
* 到账、开单、终态回执都按流水号/单号做幂等：同号同内容只生效一次，
  同号换内容返回 409。

金额一律为整数分。所有权属与分账都在区间上运算，不逐采样展开。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .settlement import (
    UNCLAIMED_ID,
    OwnershipSpan,
    Share,
    apply_batch,
    iter_piece_sources,
    split_payment,
    validate_batch,
)
from .store import Store, _now, canonical_payload

SCHEMA = """
CREATE TABLE IF NOT EXISTS ownership_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    batch TEXT NOT NULL,
    spans_after TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ownership_spans (
    span_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    shares TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ownership_source
    ON ownership_spans(source_id, start);
CREATE TABLE IF NOT EXISTS payments (
    payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_no TEXT NOT NULL UNIQUE,
    publication_id INTEGER NOT NULL,
    publication_version INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    split_revision_id INTEGER
);
CREATE TABLE IF NOT EXISTS payment_splits (
    payment_id INTEGER NOT NULL,
    holder_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    PRIMARY KEY (payment_id, holder_id)
);
CREATE TABLE IF NOT EXISTS payment_split_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id INTEGER NOT NULL,
    revision_id INTEGER,
    holder_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payouts (
    payout_id INTEGER PRIMARY KEY AUTOINCREMENT,
    payout_no TEXT NOT NULL UNIQUE,
    holder_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    status TEXT NOT NULL CHECK(status IN ('pending', 'succeeded', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payout_holder ON payouts(holder_id, status);
CREATE TABLE IF NOT EXISTS payout_receipts (
    payout_no TEXT PRIMARY KEY,
    receipt_no TEXT NOT NULL UNIQUE,
    result TEXT NOT NULL CHECK(result IN ('success', 'failed')),
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlement_idempotency (
    scope TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, idem_key)
);
"""


class SettlementConflict(Exception):
    """同一业务编号重送但内容不同。"""


class SettlementNotFound(Exception):
    """引用的到账/打款单/发布不存在。"""


class InsufficientFunds(Exception):
    """可付金额或全局可用现金不足。"""

    def __init__(self, message: str, details: Dict[str, Any]):
        super().__init__(message)
        self.details = details


_SUCCESS_RESULTS = {"success", "succeeded", "ok", "successful"}
_FAILED_RESULTS = {"failed", "failure", "fail"}


def normalize_result(value: str) -> str:
    result = value.strip().lower()
    if result in _SUCCESS_RESULTS:
        return "success"
    if result in _FAILED_RESULTS:
        return "failed"
    raise ValueError("回执结果必须是 success 或 failed")


def _signed(body: Mapping[str, Any]) -> str:
    """请求内容的完整指纹：内容规范化串 + SHA-256 摘要。

    摘要同时落库，便于财务侧核对“这条幂等记录确实对应这份原始内容”；
    任何字段变化（包括到账金额、收款人、结果）都会改变指纹。
    """
    canonical = canonical_payload(body)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return canonical_payload({"body": body, "sha256": digest})


def _spans_to_json(spans: Mapping[str, Sequence[OwnershipSpan]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for source_id in sorted(spans):
        for span in sorted(spans[source_id], key=lambda s: (s.start, s.end)):
            out.append(
                {
                    "source_id": span.source_id,
                    "start": span.start,
                    "end": span.end,
                    "shares": [
                        {"holder_id": sh.holder_id, "basis_points": sh.basis_points}
                        for sh in sorted(span.shares, key=lambda s: s.holder_id)
                    ],
                }
            )
    return out


def _batch_json(spans: Sequence[OwnershipSpan]) -> List[Dict[str, Any]]:
    """批次规范化表示：按音源、起点排序，与提交顺序无关。"""
    grouped: Dict[str, List[OwnershipSpan]] = {}
    for span in spans:
        grouped.setdefault(span.source_id, []).append(span)
    return _spans_to_json(grouped)


class SettlementStore:
    def __init__(self, store: Store):
        self.store = store
        self._conn = store._conn
        self._lock = store._lock
        self._conn.executescript(SCHEMA)
        # 纠正可能因进程在“重算分账”中途退出而残留的不一致分账：
        # 分账只能由到账或权属更正产生，启动时按已落定的最新权属重算一遍。
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                self._reallocate_payments(
                    self._current_spans(), revision_id=None, now=_now()
                )
                self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------ #
    # 事务与读取辅助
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
        """幂等命中返回首次结果；同号不同内容抛 SettlementConflict。

        未命中返回 None。调用方随后必须用同一个 payload 调 ``_remember``。
        """
        row = self._conn.execute(
            "SELECT payload, response FROM settlement_idempotency "
            "WHERE scope=? AND idem_key=?",
            (scope, key),
        ).fetchone()
        if row is None:
            return None
        if row["payload"] != payload:
            raise SettlementConflict(
                f"编号 {key} 已用于不同内容的请求，拒绝重复编号"
            )
        return json.loads(row["response"])

    def _remember(
        self, scope: str, key: str, payload: str, response: Dict[str, Any]
    ) -> None:
        self._conn.execute(
            "INSERT INTO settlement_idempotency"
            "(scope, idem_key, payload, response, created_at) VALUES(?,?,?,?,?)",
            (scope, key, payload, json.dumps(response), _now()),
        )

    def _current_spans(self) -> Dict[str, List[OwnershipSpan]]:
        result: Dict[str, List[OwnershipSpan]] = {}
        for row in self._conn.execute(
            "SELECT source_id, start, end, shares FROM ownership_spans"
        ):
            shares = tuple(
                Share(str(sh["holder_id"]), int(sh["basis_points"]))
                for sh in json.loads(row["shares"])
            )
            result.setdefault(row["source_id"], []).append(
                OwnershipSpan(row["source_id"], row["start"], row["end"], shares)
            )
        for spans in result.values():
            spans.sort(key=lambda s: (s.start, s.end))
        return result

    def _payment_row(self, payment_id: int) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM payments WHERE payment_id=?", (payment_id,)
        ).fetchone()
        if row is None:  # pragma: no cover - 数据库一致性防御
            raise SettlementNotFound("到账记录不存在")
        return row

    def _splits_of(self, payment_id: int) -> Dict[str, int]:
        return {
            r["holder_id"]: int(r["amount_cents"])
            for r in self._conn.execute(
                "SELECT holder_id, amount_cents FROM payment_splits "
                "WHERE payment_id=? ORDER BY holder_id",
                (payment_id,),
            )
        }

    def _payment_view(
        self, row: sqlite3.Row, include_history: bool = False
    ) -> Dict[str, Any]:
        splits = self._splits_of(row["payment_id"])
        allocations = [
            {"holder_id": holder_id, "amount_cents": cents}
            for holder_id, cents in sorted(splits.items())
            if holder_id != UNCLAIMED_ID
        ]
        view: Dict[str, Any] = {
            "transaction_no": row["transaction_no"],
            "publication_id": row["publication_id"],
            "publication_version": row["publication_version"],
            "amount_cents": row["amount_cents"],
            "created_at": row["created_at"],
            "split_revision_id": row["split_revision_id"],
            "split": {
                "allocations": allocations,
                "unclaimed_cents": splits.get(UNCLAIMED_ID, 0),
                "total_cents": row["amount_cents"],
            },
        }
        if include_history:
            history = []
            for h in self._conn.execute(
                "SELECT * FROM payment_split_history WHERE payment_id=? "
                "ORDER BY history_id",
                (row["payment_id"],),
            ):
                history.append(
                    {
                        "revision_id": h["revision_id"],
                        "holder_id": h["holder_id"],
                        "amount_cents": h["amount_cents"],
                        "created_at": h["created_at"],
                    }
                )
            view["split_history"] = history
        return view

    def _payout_view(self, row: sqlite3.Row) -> Dict[str, Any]:
        receipt = self._conn.execute(
            "SELECT receipt_no, result, received_at FROM payout_receipts "
            "WHERE payout_no=?",
            (row["payout_no"],),
        ).fetchone()
        return {
            "payout_no": row["payout_no"],
            "holder_id": row["holder_id"],
            "amount_cents": row["amount_cents"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "receipt": (
                {
                    "receipt_no": receipt["receipt_no"],
                    "result": receipt["result"],
                    "received_at": receipt["received_at"],
                }
                if receipt is not None
                else None
            ),
        }

    # ------------------------------------------------------------------ #
    # 权属登记 / 更正
    # ------------------------------------------------------------------ #
    def correct_ownership(
        self, request_id: str, spans: Sequence[OwnershipSpan]
    ) -> Dict[str, Any]:
        payload = _signed(
            {"request_id": request_id, "spans": _batch_json(spans)}
        )

        def run():
            replay = self._idem("ownership", request_id, payload)
            if replay is not None:
                rev = self._conn.execute(
                    "SELECT * FROM ownership_revisions WHERE revision_id=?",
                    (replay["revision_id"],),
                ).fetchone()
                latest = self._conn.execute(
                    "SELECT MAX(revision_id) AS m FROM ownership_revisions"
                ).fetchone()["m"]
                return {
                    "request_id": request_id,
                    "revision_id": replay["revision_id"],
                    "duplicated": True,
                    "spans": json.loads(rev["spans_after"]),
                    "created_at": rev["created_at"],
                    "current_revision_id": latest,
                }

            validate_batch(spans)
            before = self._current_spans()
            after = apply_batch(before, spans)
            now = _now()
            after_json = _spans_to_json(after)
            cur = self._conn.execute(
                "INSERT INTO ownership_revisions"
                "(request_id, created_at, batch, spans_after) VALUES(?,?,?,?)",
                (
                    request_id,
                    now,
                    json.dumps(_batch_json(spans)),
                    json.dumps(after_json),
                ),
            )
            revision_id = int(cur.lastrowid)

            self._conn.execute("DELETE FROM ownership_spans")
            for item in after_json:
                self._conn.execute(
                    "INSERT INTO ownership_spans(source_id, start, end, shares) "
                    "VALUES(?,?,?,?)",
                    (
                        item["source_id"],
                        item["start"],
                        item["end"],
                        json.dumps(item["shares"]),
                    ),
                )

            self._reallocate_payments(after, revision_id, now)
            response = {"revision_id": revision_id}
            self._remember("ownership", request_id, payload, response)
            return {
                "request_id": request_id,
                "revision_id": revision_id,
                "duplicated": False,
                "spans": after_json,
                "created_at": now,
                "current_revision_id": revision_id,
            }

        return self._write(run)

    def _reallocate_payments(
        self,
        ownership: Mapping[str, Sequence[OwnershipSpan]],
        revision_id: Optional[int],
        now: str,
    ) -> None:
        """权属更正后重算所有已登记到账；只改分账，不动打款单。"""
        snapshots: Dict[int, Tuple[int, List[Tuple[str, int, int]]]] = {}
        payments = self._conn.execute(
            "SELECT * FROM payments ORDER BY payment_id"
        ).fetchall()
        for payment in payments:
            pub_id = payment["publication_id"]
            if pub_id not in snapshots:
                pub = self.store.get_publication(pub_id)
                if pub is None:  # pragma: no cover - 外键约束下不应发生
                    continue
                snapshot = pub["snapshot"]
                snapshots[pub_id] = (
                    int(snapshot["total_samples"]),
                    iter_piece_sources(snapshot["pieces"]),
                )
            total, pieces = snapshots[pub_id]
            result = split_payment(
                int(payment["amount_cents"]), total, pieces, ownership
            )
            new_map = dict(result.allocations)
            if result.unclaimed_cents:
                new_map[UNCLAIMED_ID] = result.unclaimed_cents
            old_map = {
                hid: cents
                for hid, cents in self._splits_of(payment["payment_id"]).items()
                if cents
            }
            if new_map == old_map:
                continue
            self._record_split(
                int(payment["payment_id"]), result, revision_id, now
            )
            self._conn.execute(
                "UPDATE payments SET split_revision_id=? WHERE payment_id=?",
                (revision_id, payment["payment_id"]),
            )

    def _record_split(
        self,
        payment_id: int,
        result,
        revision_id: Optional[int],
        now: str,
    ) -> None:
        """整体替换某笔到账的当前分账，并逐条写入分账历史。

        旧分账从不清空历史：``payment_split_history`` 里保留每一次重算结果，
        财务可以据此复核“这笔到账当时算给了谁”。
        """
        self._conn.execute(
            "DELETE FROM payment_splits WHERE payment_id=?", (payment_id,)
        )
        entries = sorted(result.allocations.items())
        if result.unclaimed_cents:
            entries.append((UNCLAIMED_ID, result.unclaimed_cents))
        for holder_id, cents in entries:
            self._conn.execute(
                "INSERT INTO payment_splits(payment_id, holder_id, amount_cents)"
                " VALUES(?,?,?)",
                (payment_id, holder_id, cents),
            )
            self._conn.execute(
                "INSERT INTO payment_split_history"
                "(payment_id, revision_id, holder_id, amount_cents, created_at)"
                " VALUES(?,?,?,?,?)",
                (payment_id, revision_id, holder_id, cents, now),
            )

    def current_ownership(self) -> Dict[str, Any]:
        with self._lock:
            spans = self._current_spans()
            latest = self._conn.execute(
                "SELECT * FROM ownership_revisions ORDER BY revision_id DESC LIMIT 1"
            ).fetchone()
        return {
            "revision_id": latest["revision_id"] if latest else None,
            "created_at": latest["created_at"] if latest else None,
            "spans": _spans_to_json(spans),
        }

    def list_ownership_revisions(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ownership_revisions ORDER BY revision_id"
            ).fetchall()
        return [
            {
                "revision_id": r["revision_id"],
                "request_id": r["request_id"],
                "created_at": r["created_at"],
                "batch": json.loads(r["batch"]),
                "spans_after": json.loads(r["spans_after"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ #
    # 到账登记
    # ------------------------------------------------------------------ #
    def register_payment(
        self, transaction_no: str, publication_id: int, amount_cents: int
    ) -> Dict[str, Any]:
        payload = _signed(
            {
                "transaction_no": transaction_no,
                "publication_id": publication_id,
                "amount_cents": amount_cents,
            }
        )

        def run():
            replay = self._idem("payment", transaction_no, payload)
            if replay is not None:
                row = self._payment_row(replay["payment_id"])
                view = self._payment_view(row)
                view["duplicated"] = True
                return view

            pub = self.store.get_publication(publication_id)
            if pub is None:
                raise SettlementNotFound(f"发布编号 {publication_id} 不存在")
            snapshot = pub["snapshot"]
            total = int(snapshot["total_samples"])
            pieces = iter_piece_sources(snapshot["pieces"])
            if total <= 0 or not pieces:
                raise ValueError("空发布不能登记到账")

            ownership = self._current_spans()
            # 到账时只按该发布快照分账；后续更正由
            # ``_reallocate_payments`` 重算，并保留历史分账。
            result = split_payment(amount_cents, total, pieces, ownership)
            now = _now()
            cur = self._conn.execute(
                "INSERT INTO payments(transaction_no, publication_id,"
                " publication_version, amount_cents, created_at)"
                " VALUES(?,?,?,?,?)",
                (
                    transaction_no,
                    publication_id,
                    int(pub["version"]),
                    amount_cents,
                    now,
                ),
            )
            payment_id = int(cur.lastrowid)
            self._record_split(payment_id, result, None, now)
            self._remember("payment", transaction_no, payload, {"payment_id": payment_id})
            view = self._payment_view(self._payment_row(payment_id))
            view["duplicated"] = False
            return view

        return self._write(run)

    def get_payment(self, transaction_no: str) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE transaction_no=?", (transaction_no,)
            ).fetchone()
            if row is None:
                raise SettlementNotFound(f"到账流水号 {transaction_no} 不存在")
            return self._payment_view(row, include_history=True)

    def list_payments(self, publication_id: Optional[int] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if publication_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM payments ORDER BY payment_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM payments WHERE publication_id=? ORDER BY payment_id",
                    (publication_id,),
                ).fetchall()
            return [self._payment_view(r) for r in rows]

    # ------------------------------------------------------------------ #
    # 打款单与回执
    # ------------------------------------------------------------------ #
    def create_payout(
        self, payout_no: str, holder_id: str, amount_cents: int
    ) -> Dict[str, Any]:
        if holder_id == UNCLAIMED_ID:
            raise ValueError("待认领款不能开单")
        if amount_cents <= 0:
            raise ValueError("打款金额必须为正整数分")
        payload = _signed(
            {"payout_no": payout_no, "holder_id": holder_id, "amount_cents": amount_cents}
        )

        def run():
            replay = self._idem("payout", payout_no, payload)
            if replay is not None:
                row = self._conn.execute(
                    "SELECT * FROM payouts WHERE payout_no=?", (payout_no,)
                ).fetchone()
                if row is None:  # pragma: no cover
                    raise SettlementConflict(f"打款单号 {payout_no} 状态异常")
                view = self._payout_view(row)
                view["duplicated"] = True
                return view

            balances = self._balances_locked()
            holder = balances["holders"].get(holder_id, {})
            payable = int(holder.get("payable_cents", 0))
            available = int(balances["global"]["available_cash_cents"])
            if amount_cents > payable:
                raise InsufficientFunds(
                    f"权利人 {holder_id} 可付金额不足：可付 {payable} 分，"
                    f"申请 {amount_cents} 分",
                    {
                        "requested_cents": amount_cents,
                        "payable_cents": payable,
                        "available_cash_cents": available,
                    },
                )
            if amount_cents > available:
                raise InsufficientFunds(
                    f"全局可用现金不足：可用 {available} 分，申请 {amount_cents} 分",
                    {
                        "requested_cents": amount_cents,
                        "payable_cents": payable,
                        "available_cash_cents": available,
                    },
                )
            now = _now()
            self._conn.execute(
                "INSERT INTO payouts(payout_no, holder_id, amount_cents, status,"
                " created_at, updated_at) VALUES(?,?,?,'pending',?,?)",
                (payout_no, holder_id, amount_cents, now, now),
            )
            self._remember("payout", payout_no, payload, {"payout_no": payout_no})
            row = self._conn.execute(
                "SELECT * FROM payouts WHERE payout_no=?", (payout_no,)
            ).fetchone()
            view = self._payout_view(row)
            view["duplicated"] = False
            return view

        return self._write(run)

    def receive_receipt(
        self, payout_no: str, receipt_no: str, result: str
    ) -> Dict[str, Any]:
        normalized = normalize_result(result)
        payload = _signed(
            {"payout_no": payout_no, "receipt_no": receipt_no, "result": normalized}
        )

        def run():
            row = self._conn.execute(
                "SELECT * FROM payouts WHERE payout_no=?", (payout_no,)
            ).fetchone()
            if row is None:
                raise SettlementNotFound(f"打款单号 {payout_no} 不存在")
            replay = self._idem("receipt", payout_no, payload)
            if replay is not None:
                view = self._payout_view(
                    self._conn.execute(
                        "SELECT * FROM payouts WHERE payout_no=?", (payout_no,)
                    ).fetchone()
                )
                view["duplicated"] = True
                return view

            existing = self._conn.execute(
                "SELECT * FROM payout_receipts WHERE payout_no=?", (payout_no,)
            ).fetchone()
            if existing is not None:
                raise SettlementConflict(
                    f"打款单 {payout_no} 已有终态回执，拒绝不同内容的回执"
                )
            if row["status"] != "pending":
                raise SettlementConflict(
                    f"打款单 {payout_no} 已是终态 {row['status']}，拒绝重复处理"
                )
            other = self._conn.execute(
                "SELECT payout_no FROM payout_receipts WHERE receipt_no=?",
                (receipt_no,),
            ).fetchone()
            if other is not None:
                raise SettlementConflict(
                    f"银行回执编号 {receipt_no} 已用于打款单 {other['payout_no']}"
                )

            now = _now()
            self._conn.execute(
                "INSERT INTO payout_receipts(payout_no, receipt_no, result, received_at)"
                " VALUES(?,?,?,?)",
                (payout_no, receipt_no, normalized, now),
            )
            status = "succeeded" if normalized == "success" else "failed"
            self._conn.execute(
                "UPDATE payouts SET status=?, updated_at=? WHERE payout_no=?",
                (status, now, payout_no),
            )
            self._remember("receipt", payout_no, payload, {"payout_no": payout_no})
            view = self._payout_view(
                self._conn.execute(
                    "SELECT * FROM payouts WHERE payout_no=?", (payout_no,)
                ).fetchone()
            )
            view["duplicated"] = False
            return view

        return self._write(run)

    def get_payout(self, payout_no: str) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payouts WHERE payout_no=?", (payout_no,)
            ).fetchone()
            if row is None:
                raise SettlementNotFound(f"打款单号 {payout_no} 不存在")
            return self._payout_view(row)

    def list_payouts(
        self, holder_id: Optional[str] = None, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if holder_id is not None:
            clauses.append("holder_id=?")
            params.append(holder_id)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM payouts" + where + " ORDER BY payout_id", params
            ).fetchall()
            return [self._payout_view(r) for r in rows]

    # ------------------------------------------------------------------ #
    # 汇总
    # ------------------------------------------------------------------ #
    def _balances_locked(self) -> Dict[str, Any]:
        entitlement: Dict[str, int] = {}
        unclaimed_cents = 0
        for row in self._conn.execute(
            "SELECT holder_id, SUM(amount_cents) AS cents FROM payment_splits "
            "GROUP BY holder_id"
        ):
            if row["holder_id"] == UNCLAIMED_ID:
                unclaimed_cents = int(row["cents"])
            else:
                entitlement[row["holder_id"]] = int(row["cents"])

        in_flight: Dict[str, int] = {}
        paid: Dict[str, int] = {}
        totals = {"pending": 0, "succeeded": 0}
        for row in self._conn.execute(
            "SELECT holder_id, status, SUM(amount_cents) AS cents FROM payouts "
            "GROUP BY holder_id, status"
        ):
            cents = int(row["cents"])
            if row["status"] == "pending":
                in_flight[row["holder_id"]] = cents
                totals["pending"] += cents
            elif row["status"] == "succeeded":
                paid[row["holder_id"]] = cents
                totals["succeeded"] += cents

        received_row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS cents FROM payments"
        ).fetchone()
        received = int(received_row["cents"])

        holder_ids = sorted(set(entitlement) | set(in_flight) | set(paid))
        holders: Dict[str, Dict[str, Any]] = {}
        for holder_id in holder_ids:
            entitled = entitlement.get(holder_id, 0)
            flying = in_flight.get(holder_id, 0)
            settled = paid.get(holder_id, 0)
            payable = max(0, entitled - settled - flying)
            overpaid = max(0, settled - entitled)
            holders[holder_id] = {
                "holder_id": holder_id,
                "entitlement_cents": entitled,
                "in_flight_cents": flying,
                "paid_cents": settled,
                "payable_cents": payable,
                "overpaid_cents": overpaid,
            }

        available = received - totals["pending"] - totals["succeeded"]
        return {
            "holders": holders,
            "unclaimed_cents": unclaimed_cents,
            "global": {
                "received_cents": received,
                "in_flight_cents": totals["pending"],
                "paid_cents": totals["succeeded"],
                "available_cash_cents": available,
            },
        }

    def balances(self) -> Dict[str, Any]:
        with self._lock:
            data = self._balances_locked()
            data["holders"] = list(data["holders"].values())
            return data

    def _latest_ownership_revision(self) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM ownership_revisions ORDER BY revision_id DESC LIMIT 1"
        ).fetchone()

    def _ownership_projection(
        self, revision_id: Optional[int]
    ) -> Optional[Dict[str, Any]]:
        """某个权属修订版本的落库投影；不传则返回当前权属。

        ``ownership_revisions.spans_after`` 保存的是每次修订的完整快照，
        因此历史权属永远可查，不受后来更正影响。
        """
        if revision_id is None:
            return None
        row = self._conn.execute(
            "SELECT * FROM ownership_revisions WHERE revision_id=?", (revision_id,)
        ).fetchone()
        if row is None:
            raise SettlementNotFound(f"权属修订版本 {revision_id} 不存在")
        return {
            "revision_id": row["revision_id"],
            "created_at": row["created_at"],
            "batch": json.loads(row["batch"]),
            "spans": json.loads(row["spans_after"]),
        }

    def payment_snapshot_ownership(self, transaction_no: str) -> Dict[str, Any]:
        """查询某笔到账“当时/最新一次重算”所依据的权属快照。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE transaction_no=?", (transaction_no,)
            ).fetchone()
            if row is None:
                raise SettlementNotFound(f"到账流水号 {transaction_no} 不存在")
            if row["split_revision_id"] is not None:
                projection = self._ownership_projection(row["split_revision_id"])
            else:
                projection = self.current_ownership()
            projection["payment"] = {
                "transaction_no": row["transaction_no"],
                "publication_id": row["publication_id"],
                "amount_cents": row["amount_cents"],
                "split_revision_id": row["split_revision_id"],
            }
            return projection

    def ownership_projection(self, revision_id: int) -> Dict[str, Any]:
        """按修订版本号查询历史权属（旧修订永不被改写）。"""
        with self._lock:
            return self._ownership_projection(revision_id)

    def overview(self) -> Dict[str, Any]:
        with self._lock:
            data = self._balances_locked()
            data["holders"] = list(data["holders"].values())
            data["ownership"] = {
                "revision_id": None,
                "spans": _spans_to_json(self._current_spans()),
            }
            latest = self._conn.execute(
                "SELECT revision_id, created_at FROM ownership_revisions "
                "ORDER BY revision_id DESC LIMIT 1"
            ).fetchone()
            if latest is not None:
                data["ownership"]["revision_id"] = latest["revision_id"]
                data["ownership"]["created_at"] = latest["created_at"]
            payments = [
                self._payment_view(r)
                for r in self._conn.execute(
                    "SELECT * FROM payments ORDER BY payment_id"
                ).fetchall()
            ]
            payouts = [
                self._payout_view(r)
                for r in self._conn.execute(
                    "SELECT * FROM payouts ORDER BY payout_id"
                ).fetchall()
            ]
            return {
                "balances": data,
                "payments": payments,
                "payouts": payouts,
                "ownership": data["ownership"],
            }
