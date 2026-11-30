"""FastAPI 应用：合稿、复核、发布接口。

接口只接收音源编号与采样坐标，不接触任何音频文件。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import reviews as reviews_mod
from .engine import Engine
from .intervals import covers_full_range
from .settlement import OwnershipSpan, Share, UNCLAIMED_ID
from .settlement_store import (
    InsufficientFunds,
    SettlementConflict,
    SettlementNotFound,
    SettlementStore,
)
from .store import EditConflict, StaleRequest, Store


# ---------------------------------------------------------------------- #
# 请求/响应模型
# ---------------------------------------------------------------------- #
class InsertRequest(BaseModel):
    request_id: str = Field(min_length=1, description="剪辑请求唯一编号")
    base_version: int = Field(ge=0, description="编辑时所见稿件版本")
    at_position: int = Field(
        ge=0, description="插入缝在 base_version 稿件坐标上的位置（两个采样之间）"
    )
    source_id: str = Field(min_length=1, description="音源编号，不接收音频文件")
    start: int = Field(ge=0, description="音源采样区间起点（含）")
    end: int = Field(gt=0, description="音源采样区间终点（不含）")


class DeleteRequest(BaseModel):
    request_id: str = Field(min_length=1)
    base_version: int = Field(ge=0)
    range_start: int = Field(ge=0, description="删除区间在 base_version 上的起点（含）")
    range_end: int = Field(gt=0, description="删除区间在 base_version 上的终点（不含）")


class ReviewRequest(BaseModel):
    review_version: int = Field(ge=0, description="复核员实听时的稿件版本")
    range_start: int = Field(ge=0)
    range_end: int = Field(gt=0)


# ------------------------- 收益结算请求模型 ------------------------- #
class ShareModel(BaseModel):
    holder_id: str = Field(min_length=1, description="权利人编号")
    basis_points: int = Field(
        ge=1, le=10000, description="该权利人在此区间内的份额（整数基点）"
    )


class OwnershipSpanModel(BaseModel):
    source_id: str = Field(min_length=1, description="音源编号")
    start: int = Field(ge=0, description="源采样区间起点（含）")
    end: int = Field(gt=0, description="源采样区间终点（不含）")
    shares: List[ShareModel] = Field(
        min_length=1, description="该区间的权利人及基点，合计须为 10000"
    )


class OwnershipRequest(BaseModel):
    request_id: str = Field(min_length=1, description="权属登记/更正请求唯一编号")
    spans: List[OwnershipSpanModel] = Field(
        min_length=1, description="一组互不重叠的半开采样区间；整组原子生效"
    )


class PaymentRequest(BaseModel):
    transaction_no: str = Field(min_length=1, description="到账唯一流水号")
    publication_id: int = Field(ge=1, description="已有的正式发布编号")
    amount_cents: int = Field(gt=0, description="到账金额（正整数分）")


class PayoutRequest(BaseModel):
    payout_no: str = Field(min_length=1, description="打款单唯一单号")
    holder_id: str = Field(min_length=1, description="收款权利人编号")
    amount_cents: int = Field(gt=0, description="打款金额（正整数分）")


class ReceiptRequest(BaseModel):
    payout_no: str = Field(min_length=1)
    receipt_no: str = Field(min_length=1, description="银行回执编号")
    result: str = Field(min_length=1, description="success 或 failed")


# ---------------------------------------------------------------------- #
# 视图组装
# ---------------------------------------------------------------------- #
def draft_view(engine: Engine, version: Optional[int]) -> Dict[str, Any]:
    pieces, gaps, total = engine.render(version)
    shown_version = engine.current_version if version is None else version
    return {
        "version": shown_version,
        "total_samples": total,
        "pieces": [
            {
                "node_id": nid,
                "source_id": engine.nodes[nid].source_id,
                "source_start": ss,
                "source_end": se,
                "draft_start": off,
                "draft_end": off + (se - ss),
            }
            for nid, ss, se, off in pieces
        ],
        "gaps": [
            {"anchor": list(anchor), "position": pos} for anchor, pos in gaps
        ],
    }


def review_status(engine: Engine, row: Dict[str, Any]) -> Dict[str, Any]:
    result = reviews_mod.evaluate(engine, row["targets"])
    return {
        "review_id": row["review_id"],
        "review_version": row["review_version"],
        "range_start": row["range_start"],
        "range_end": row["range_end"],
        "created_at": row["created_at"],
        "valid_on_current": result.valid,
        "coverage_windows": result.windows,
        "invalid_reasons": result.reasons,
    }


def build_snapshot(engine: Engine, version: int) -> Dict[str, Any]:
    # 必须显式按发布版本渲染：发布事务提交后稿件可能继续演进，
    # 快照内容绝不能随当前稿变化。
    pieces, _gaps, total = engine.render(version)
    return {
        "version": version,
        "total_samples": total,
        "pieces": [
            {
                "node_id": nid,
                "source_id": engine.nodes[nid].source_id,
                "source_start": ss,
                "source_end": se,
                "draft_start": off,
                "draft_end": off + (se - ss),
            }
            for nid, ss, se, off in pieces
        ],
    }


def evaluate_coverage(engine: Engine, store: Store):
    rows = store.list_reviews()
    stored = [(r["review_id"], r["targets"]) for r in rows]
    windows, valid_ids = reviews_mod.coverage_windows(engine, stored)
    missing = covers_full_range(windows, engine.length())
    return missing, windows, valid_ids


# ---------------------------------------------------------------------- #
# 应用工厂
# ---------------------------------------------------------------------- #
def create_app(store: Store) -> FastAPI:
    app = FastAPI(
        title="录音合稿与复核发布服务",
        version="1.0.0",
        description="只处理音源编号与采样区间，不接收音频文件；区间运算不逐采样展开。",
    )
    app.state.store = store
    settlement = SettlementStore(store)
    app.state.settlement = settlement

    @app.exception_handler(EditConflict)
    async def conflict_handler(_req, exc: EditConflict):
        return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.exception_handler(StaleRequest)
    async def stale_handler(_req, exc: StaleRequest):
        return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.exception_handler(ValueError)
    async def value_handler(_req, exc: ValueError):
        return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.exception_handler(SettlementConflict)
    async def settlement_conflict_handler(_req, exc: SettlementConflict):
        return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.exception_handler(SettlementNotFound)
    async def settlement_not_found_handler(_req, exc: SettlementNotFound):
        return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.exception_handler(InsufficientFunds)
    async def insufficient_funds_handler(_req, exc: InsufficientFunds):
        return JSONResponse(
            status_code=409,
            content={"error": str(exc), **exc.details},
        )

    # ----------------------------- 合稿 ----------------------------- #
    @app.post("/api/edits/insert")
    def insert_segment(req: InsertRequest):
        engine = store.engine

        def apply(eng: Engine, new_version: int):
            anchor = eng.resolve_gap(req.at_position, req.base_version)
            node = eng.apply_insert(
                req.source_id, req.start, req.end, anchor, new_version
            )
            return {"node_id": node.node_id, "anchor": list(anchor)}

        applied_version, duplicated = store.submit_edit(
            req.request_id,
            "insert",
            req.base_version,
            req.model_dump(),
            apply,
        )
        return {
            "request_id": req.request_id,
            "applied_version": applied_version,
            "duplicated": duplicated,
        }

    @app.post("/api/edits/delete")
    def delete_range(req: DeleteRequest):
        def apply(eng: Engine, new_version: int):
            # 关键：在请求所依据的旧版本坐标上解析实例身份，
            # 后来插入的实例根本不在解析结果里，不会被误删。
            targets = eng.resolve_range(
                req.range_start, req.range_end, req.base_version
            )
            eng.apply_delete(targets, new_version)
            return {"targets": targets}

        applied_version, duplicated = store.submit_edit(
            req.request_id,
            "delete",
            req.base_version,
            req.model_dump(),
            apply,
        )
        return {
            "request_id": req.request_id,
            "applied_version": applied_version,
            "duplicated": duplicated,
        }

    @app.get("/api/draft")
    def get_draft(version: Optional[int] = None):
        engine = store.engine
        if version is not None and version > engine.current_version:
            raise HTTPException(
                status_code=404,
                detail=f"版本 v{version} 不存在，当前最新为 v{engine.current_version}",
            )
        return draft_view(engine, version)

    # ----------------------------- 复核 ----------------------------- #
    @app.post("/api/reviews")
    def create_review(req: ReviewRequest):
        engine = store.engine
        if req.review_version > engine.current_version:
            raise HTTPException(
                status_code=409,
                detail=f"复核版本 v{req.review_version} 新于当前稿 "
                f"v{engine.current_version}",
            )
        # 在复核员实听的版本上解析出实例身份 + 源区间（可能抛 ValueError → 400）
        targets = reviews_mod.resolve_review_targets(
            engine, req.review_version, req.range_start, req.range_end
        )
        review_id = store.add_review(
            req.review_version, req.range_start, req.range_end, targets
        )
        row = next(r for r in store.list_reviews() if r["review_id"] == review_id)
        return review_status(engine, row)

    @app.get("/api/reviews")
    def list_reviews():
        engine = store.engine
        return [review_status(engine, r) for r in store.list_reviews()]

    @app.get("/api/reviews/{review_id}/status")
    def review_one(review_id: int):
        engine = store.engine
        row = next(
            (r for r in store.list_reviews() if r["review_id"] == review_id), None
        )
        if row is None:
            raise HTTPException(status_code=404, detail="复核记录不存在")
        return review_status(engine, row)

    @app.get("/api/coverage")
    def coverage():
        engine = store.engine
        missing, windows, valid_ids = evaluate_coverage(engine, store)
        return {
            "version": engine.current_version,
            "total_samples": engine.length(),
            "coverage_windows": windows,
            "missing": missing,
            "valid_review_ids": valid_ids,
            "fully_covered": not missing,
        }

    # ----------------------------- 发布 ----------------------------- #
    @app.post("/api/publications")
    def publish():
        def evaluation(engine: Engine):
            missing, windows, valid_ids = evaluate_coverage(engine, store)
            return missing, windows, valid_ids

        result, missing = store.publish(evaluation, build_snapshot)
        if result is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "当前稿存在未被有效复核覆盖的采样，禁止发布",
                    "missing": missing,
                },
            )
        return result

    @app.get("/api/publications")
    def list_publications():
        return store.list_publications()

    @app.get("/api/publications/{publication_id}")
    def get_publication(publication_id: int):
        pub = store.get_publication(publication_id)
        if pub is None:
            raise HTTPException(status_code=404, detail="发布记录不存在")
        return pub

    # ----------------------------- 收益结算 ----------------------------- #
    @app.post("/api/ownership")
    def register_ownership(req: OwnershipRequest):
        spans = [
            OwnershipSpan(
                item.source_id,
                item.start,
                item.end,
                tuple(
                    Share(sh.holder_id, sh.basis_points) for sh in item.shares
                ),
            )
            for item in req.spans
        ]
        return settlement.correct_ownership(req.request_id, spans)

    @app.get("/api/ownership")
    def get_ownership():
        return settlement.current_ownership()

    @app.get("/api/ownership/revisions")
    def list_ownership_revisions():
        return settlement.list_ownership_revisions()

    @app.get("/api/ownership/revisions/{revision_id}")
    def get_ownership_revision(revision_id: int):
        return settlement.ownership_projection(revision_id)

    @app.post("/api/payments")
    def register_payment(req: PaymentRequest):
        return settlement.register_payment(
            req.transaction_no, req.publication_id, req.amount_cents
        )

    @app.get("/api/payments")
    def list_payments(publication_id: Optional[int] = None):
        return settlement.list_payments(publication_id)

    @app.get("/api/payments/{transaction_no}")
    def get_payment(transaction_no: str):
        return settlement.get_payment(transaction_no)

    @app.get("/api/payments/{transaction_no}/ownership")
    def get_payment_ownership(transaction_no: str):
        return settlement.payment_snapshot_ownership(transaction_no)

    @app.post("/api/payouts")
    def create_payout(req: PayoutRequest):
        return settlement.create_payout(
            req.payout_no, req.holder_id, req.amount_cents
        )

    @app.get("/api/payouts")
    def list_payouts(holder_id: Optional[str] = None, status: Optional[str] = None):
        return settlement.list_payouts(holder_id, status)

    @app.get("/api/payouts/{payout_no}")
    def get_payout(payout_no: str):
        return settlement.get_payout(payout_no)

    @app.post("/api/receipts")
    def receive_receipt(req: ReceiptRequest):
        return settlement.receive_receipt(req.payout_no, req.receipt_no, req.result)

    @app.get("/api/settlement")
    def settlement_overview():
        return settlement.overview()

    @app.get("/api/balances")
    def balances():
        return settlement.balances()

    return app


DB_PATH = os.environ.get("RECORDING_DB", os.path.join(os.getcwd(), "recording.db"))
app = create_app(Store(DB_PATH))
