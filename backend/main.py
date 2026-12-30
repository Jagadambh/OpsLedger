"""OpsLedger FastAPI application (V3 — 16-Intent, Withdrawal, Session-Isolated & Strict Lifecycle).

Exposes chat, human approval/rejection/withdrawal + execution, session reset, escalations,
read-only database views, policy lookup, per-ticket metrics summary, and evaluation reports.
Every visitor gets an isolated anonymous environment via HttpOnly session cookie.
In production, also serves the built React frontend from frontend/dist.
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from backend.agent.orchestrator import handle_chat_turn
from backend.agent.state import (
    create_escalation,
    get_approval,
    get_or_create_conversation,
    list_conversations,
    list_escalations,
    mark_approval_decision,
    save_conversation,
    withdraw_approval_atomic,
)
from backend.config import (
    ALLOWED_ORIGINS,
    BASE_DIR,
    CHAOS_ORDER_503,
    CHAOS_ORDER_PARTIAL,
    POLICY_RULES_VERSION,
    get_gemini_api_key,
    get_gemini_model,
    get_llm_provider,
)
from backend.database.db import SCHEMA_VERSION, get_connection, get_last_migration_report, init_db
from backend.database.seed import seed_db
from backend.metrics.tracker import get_metrics_summary, record_telemetry
from backend.policies.retriever import get_retriever
from backend.security.rate_limit import enforce_rate_limit
from backend.security.session import reset_session_data, resolve_request_session
from backend.tools.refund_executor import execute_refund
from backend.tools.schemas import RefundExecutorInput, paise_to_inr_str


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    seed_db()
    get_retriever()
    yield


app = FastAPI(
    title="OpsLedger API",
    version="3.0.0",
    description=(
        "AI-powered e-commerce support agent with 16-intent classification, refund withdrawal, "
        "session isolation, deterministic refund rules, human approval lifecycle, "
        "semantic citation grounding, idempotency, versioned DB migrations, and Chaos Mode."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


def get_session_id(request: Request, response: Response) -> str:
    """FastAPI dependency returning a verified, isolated anonymous session ID."""
    return resolve_request_session(request, response)


# --- Request Schemas (strictly forbid extra fields to reject tampered payloads) ---

class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(..., min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=64)
    chaos_mode: bool = False


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str = Field(..., min_length=5, max_length=64)
    decision: Literal["approve", "reject", "cancel"]
    chaos_mode: bool = False
    simulate_retry_recovery: bool = True
    expected_refund_paise: int | None = Field(default=None, ge=0)


class ApprovalWithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str | None = Field(default=None, min_length=5, max_length=64)
    conversation_id: str | None = Field(default=None, max_length=64)
    order_id: str | None = Field(default=None, max_length=32)
    reason: str = Field(default="Withdrawn by customer", max_length=240)


class SessionResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: bool = Field(..., description="Must be true to reset the caller's own session.")


# --- Health & Session Endpoints ---

@app.get("/api/health")
def health_check() -> dict[str, Any]:
    key_present = bool(get_gemini_api_key())
    llm_pref = get_llm_provider()
    return {
        "status": "ok",
        "service": "OpsLedger",
        "version": "3.0.0",
        "schema_version": SCHEMA_VERSION,
        "policy_rules_version": POLICY_RULES_VERSION,
        "llm_provider_config": llm_pref,
        "gemini_configured": key_present and llm_pref in ("auto", "gemini"),
        "gemini_verified": False,  # Never claim Gemini active until an actual API call succeeds
        "llm_mode": "gemini_configured_unverified" if (key_present and llm_pref in ("auto", "gemini")) else "deterministic",
        "model": get_gemini_model() if (key_present and llm_pref in ("auto", "gemini")) else "opsledger-rules-engine",
        "session_isolation": "enabled_anonymous_httponly_cookie",
        "migration_report": get_last_migration_report(),
        "chaos_orders": {
            "temp_503": CHAOS_ORDER_503,
            "partial_failure": CHAOS_ORDER_PARTIAL,
        },
    }


@app.get("/api/session")
def get_session_info(session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    return {
        "session_label": f"Session · {session_id[-6:]}",
        "isolated": True,
        "auth_required": False,
        "note": "Independent anonymous demo environment with 31 seeded orders. Other visitors cannot access your data.",
    }


@app.post("/api/session/reset", dependencies=[Depends(enforce_rate_limit)])
def api_reset_session(
    req: SessionResetRequest,
    session_id: str = Depends(get_session_id),
) -> dict[str, Any]:
    if not req.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation (confirm=true) is required to reset session data.")
    count = reset_session_data(session_id)
    return {
        "status": "reset",
        "seeded_orders": count,
        "session_label": f"Session · {session_id[-6:]}",
        "message": "Your isolated demo session has been reset to the 31 seeded orders. Other visitors are unaffected.",
    }


# --- Chat & Conversation Endpoints (Session-Scoped) ---

@app.post("/api/chat", dependencies=[Depends(enforce_rate_limit)])
def chat(req: ChatRequest, session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    return handle_chat_turn(
        message=req.message,
        conversation_id=req.conversation_id,
        chaos_mode=req.chaos_mode,
        session_id=session_id,
    )


@app.get("/api/conversations")
def api_list_conversations(session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    return {"conversations": list_conversations(session_id=session_id)}


@app.get("/api/conversations/{conversation_id}")
def api_get_conversation(conversation_id: str, session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    try:
        return get_or_create_conversation(
            conversation_id, session_id=session_id, strict_ownership=True
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


# --- Human Approval Lifecycle & Idempotent Refund Execution (Session-Scoped) ---

@app.get("/api/approvals/pending")
def list_pending_approvals(session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    """Read-only queue of active approvals owned by THIS session."""
    conn = get_connection()
    try:
        # Lazily expire stale pending approvals for this session first
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        conn.execute(
            "UPDATE approvals SET status = 'expired', decided_at = ? WHERE session_id = ? AND status IN ('pending','approved') AND expires_at < ?",
            (now_iso, session_id, now_iso),
        )
        conn.commit()
        rows = conn.execute(
            """
            SELECT approval_id, conversation_id, order_id, operation,
                   requested_reason, expected_refund_paise,
                   expected_total_deductions_paise, idempotency_key,
                   breakdown_json, status, created_at, expires_at, decided_at
            FROM approvals
            WHERE session_id = ? AND status IN ('pending', 'pending_reconciliation', 'failed')
            ORDER BY created_at DESC
            LIMIT 50
            """,
            (session_id,),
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


@app.post("/api/approvals/withdraw", dependencies=[Depends(enforce_rate_limit)])
def withdraw_approval(req: ApprovalWithdrawRequest, session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    """Atomically withdraw an active refund request/approval owned by THIS session."""
    if not req.approval_id and not req.conversation_id and not req.order_id:
        raise HTTPException(status_code=400, detail="Provide approval_id, conversation_id, or order_id.")
    t_w = time.perf_counter()
    res = withdraw_approval_atomic(
        session_id=session_id,
        approval_id=req.approval_id,
        conversation_id=req.conversation_id,
        order_id=req.order_id,
        reason=req.reason,
    )
    w_ms = round((time.perf_counter() - t_w) * 1000, 2)
    outcome = res["outcome"]

    if outcome == "none_active" and req.approval_id:
        # Never leak whether an approval exists in another visitor's session
        raise HTTPException(status_code=404, detail=f"Approval '{req.approval_id}' not found in your session.")

    target_conv_id = res.get("conversation_id") or req.conversation_id
    if target_conv_id:
        conv = get_or_create_conversation(target_conv_id, session_id=session_id)
        if outcome == "withdrawn":
            conv["pending_approval_id"] = None
            conv["active_intent"] = "REFUND_WITHDRAWAL"
        esc = None
        if outcome == "already_executed":
            esc = create_escalation(
                session_id,
                "withdrawal_after_execution",
                f"Withdrawal attempted after refund already executed on {res['order_id']} ({res.get('refund_id')}).",
                conversation_id=target_conv_id,
                order_id=res.get("order_id"),
                policy_references=["POL-REF-01 §2.2"],
            )
        msg_text = res["message"] + (f"\n\nEscalation created: `{esc['escalation_id']}`." if esc else "")
        conv["messages"].append({
            "role": "assistant",
            "content": msg_text,
            "status": "refund_withdrawn" if outcome == "withdrawn" else outcome,
            "intent": "REFUND_WITHDRAWAL",
            "read_only": outcome != "withdrawn",
            "citations": ["POL-REF-01 §2.2"] if outcome == "already_executed" else [],
            "escalation": esc,
            "escalated": esc is not None,
        })
        if isinstance(conv.get("last_trace"), dict):
            conv["last_trace"]["approval_status"] = res.get("status")
            conv["last_trace"]["withdrawal"] = res
        save_conversation(conv)

    record_telemetry(
        latency_ms=w_ms,
        provider="deterministic",
        model="approval_withdrawal",
        conversation_id=target_conv_id,
        session_id=session_id,
        event_kind="withdrawal",
    )
    return res


@app.post("/api/approvals/decide", dependencies=[Depends(enforce_rate_limit)])
def decide_approval(req: ApprovalDecisionRequest, session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    apr = get_approval(req.approval_id, session_id=session_id)
    if not apr:
        # Never leak whether an approval exists in another visitor's session
        raise HTTPException(status_code=404, detail=f"Approval '{req.approval_id}' not found in your session.")

    if req.decision in ("reject", "cancel"):
        target_status = "rejected" if req.decision == "reject" else "cancelled"
        try:
            updated = mark_approval_decision(req.approval_id, target_status, session_id=session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        conv = get_or_create_conversation(apr["conversation_id"], session_id=session_id)
        conv["pending_approval_id"] = None
        conv["messages"].append({
            "role": "assistant",
            "content": (
                f"Approval `{req.approval_id}` for order **{apr['order_id']}** was **{target_status}** by the operator. "
                "No database modification or refund was performed."
            ),
            "status": f"approval_{target_status}",
            "citations": [],
        })
        save_conversation(conv)
        return {
            "status": target_status,
            "approval": updated,
            "execution": None,
            "message": f"Refund for {apr['order_id']} was {target_status}. Database unchanged.",
        }

    # Verify optional client echo strictly against authoritative server record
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
        updated = mark_approval_decision(req.approval_id, "approved", session_id=session_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    t_exec = time.perf_counter()
    exec_out = execute_refund(
        RefundExecutorInput(
            order_id=updated["order_id"],
            approval_id=updated["approval_id"],
            idempotency_key=updated["idempotency_key"],
            expected_refund_paise=int(updated["expected_refund_paise"]),
            chaos_mode=req.chaos_mode,
            simulate_retry_recovery=req.simulate_retry_recovery,
        ),
        session_id=session_id,
    )
    exec_latency_ms = round((time.perf_counter() - t_exec) * 1000, 2)

    dup_prevented = exec_out.status == "already_processed" or (
        exec_out.status == "rejected"
        and any(k in exec_out.message.lower() for k in ("duplicate", "already refunded", "unique constraint"))
    )
    record_telemetry(
        latency_ms=exec_latency_ms,
        provider="deterministic",
        model="refund_executor",
        conversation_id=updated["conversation_id"],
        session_id=session_id,
        event_kind="refund_execution",
        duplicate_prevented=dup_prevented,
    )

    conv = get_or_create_conversation(updated["conversation_id"], session_id=session_id)
    if exec_out.status in ("completed", "already_processed", "rejected"):
        conv["pending_approval_id"] = None

    latest_apr = get_approval(updated["approval_id"], session_id=session_id)
    exec_dict = exec_out.model_dump()
    exec_dict["execution_latency_ms"] = exec_latency_ms
    exec_dict["approval_status_after"] = latest_apr["status"] if latest_apr else None

    conv["messages"].append({
        "role": "assistant",
        "content": exec_out.message,
        "status": exec_out.status,
        "citations": exec_out.policy_references,
        "execution": exec_dict,
        "escalated": exec_out.escalation_required,
    })
    # Append execution summary to last trace for complete end-to-end observability
    if isinstance(conv.get("last_trace"), dict):
        conv["last_trace"]["execution"] = {
            "status": exec_out.status,
            "attempts": exec_out.attempts,
            "retry_log": exec_out.retry_log,
            "execution_latency_ms": exec_latency_ms,
            "refund_id": exec_out.refund_id,
            "final_refund_formatted": exec_out.final_refund_formatted,
        }
        conv["last_trace"]["approval_status"] = latest_apr["status"] if latest_apr else None
    save_conversation(conv)

    return {
        "status": exec_out.status,
        "approval_id": updated["approval_id"],
        "approval_status": latest_apr["status"] if latest_apr else updated["status"],
        "execution": exec_dict,
    }


# --- Read-Only Data Tables (Session-Scoped) ---

@app.get("/api/orders")
def list_orders(session_id: str = Depends(get_session_id)) -> dict[str, Any]:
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
            JOIN accounts a ON a.session_id = o.session_id AND a.account_id = o.account_id
            WHERE o.session_id = ?
            ORDER BY
                o.is_chaos_order DESC,
                CASE WHEN o.order_id LIKE 'ORD-INJ-%' THEN 1 ELSE 2 END,
                o.order_id ASC
            """,
            (session_id,),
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
def list_refunds(session_id: str = Depends(get_session_id)) -> dict[str, Any]:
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
            WHERE session_id = ?
            ORDER BY created_at DESC
            """,
            (session_id,),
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
def list_operations(
    limit: int = Query(default=30, ge=1, le=100),
    session_id: str = Depends(get_session_id),
) -> dict[str, Any]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM operation_logs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        ops = []
        for r in rows:
            d = dict(r)
            d["details"] = json.loads(d.pop("details_json") or "{}")
            ops.append(d)
        return {"count": len(ops), "operations": ops}
    finally:
        conn.close()


@app.get("/api/escalations")
def api_list_escalations(
    limit: int = Query(default=30, ge=1, le=100),
    session_id: str = Depends(get_session_id),
) -> dict[str, Any]:
    escs = list_escalations(session_id=session_id, limit=limit)
    return {"count": len(escs), "escalations": escs}


# --- Policies & Citations (Shared Read-Only Knowledge Base) ---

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


# --- Metrics (Session-Scoped) & Evaluation Summary ---

@app.get("/api/metrics")
def metrics(session_id: str = Depends(get_session_id)) -> dict[str, Any]:
    return get_metrics_summary(session_id=session_id)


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
