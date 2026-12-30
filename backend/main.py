"""OpsLedger FastAPI application.

Exposes chat, human approval/rejection + execution, read-only database views,
policy document lookup, metrics summary, and evaluation report summary.
In production, also serves the built React frontend from frontend/dist.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from backend.agent.orchestrator import handle_chat_turn
from backend.agent.state import (
    get_approval,
    get_or_create_conversation,
    list_conversations,
    mark_approval_decision,
    save_conversation,
)
from backend.config import (
    ALLOWED_ORIGINS,
    BASE_DIR,
    CHAOS_ORDER_503,
    CHAOS_ORDER_PARTIAL,
    GEMINI_API_KEY,
    GEMINI_MODEL,
    LLM_PROVIDER,
    POLICY_RULES_VERSION,
)
from backend.database.db import get_connection
from backend.database.seed import seed_db
from backend.metrics.tracker import get_metrics_summary
from backend.policies.retriever import get_retriever
from backend.security.rate_limit import enforce_rate_limit
from backend.tools.refund_executor import execute_refund
from backend.tools.schemas import RefundExecutorInput, paise_to_inr_str


@asynccontextmanager
async def lifespan(_app: FastAPI):
    seed_db()
    get_retriever()
    yield


app = FastAPI(
    title="OpsLedger API",
    version="1.0.0",
    description="AI-powered e-commerce support agent with deterministic refund rules, human approval, idempotency, and Chaos Mode.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


# --- Request Schemas (strictly forbid extra fields to reject tampered payloads) ---

class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(..., min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=64)
    chaos_mode: bool = False


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str = Field(..., min_length=5, max_length=64)
    decision: Literal["approve", "reject"]
    chaos_mode: bool = False
    simulate_retry_recovery: bool = True
    # Optional client echo verified strictly server-side; server NEVER trusts this value over DB!
    expected_refund_paise: int | None = Field(default=None, ge=0)


# --- Health & Config Info ---

@app.get("/api/health")
def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "OpsLedger",
        "policy_rules_version": POLICY_RULES_VERSION,
        "llm_mode": "gemini" if (LLM_PROVIDER in ("auto", "gemini") and GEMINI_API_KEY) else "deterministic",
        "model": GEMINI_MODEL if (LLM_PROVIDER in ("auto", "gemini") and GEMINI_API_KEY) else "opsledger-rules-engine",
        "chaos_orders": {
            "temp_503": CHAOS_ORDER_503,
            "partial_failure": CHAOS_ORDER_PARTIAL,
        },
    }


# --- Chat & Conversation Endpoints ---

@app.post("/api/chat", dependencies=[Depends(enforce_rate_limit)])
def chat(req: ChatRequest) -> dict[str, Any]:
    return handle_chat_turn(
        message=req.message,
        conversation_id=req.conversation_id,
        chaos_mode=req.chaos_mode,
    )


@app.get("/api/conversations")
def api_list_conversations() -> dict[str, Any]:
    return {"conversations": list_conversations()}


@app.get("/api/conversations/{conversation_id}")
def api_get_conversation(conversation_id: str) -> dict[str, Any]:
    return get_or_create_conversation(conversation_id)


# --- Human Approval & Idempotent Refund Execution ---

@app.get("/api/approvals/pending")
def list_pending_approvals() -> dict[str, Any]:
    """Read-only queue of pending human approvals for Ops Staff View."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT approval_id, conversation_id, order_id, operation,
                   requested_reason, expected_refund_paise,
                   expected_total_deductions_paise, idempotency_key,
                   breakdown_json, status, created_at, expires_at
            FROM approvals
            WHERE status = 'pending'
            ORDER BY created_at DESC
            LIMIT 50
            """
        ).fetchall()
        approvals = []
        for r in rows:
            d = dict(r)
            d["breakdown"] = json.loads(d.pop("breakdown_json") or "{}")
            d["expected_refund_formatted"] = paise_to_inr_str(int(d["expected_refund_paise"]))
            approvals.append(d)
        return {"count": len(approvals), "approvals": approvals}
    finally:
        conn.close()


@app.post("/api/approvals/decide", dependencies=[Depends(enforce_rate_limit)])
def decide_approval(req: ApprovalDecisionRequest) -> dict[str, Any]:
    apr = get_approval(req.approval_id)
    if not apr:
        raise HTTPException(status_code=404, detail=f"Approval '{req.approval_id}' not found.")

    if req.decision == "reject":
        try:
            updated = mark_approval_decision(req.approval_id, "rejected")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        conv = get_or_create_conversation(apr["conversation_id"])
        conv["pending_approval_id"] = None
        conv["messages"].append({
            "role": "assistant",
            "content": (
                f"Approval `{req.approval_id}` for order **{apr['order_id']}** was **rejected** by the operator. "
                "No database modification or refund was performed."
            ),
            "status": "approval_rejected",
            "citations": [],
        })
        save_conversation(conv)
        return {
            "status": "rejected",
            "approval": updated,
            "execution": None,
            "message": f"Refund for {apr['order_id']} was rejected. Database unchanged.",
        }

    # Check optional client echo against authoritative approval record (detect tampering!)
    server_expected = int(apr["expected_refund_paise"])
    if req.expected_refund_paise is not None and req.expected_refund_paise != server_expected:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Client refund amount mismatch (sent {paise_to_inr_str(req.expected_refund_paise)}, "
                f"approved {paise_to_inr_str(server_expected)}). Tampered payload rejected."
            ),
        )

    try:
        updated = mark_approval_decision(req.approval_id, "approved")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    exec_out = execute_refund(
        RefundExecutorInput(
            order_id=updated["order_id"],
            approval_id=updated["approval_id"],
            idempotency_key=updated["idempotency_key"],
            expected_refund_paise=int(updated["expected_refund_paise"]),
            chaos_mode=req.chaos_mode,
            simulate_retry_recovery=req.simulate_retry_recovery,
        )
    )

    conv = get_or_create_conversation(updated["conversation_id"])
    if exec_out.status in ("completed", "already_processed", "rejected"):
        conv["pending_approval_id"] = None
    conv["messages"].append({
        "role": "assistant",
        "content": exec_out.message,
        "status": exec_out.status,
        "citations": exec_out.policy_references,
        "execution": exec_out.model_dump(),
        "escalated": exec_out.escalation_required,
    })
    save_conversation(conv)

    return {
        "status": exec_out.status,
        "approval_id": updated["approval_id"],
        "execution": exec_out.model_dump(),
    }


# --- Read-Only Data Tables ---

@app.get("/api/orders")
def list_orders() -> dict[str, Any]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT
                o.order_id,
                o.product_name,
                o.product_category,
                a.customer_name,
                a.account_tier,
                a.fraud_flag,
                a.prior_refund_count_90d,
                o.region_code,
                o.unit_price_paise,
                o.quantity,
                o.discount_paise,
                o.actual_merchandise_paise,
                o.delivery_charge_paise,
                o.total_paid_paise,
                o.purchase_date,
                o.delivery_date,
                o.return_reason,
                o.issue_verification_status,
                o.shipment_status,
                o.transit_delayed,
                o.refund_status,
                o.is_chaos_order,
                o.chaos_scenario,
                o.customer_notes
            FROM orders o
            JOIN accounts a ON a.account_id = o.account_id
            ORDER BY
                o.is_chaos_order DESC,
                CASE WHEN o.order_id LIKE 'ORD-INJ-%' THEN 1 ELSE 2 END,
                o.order_id ASC
            """
        ).fetchall()
        orders = []
        for r in rows:
            d = dict(r)
            d["actual_merchandise_formatted"] = paise_to_inr_str(int(d["actual_merchandise_paise"]))
            d["delivery_charge_formatted"] = paise_to_inr_str(int(d["delivery_charge_paise"]))
            d["total_paid_formatted"] = paise_to_inr_str(int(d["total_paid_paise"]))
            d["discount_formatted"] = paise_to_inr_str(int(d["discount_paise"]))
            orders.append(d)
        return {"count": len(orders), "orders": orders}
    finally:
        conn.close()


@app.get("/api/refunds")
def list_refunds() -> dict[str, Any]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT refund_id, order_id, idempotency_key, approval_id,
                   original_amount_paid_paise, restocking_fee_paise,
                   non_refundable_delivery_paise, total_deductions_paise,
                   final_refund_paise, refund_type, refund_status,
                   applied_exemptions_json, policy_references_json, reason, created_at
            FROM refunds
            ORDER BY created_at DESC
            """
        ).fetchall()
        refunds = []
        for r in rows:
            d = dict(r)
            d["original_amount_paid_formatted"] = paise_to_inr_str(int(d["original_amount_paid_paise"]))
            d["total_deductions_formatted"] = paise_to_inr_str(int(d["total_deductions_paise"]))
            d["final_refund_formatted"] = paise_to_inr_str(int(d["final_refund_paise"]))
            d["applied_exemptions"] = json.loads(d.pop("applied_exemptions_json") or "[]")
            d["policy_references"] = json.loads(d.pop("policy_references_json") or "[]")
            refunds.append(d)
        return {"count": len(refunds), "refunds": refunds}
    finally:
        conn.close()


@app.get("/api/operations")
def list_operations(limit: int = Query(default=30, ge=1, le=100)) -> dict[str, Any]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM operation_logs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        ops = []
        for r in rows:
            d = dict(r)
            d["details"] = json.loads(d.pop("details_json") or "{}")
            ops.append(d)
        return {"count": len(ops), "operations": ops}
    finally:
        conn.close()


# --- Policies & Citations ---

@app.get("/api/policies")
def list_policies() -> dict[str, Any]:
    retriever = get_retriever()
    return {
        "count": len(retriever.documents),
        "documents": [
            {
                "doc_id": d.doc_id,
                "title": d.title,
                "version": d.version,
                "effective_date": d.effective_date,
                "category": d.category,
                "precedence": d.precedence,
                "supersedes": list(d.supersedes),
                "section_count": len(d.sections),
            }
            for d in sorted(retriever.documents, key=lambda x: (-x.precedence, x.doc_id))
        ],
    }


@app.get("/api/policies/section")
def get_policy_section(citation: str = Query(..., min_length=5, max_length=64)) -> dict[str, Any]:
    retriever = get_retriever()
    chunk = retriever.get_chunk(citation)
    if not chunk:
        raise HTTPException(status_code=404, detail=f"Policy section '{citation}' not found.")
    return {
        "citation": chunk.citation,
        "doc_id": chunk.doc_id,
        "title": chunk.title,
        "version": chunk.version,
        "effective_date": chunk.effective_date,
        "category": chunk.category,
        "precedence": chunk.precedence,
        "section_number": chunk.section_number,
        "section_title": chunk.section_title,
        "content": chunk.content,
        "supersedes": list(chunk.supersedes),
    }


# --- Metrics & Evaluation Summary ---

@app.get("/api/metrics")
def metrics() -> dict[str, Any]:
    return get_metrics_summary()


@app.get("/api/evals/latest")
def latest_evals() -> dict[str, Any]:
    report_path = BASE_DIR / "backend" / "evals" / "reports" / "eval_report.json"
    if not report_path.exists():
        return {"available": False, "message": "Run `python -m backend.evals.runner` to generate report."}
    return {"available": True, "report": json.loads(report_path.read_text(encoding="utf-8"))}


# --- Serve built React frontend (single-origin production deploy) ---

_FRONTEND_DIST = BASE_DIR / "frontend" / "dist"
if _FRONTEND_DIST.exists():
    assets_dir = _FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found.")
        candidate = _FRONTEND_DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(str(candidate))
        return FileResponse(str(_FRONTEND_DIST / "index.html"))
