"""收益结算接口测试：分账、待认领、取整、开单、回执、更正、并发与持久化。

所有金额均为整数分。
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


def _publish(client):
    r = client.post("/api/publications")
    assert r.status_code == 200, r.text
    return r.json()


def _review(client, version, start, end):
    r = client.post(
        "/api/reviews",
        json={"review_version": version, "range_start": start, "range_end": end},
    )
    assert r.status_code == 200, r.text


def _publish_full(client, version, total):
    _review(client, version, 0, total)
    return _publish(client)


def _own(client, request_id, spans):
    r = client.post(
        "/api/ownership", json={"request_id": request_id, "spans": spans}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _share(holder_id, basis_points):
    return {"holder_id": holder_id, "basis_points": basis_points}


def _span(source_id, start, end, shares):
    return {
        "source_id": source_id,
        "start": start,
        "end": end,
        "shares": shares,
    }


def _pay(client, transaction_no, publication_id, amount_cents):
    return client.post(
        "/api/payments",
        json={
            "transaction_no": transaction_no,
            "publication_id": publication_id,
            "amount_cents": amount_cents,
        },
    )


def _payout(client, payout_no, holder_id, amount_cents):
    return client.post(
        "/api/payouts",
        json={
            "payout_no": payout_no,
            "holder_id": holder_id,
            "amount_cents": amount_cents,
        },
    )


def _receipt(client, payout_no, receipt_no, result):
    return client.post(
        "/api/receipts",
        json={"payout_no": payout_no, "receipt_no": receipt_no, "result": result},
    )


def _payment(client, transaction_no):
    r = client.get(f"/api/payments/{transaction_no}")
    assert r.status_code == 200, r.text
    return r.json()


def _holder(client, holder_id):
    balances = client.get("/api/balances").json()
    return next(
        (h for h in balances["holders"] if h["holder_id"] == holder_id),
        {
            "holder_id": holder_id,
            "entitlement_cents": 0,
            "in_flight_cents": 0,
            "paid_cents": 0,
            "payable_cents": 0,
            "overpaid_cents": 0,
        },
    )


def _fresh(tmp):
    store = Store(os.path.join(tmp, "settle.db"))
    return store, TestClient(create_app(store))


# ---------------------------------------------------------------------- #
# 分账
# ---------------------------------------------------------------------- #
def test_split_single_source_equal_weight(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-1",
        [_span("A", 0, 100, [_share("H1", 6000), _share("H2", 4000)])],
    )
    r = _pay(seeded, "TX-1", pub["publication_id"], 10_000)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicated"] is False
    assert body["amount_cents"] == 10_000
    assert {
        a["holder_id"]: a["amount_cents"] for a in body["split"]["allocations"]
    } == {"H1": 6000, "H2": 4000}
    assert body["split"]["unclaimed_cents"] == 0
    assert _holder(seeded, "H1")["entitlement_cents"] == 6000
    assert _holder(seeded, "H2")["entitlement_cents"] == 4000
    assert (
        seeded.get("/api/balances").json()["global"]["available_cash_cents"] == 10_000
    )


def test_repeated_source_counts_twice(seeded):
    # v2 稿件：A[0,50) B[0,50) A[50,100)，A 音源出现两次
    _insert(seeded, "ins-b", 1, 50, "B", 0, 50)
    _review(seeded, 2, 0, 150)
    pub = _publish(seeded)
    _own(
        seeded,
        "own-a",
        [_span("A", 0, 100, [_share("H1", 10_000)])],
    )
    _own(
        seeded,
        "own-b",
        [_span("B", 0, 50, [_share("H2", 10_000)])],
    )
    body = _pay(seeded, "TX-2", pub["publication_id"], 15_000).json()
    # A 共 100 采样，B 共 50 采样，总 150 采样
    assert {
        a["holder_id"]: a["amount_cents"] for a in body["split"]["allocations"]
    } == {"H1": 10_000, "H2": 5_000}


def test_unregistered_samples_go_to_unclaimed(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-half",
        [_span("A", 0, 50, [_share("H1", 10_000)])],
    )
    body = _pay(seeded, "TX-3", pub["publication_id"], 100).json()
    # 每采样 1 分：50 分给 H1，50 分待认领
    assert {a["holder_id"]: a["amount_cents"] for a in body["split"]["allocations"]} == {
        "H1": 50
    }
    assert body["split"]["unclaimed_cents"] == 50
    assert _holder(seeded, "H1")["payable_cents"] == 50
    assert _holder(seeded, "__unclaimed__")["payable_cents"] == 0
    bal = seeded.get("/api/balances").json()
    assert bal["unclaimed_cents"] == 50


def test_source_span_split_between_holders(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-1",
        [
            _span("A", 0, 25, [_share("H1", 10_000)]),
            _span("A", 25, 100, [_share("H2", 10_000)]),
        ],
    )
    body = _pay(seeded, "TX-4", pub["publication_id"], 400).json()
    assert {a["holder_id"]: a["amount_cents"] for a in body["split"]["allocations"]} == {
        "H1": 100,
        "H2": 300,
    }


def test_rounding_remainder_by_fraction_then_holder_id(seeded):
    # 3 个等长区间分给 H1/H2/H3，金额 100 分：精确 33.333...
    _insert(seeded, "ins-b", 1, 50, "B", 0, 50)  # v2: A50 B50 A50 共 150
    _review(seeded, 2, 0, 150)
    pub = _publish(seeded)
    _own(
        seeded,
        "own-1",
        [
            _span("A", 0, 50, [_share("H3", 10_000)]),
            _span("B", 0, 50, [_share("H2", 10_000)]),
            _span("A", 50, 100, [_share("H1", 10_000)]),
        ],
    )
    body = _pay(seeded, "TX-5", pub["publication_id"], 100).json()
    alloc = {a["holder_id"]: a["amount_cents"] for a in body["split"]["allocations"]}
    # 三份余量相同（1/3），各向下取整为 33，余 1 分按权利人编号字典序给 H1
    assert alloc == {"H1": 34, "H2": 33, "H3": 33}
    assert body["split"]["unclaimed_cents"] == 0


def test_rounding_with_unclaimed_last_on_tie(seeded):
    # A[0,50) 归 H1，A[50,100) 未登记：金额 3 分 -> 精确 1.5 / 1.5
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-1",
        [_span("A", 0, 50, [_share("H1", 10_000)])],
    )
    body = _pay(seeded, "TX-6", pub["publication_id"], 3).json()
    # 两者余量相同（0.5），待认领款排最后 -> 余分给 H1
    assert {a["holder_id"]: a["amount_cents"] for a in body["split"]["allocations"]} == {
        "H1": 2
    }
    assert body["split"]["unclaimed_cents"] == 1


def test_payment_requires_positive_amount_and_publication(seeded):
    pub = _publish_full(seeded, 1, 100)
    assert _pay(seeded, "TX-Z", pub["publication_id"], 0).status_code == 422
    assert _pay(seeded, "TX-Z", pub["publication_id"], -5).status_code == 422
    assert _pay(seeded, "TX-Z", 9999, 100).status_code == 404


def test_empty_publication_cannot_accept_payment():
    with tempfile.TemporaryDirectory() as tmp:
        store, client = _fresh(tmp)
        try:
            pub = client.post("/api/publications")
            # 空稿已全覆盖（0 采样），发布成功但快照为空
            assert pub.status_code == 200
            body = pub.json()
            assert body["snapshot"]["total_samples"] == 0
            r = _pay(client, "TX-EMPTY", body["publication_id"], 100)
            assert r.status_code == 400, r.text
        finally:
            store.close()


# ---------------------------------------------------------------------- #
# 权属更正
# ---------------------------------------------------------------------- #
def test_ownership_revision_reallocates_existing_payments(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-1",
        [_span("A", 0, 100, [_share("H1", 10_000)])],
    )
    _pay(seeded, "TX-7", pub["publication_id"], 1000)
    assert _holder(seeded, "H1")["entitlement_cents"] == 1000

    # 更正：整段改归 H2；已登记到账要重算
    _own(
        seeded,
        "own-2",
        [_span("A", 0, 100, [_share("H2", 10_000)])],
    )
    assert _holder(seeded, "H1")["entitlement_cents"] == 0
    assert _holder(seeded, "H2")["entitlement_cents"] == 1000
    payment = _payment(seeded, "TX-7")
    assert {
        a["holder_id"]: a["amount_cents"] for a in payment["split"]["allocations"]
    } == {"H2": 1000}
    # 旧分账仍可查
    assert any(h["holder_id"] == "H1" for h in payment["split_history"])
    assert payment["split_revision_id"] is not None

    # 部分更正：只把 [0,40) 给 H3，剩余 [40,100) 仍归 H2
    _own(seeded, "own-3", [_span("A", 0, 40, [_share("H3", 10_000)])])
    payment = _payment(seeded, "TX-7")
    assert {
        a["holder_id"]: a["amount_cents"] for a in payment["split"]["allocations"]
    } == {"H2": 600, "H3": 400}


def test_overlapping_spans_in_one_request_rejected(seeded):
    r = seeded.post(
        "/api/ownership",
        json={
            "request_id": "own-bad",
            "spans": [
                _span("A", 0, 60, [_share("H1", 10_000)]),
                _span("A", 50, 100, [_share("H2", 10_000)]),
            ],
        },
    )
    assert r.status_code == 400
    assert "重叠" in r.json()["error"]


def test_invalid_share_totals_rejected(seeded):
    for shares in (
        [_share("H1", 5000)],
        [_share("H1", 5000), _share("H2", 4000)],
        [_share("H1", 0), _share("H2", 10000)],
        [],
    ):
        r = seeded.post(
            "/api/ownership",
            json={
                "request_id": f"own-{len(shares)}-{sum(s['basis_points'] for s in shares)}",
                "spans": [_span("A", 0, 100, shares)],
            },
        )
        assert r.status_code in (400, 422), r.text


def test_ownership_revision_is_idempotent(seeded):
    payload = {
        "request_id": "own-1",
        "spans": [_span("A", 0, 100, [_share("H1", 10_000)])],
    }
    first = seeded.post("/api/ownership", json=payload).json()
    second = seeded.post("/api/ownership", json=payload).json()
    assert first["revision_id"] == second["revision_id"]
    assert first["duplicated"] is False
    assert second["duplicated"] is True
    changed = {
        "request_id": "own-1",
        "spans": [_span("A", 0, 100, [_share("H2", 10_000)])],
    }
    assert seeded.post("/api/ownership", json=changed).status_code == 409


# ---------------------------------------------------------------------- #
# 开单与回执
# ---------------------------------------------------------------------- #
def _setup_two_holders(client):
    pub = _publish_full(client, 1, 100)
    _own(
        client,
        "own-1",
        [_span("A", 0, 100, [_share("H1", 5000), _share("H2", 5000)])],
    )
    _pay(client, "TX-BASE", pub["publication_id"], 10_000)
    return pub


def test_payout_occupies_payable_and_cash(seeded):
    _setup_two_holders(seeded)
    r = _payout(seeded, "PO-1", "H1", 3000)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    h1 = _holder(seeded, "H1")
    assert h1["entitlement_cents"] == 5000
    assert h1["in_flight_cents"] == 3000
    assert h1["payable_cents"] == 2000
    bal = seeded.get("/api/balances").json()["global"]
    assert bal["available_cash_cents"] == 7000
    assert bal["in_flight_cents"] == 3000

    # 超过可付金额拒绝
    r = _payout(seeded, "PO-2", "H1", 2001)
    assert r.status_code == 409
    assert r.json()["payable_cents"] == 2000

    # 待认领款不能开单
    assert _payout(seeded, "PO-3", "__unclaimed__", 1).status_code == 400


def test_global_cash_constrains_payout_across_holders(seeded):
    _setup_two_holders(seeded)  # 每人应得 5000，总额 10000
    assert _payout(seeded, "PO-1", "H1", 5000).status_code == 200
    # H2 自己应得 5000 仍够，但全局现金只剩 5000
    assert _payout(seeded, "PO-2", "H2", 5000).status_code == 200
    # 再来一笔到账前无现金可占
    assert _payout(seeded, "PO-3", "H2", 1).status_code == 409


def test_successful_receipt_converts_in_flight_to_paid(seeded):
    _setup_two_holders(seeded)
    _payout(seeded, "PO-1", "H1", 3000)
    r = _receipt(seeded, "PO-1", "BR-1", "success")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "succeeded"
    assert body["receipt"]["receipt_no"] == "BR-1"
    h1 = _holder(seeded, "H1")
    assert h1["in_flight_cents"] == 0
    assert h1["paid_cents"] == 3000
    assert h1["payable_cents"] == 2000
    bal = seeded.get("/api/balances").json()["global"]
    assert bal["available_cash_cents"] == 7000
    assert bal["paid_cents"] == 3000
    assert bal["in_flight_cents"] == 0


def test_failed_receipt_releases_hold(seeded):
    _setup_two_holders(seeded)
    _payout(seeded, "PO-1", "H1", 3000)
    r = _receipt(seeded, "PO-1", "BR-1", "failed")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "failed"
    h1 = _holder(seeded, "H1")
    assert h1["in_flight_cents"] == 0
    assert h1["paid_cents"] == 0
    assert h1["payable_cents"] == 5000
    bal = seeded.get("/api/balances").json()["global"]
    assert bal["available_cash_cents"] == 10_000
    # 失败后可重新开单
    assert _payout(seeded, "PO-2", "H1", 5000).status_code == 200


def test_payout_and_receipt_idempotency(seeded):
    _setup_two_holders(seeded)
    payload = {"payout_no": "PO-1", "holder_id": "H1", "amount_cents": 3000}
    first = seeded.post("/api/payouts", json=payload)
    second = seeded.post("/api/payouts", json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json()["duplicated"] is False
    assert second.json()["duplicated"] is True
    # 同号换内容拒绝
    assert (
        seeded.post(
            "/api/payouts",
            json={"payout_no": "PO-1", "holder_id": "H1", "amount_cents": 3001},
        ).status_code
        == 409
    )

    rec = {"payout_no": "PO-1", "receipt_no": "BR-1", "result": "success"}
    r1 = _receipt(seeded, **rec)
    r2 = _receipt(seeded, **rec)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["duplicated"] is False
    assert r2.json()["duplicated"] is True
    # 同单号不同结果/回执编号拒绝
    assert (
        _receipt(seeded, "PO-1", "BR-1", "failed").status_code == 409
    )
    assert (
        _receipt(seeded, "PO-1", "BR-2", "success").status_code == 409
    )
    # 只生效一次
    h1 = _holder(seeded, "H1")
    assert h1["paid_cents"] == 3000
    assert h1["in_flight_cents"] == 0


def test_payment_idempotency_and_conflict(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(seeded, "own-1", [_span("A", 0, 100, [_share("H1", 10_000)])])
    first = _pay(seeded, "TX-1", pub["publication_id"], 500).json()
    second = _pay(seeded, "TX-1", pub["publication_id"], 500).json()
    assert first["duplicated"] is False
    assert second["duplicated"] is True
    assert second["split"] == first["split"]
    assert _holder(seeded, "H1")["entitlement_cents"] == 500
    assert _pay(seeded, "TX-1", pub["publication_id"], 501).status_code == 409
    assert _holder(seeded, "H1")["entitlement_cents"] == 500


# ---------------------------------------------------------------------- #
# 更正与打款单的交互
# ---------------------------------------------------------------------- #
def test_correction_cannot_cancel_in_flight_or_rewrite_paid(seeded):
    _setup_two_holders(seeded)  # H1 应得 5000
    _payout(seeded, "PO-1", "H1", 3000)
    _receipt(seeded, "PO-1", "BR-1", "success")  # H1 已实付 3000
    _payout(seeded, "PO-2", "H1", 1000)  # H1 在途 1000

    # 权属整体改给 H2：H1 应得变 0，但打款单状态与实付不变
    _own(seeded, "own-2", [_span("A", 0, 100, [_share("H2", 10_000)])])
    h1 = _holder(seeded, "H1")
    assert h1["entitlement_cents"] == 0
    assert h1["paid_cents"] == 3000
    assert h1["in_flight_cents"] == 1000
    assert h1["payable_cents"] == 0
    assert h1["overpaid_cents"] == 3000  # 已实付超过当前应得
    assert seeded.get("/api/payouts/PO-1").json()["status"] == "succeeded"
    assert seeded.get("/api/payouts/PO-2").json()["status"] == "pending"

    # 更正后到达的成功回执仍须入账
    r = _receipt(seeded, "PO-2", "BR-2", "success")
    assert r.status_code == 200
    h1 = _holder(seeded, "H1")
    assert h1["paid_cents"] == 4000
    assert h1["overpaid_cents"] == 4000
    assert h1["payable_cents"] == 0


def test_overpayment_absorbed_by_later_entitlement(seeded):
    _setup_two_holders(seeded)  # H1 应得 5000
    _payout(seeded, "PO-1", "H1", 5000)
    _receipt(seeded, "PO-1", "BR-1", "success")
    # 更正为 H1 只应得 1000
    _own(
        seeded,
        "own-2",
        [_span("A", 0, 100, [_share("H1", 1000), _share("H2", 9000)])],
    )
    h1 = _holder(seeded, "H1")
    assert h1["entitlement_cents"] == 1000
    assert h1["paid_cents"] == 5000
    assert h1["overpaid_cents"] == 4000
    assert h1["payable_cents"] == 0

    # 新到账 5000：H1 应得增加 500 -> 1500，仍低于已实付 5000，可付仍为 0
    pub = seeded.get("/api/publications").json()[0]
    _pay(seeded, "TX-2", pub["publication_id"], 5000)
    h1 = _holder(seeded, "H1")
    assert h1["entitlement_cents"] == 1500
    assert h1["overpaid_cents"] == 3500  # 先抵扣超付
    assert h1["payable_cents"] == 0

    # 再到大额到账，应得超过实付后才可付
    _pay(seeded, "TX-3", pub["publication_id"], 50_000)
    h1 = _holder(seeded, "H1")
    assert h1["entitlement_cents"] == 6500
    assert h1["paid_cents"] == 5000
    assert h1["overpaid_cents"] == 0
    assert h1["payable_cents"] == 1500
    assert _payout(seeded, "PO-2", "H1", 1500).status_code == 200


def test_query_shows_payment_split_balances_and_payout_receipts(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-1",
        [_span("A", 0, 100, [_share("H1", 7000), _share("H2", 3000)])],
    )
    _pay(seeded, "TX-1", pub["publication_id"], 1000)
    _payout(seeded, "PO-1", "H1", 200)
    _receipt(seeded, "PO-1", "BR-1", "failed")

    overview = seeded.get("/api/settlement").json()
    assert overview["payments"][0]["transaction_no"] == "TX-1"
    assert {
        a["holder_id"]: a["amount_cents"]
        for a in overview["payments"][0]["split"]["allocations"]
    } == {"H1": 700, "H2": 300}
    assert overview["payouts"][0]["status"] == "failed"
    assert overview["payouts"][0]["receipt"]["receipt_no"] == "BR-1"
    holders = {h["holder_id"]: h for h in overview["balances"]["holders"]}
    assert holders["H1"]["entitlement_cents"] == 700
    assert holders["H1"]["payable_cents"] == 700
    assert overview["ownership"]["revision_id"] == 1
    # 单笔到账查询含分账历史
    payment = _payment(seeded, "TX-1")
    assert payment["split_history"]


def test_history_of_ownership_and_payment_splits(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(
        seeded,
        "own-1",
        [_span("A", 0, 100, [_share("H1", 10_000)])],
    )
    _pay(seeded, "TX-1", pub["publication_id"], 1000)
    _own(
        seeded,
        "own-2",
        [_span("A", 0, 100, [_share("H2", 10_000)])],
    )
    # 旧权属修订可查，且不随后续更正变化
    rev1 = seeded.get("/api/ownership/revisions/1").json()
    assert {
        sh["holder_id"] for span in rev1["spans"] for sh in span["shares"]
    } == {"H1"}
    rev2 = seeded.get("/api/ownership/revisions/2").json()
    assert {
        sh["holder_id"] for span in rev2["spans"] for sh in span["shares"]
    } == {"H2"}
    revisions = seeded.get("/api/ownership/revisions").json()
    assert [r["revision_id"] for r in revisions] == [1, 2]

    # 到账当前分账归 H2，历史里仍有首次分账给 H1 的记录
    payment = _payment(seeded, "TX-1")
    assert {
        a["holder_id"]: a["amount_cents"] for a in payment["split"]["allocations"]
    } == {"H2": 1000}
    assert any(
        h["holder_id"] == "H1" and h["revision_id"] is None
        for h in payment["split_history"]
    )
    assert any(
        h["holder_id"] == "H2" and h["revision_id"] == 2
        for h in payment["split_history"]
    )

    # 该到账当前所依据的权属快照就是第 2 次修订
    ownership = seeded.get("/api/payments/TX-1/ownership").json()
    assert ownership["revision_id"] == 2
    assert ownership["payment"]["transaction_no"] == "TX-1"


# ---------------------------------------------------------------------- #
# 并发与持久化
# ---------------------------------------------------------------------- #
def test_concurrent_payouts_cannot_overspend(seeded):
    _setup_two_holders(seeded)  # H1 应得 5000，全局现金 10000
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def worker(i):
        barrier.wait()
        r = _payout(seeded, f"PO-{i}", "H1", 1000)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [r for r in results if r.status_code == 200]
    rejected = [r for r in results if r.status_code == 409]
    assert len(ok) == 5
    assert len(rejected) == 5
    h1 = _holder(seeded, "H1")
    assert h1["in_flight_cents"] == 5000
    assert h1["payable_cents"] == 0
    assert seeded.get("/api/balances").json()["global"]["available_cash_cents"] == 5000


def test_concurrent_correction_and_payout_serialize_legally(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(seeded, "own-0", [_span("A", 0, 100, [_share("H1", 10_000)])])
    _pay(seeded, "TX-1", pub["publication_id"], 1000)
    barrier = threading.Barrier(2)
    outcomes = {}

    def correct():
        barrier.wait()
        outcomes["correction"] = _own(
            seeded, "own-1", [_span("A", 0, 100, [_share("H2", 10_000)])]
        )

    def payout():
        barrier.wait()
        outcomes["payout"] = _payout(seeded, "PO-1", "H1", 500)

    threads = [threading.Thread(target=correct), threading.Thread(target=payout)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 无论谁先：最终到账只归一人。合法的先后只有两种：
    #  * 更正先落定 -> 开单时 H1 已无应得，被拒；
    #  * 开单先落定 -> 占用 H1 可付，随后的更正不能取消这张在途单。
    payment = _payment(seeded, "TX-1")
    allocations = {
        a["holder_id"]: a["amount_cents"] for a in payment["split"]["allocations"]
    }
    assert allocations in ({"H1": 1000}, {"H2": 1000})
    payout = seeded.get("/api/payouts/PO-1")
    if allocations == {"H1": 1000}:
        assert payout.status_code == 200
        assert payout.json()["status"] == "pending"
        assert _holder(seeded, "H1")["in_flight_cents"] == 500
    else:
        # 到账已改归 H2；PO-1 要么被拒，要么是更正前受理的在途单。
        if payout.status_code == 200:
            assert payout.json()["status"] == "pending"
            assert payout.json()["holder_id"] == "H1"
            h1 = _holder(seeded, "H1")
            assert h1["entitlement_cents"] == 0
            assert h1["in_flight_cents"] == 500
            assert h1["payable_cents"] == 0
        else:
            assert payout.status_code == 404
        assert _holder(seeded, "H2")["payable_cents"] == 1000


def test_concurrent_duplicate_payment_applies_once(seeded):
    pub = _publish_full(seeded, 1, 100)
    _own(seeded, "own-0", [_span("A", 0, 100, [_share("H1", 10_000)])])
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        r = _pay(seeded, "TX-DUP", pub["publication_id"], 800)
        with lock:
            results.append(r.json())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(1 for r in results if not r["duplicated"]) == 1
    assert sum(1 for r in results if r["duplicated"]) == 7
    assert _holder(seeded, "H1")["entitlement_cents"] == 800
    assert seeded.get("/api/balances").json()["global"]["received_cents"] == 800


def test_settlement_persists_across_restart():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "p.db")
        store = Store(db_path)
        client = TestClient(create_app(store))
        client.post(
            "/api/edits/insert",
            json={
                "request_id": "init-A",
                "base_version": 0,
                "at_position": 0,
                "source_id": "A",
                "start": 0,
                "end": 100,
            },
        )
        pub = _publish_full(client, 1, 100)
        _own(
            client,
            "own-1",
            [_span("A", 0, 100, [_share("H1", 6000), _share("H2", 4000)])],
        )
        _pay(client, "TX-1", pub["publication_id"], 10_000)
        _payout(client, "PO-1", "H1", 2000)
        _receipt(client, "PO-1", "BR-1", "success")
        _payout(client, "PO-2", "H2", 1000)
        store.close()

        store2 = Store(db_path)
        client2 = TestClient(create_app(store2))
        try:
            h1 = _holder(client2, "H1")
            assert h1["entitlement_cents"] == 6000
            assert h1["paid_cents"] == 2000
            assert h1["payable_cents"] == 4000
            h2 = _holder(client2, "H2")
            assert h2["in_flight_cents"] == 1000
            assert h2["payable_cents"] == 3000
            bal = client2.get("/api/balances").json()["global"]
            assert bal["received_cents"] == 10_000
            assert bal["available_cash_cents"] == 7000
            assert bal["in_flight_cents"] == 1000
            # 重送与冲突判定在重启后依然生效
            assert (
                _payout(client2, "PO-1", "H1", 2000).json()["duplicated"] is True
            )
            assert _payout(client2, "PO-1", "H1", 2001).status_code == 409
            assert (
                _receipt(client2, "PO-1", "BR-1", "success").json()["duplicated"]
                is True
            )
            assert (
                _pay(client2, "TX-1", pub["publication_id"], 10_000).json()[
                    "duplicated"
                ]
                is True
            )
            # 重启后到达的成功回执仍须入账
            assert _receipt(client2, "PO-2", "BR-2", "success").status_code == 200
            assert _holder(client2, "H2")["paid_cents"] == 1000
        finally:
            store2.close()


def test_large_publication_settlement_is_interval_based():
    with tempfile.TemporaryDirectory() as tmp:
        store, client = _fresh(tmp)
        try:
            client.post(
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
            pub = _publish_full(client, 1, 300_000_000)
            _own(
                client,
                "own-1",
                [
                    _span("LONG", 0, 100_000_000, [_share("H1", 10_000)]),
                    _span(
                        "LONG",
                        100_000_000,
                        300_000_000,
                        [_share("H1", 5000), _share("H2", 5000)],
                    ),
                ],
            )
            body = _pay(client, "TX-BIG", pub["publication_id"], 3000).json()
            alloc = {
                a["holder_id"]: a["amount_cents"]
                for a in body["split"]["allocations"]
            }
            # 1/3 给 H1；剩余 2/3 两人均分
            assert alloc == {"H1": 2000, "H2": 1000}
        finally:
            store.close()
