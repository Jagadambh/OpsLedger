"""SQLite-backed conversation memory & human approval state manager.

Handles multi-turn state persistence, approval creation bound to order+amount+fingerprint,
automatic invalidation of stale approvals when the request or order changes, and safe
human approve/reject actions.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend.config import APPROVAL_TTL_SECONDS
from backend.database.db import get_connection, write_transaction
from backend.tools.schemas import EligibilityOutput


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _now_iso() -> str:
    return _now().isoformat()


def get_or_create_conversation(conversation_id: str | None = None, db_path: Path | None = None) -> dict[str, Any]:
    cid = conversation_id or f"CONV-{uuid.uuid4().hex[:8].upper()}"
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT * FROM conversations WHERE conversation_id = ?", (cid,)).fetchone()
        if row:
            return {
                "conversation_id": row["conversation_id"],
                "title": row["title"],
                "active_order_id": row["active_order_id"],
                "active_reason": row["active_reason"],
                "pending_approval_id": row["pending_approval_id"],
                "messages": json.loads(row["messages_json"] or "[]"),
                "last_trace": json.loads(row["last_trace_json"]) if row["last_trace_json"] else None,
                "updated_at": row["updated_at"],
            }
    finally:
        conn.close()

    now = _now_iso()
    with write_transaction(db_path) as wconn:
        wconn.execute(
            """
            INSERT INTO conversations
            (conversation_id, title, active_order_id, active_reason,
             pending_approval_id, messages_json, last_trace_json, updated_at)
            VALUES (?, ?, NULL, NULL, NULL, '[]', NULL, ?)
            """,
            (cid, "New Support Ticket", now),
        )
    return {
        "conversation_id": cid,
        "title": "New Support Ticket",
        "active_order_id": None,
        "active_reason": None,
        "pending_approval_id": None,
        "messages": [],
        "last_trace": None,
        "updated_at": now,
    }


def save_conversation(state: dict[str, Any], db_path: Path | None = None) -> None:
    now = _now_iso()
    state["updated_at"] = now
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE conversations
            SET title = ?, active_order_id = ?, active_reason = ?,
                pending_approval_id = ?, messages_json = ?, last_trace_json = ?,
                updated_at = ?
            WHERE conversation_id = ?
            """,
            (
                state["title"],
                state.get("active_order_id"),
                state.get("active_reason"),
                state.get("pending_approval_id"),
                json.dumps(state["messages"]),
                json.dumps(state["last_trace"]) if state.get("last_trace") is not None else None,
                now,
                state["conversation_id"],
            ),
        )


def list_conversations(limit: int = 30, db_path: Path | None = None) -> list[dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT conversation_id, title, active_order_id, pending_approval_id,
                   messages_json, updated_at
            FROM conversations
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            msgs = json.loads(r["messages_json"] or "[]")
            out.append({
                "conversation_id": r["conversation_id"],
                "title": r["title"],
                "active_order_id": r["active_order_id"],
                "pending_approval_id": r["pending_approval_id"],
                "message_count": len(msgs),
                "updated_at": r["updated_at"],
            })
        return out
    finally:
        conn.close()


def invalidate_pending_approvals(
    conversation_id: str,
    reason_note: str = "Request or order changed",
    db_path: Path | None = None,
) -> int:
    """Invalidate any open pending/approved approvals for a conversation when request changes."""
    now = _now_iso()
    with write_transaction(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE approvals
            SET status = 'invalidated', decided_at = ?
            WHERE conversation_id = ? AND status IN ('pending', 'approved')
            """,
            (now, conversation_id),
        )
        return cur.rowcount


def create_approval_request(
    conversation_id: str,
    eligibility: EligibilityOutput,
    db_path: Path | None = None,
    ttl_seconds: int = APPROVAL_TTL_SECONDS,
) -> dict[str, Any]:
    """Create a pending human approval bound to exact order, amount, operation & fingerprint."""
    invalidate_pending_approvals(conversation_id, "Replaced by updated evaluation", db_path=db_path)

    approval_id = f"APR-{uuid.uuid4().hex[:10].upper()}"
    idempotency_key = f"idemp-{eligibility.order_id.lower()}-{uuid.uuid4().hex[:10]}"
    now_dt = _now()
    expires_dt = now_dt + timedelta(seconds=ttl_seconds)
    breakdown = eligibility.model_dump()

    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO approvals
            (approval_id, conversation_id, order_id, operation, requested_reason,
             expected_refund_paise, expected_total_deductions_paise,
             order_state_fingerprint, idempotency_key, breakdown_json,
             status, created_at, expires_at, decided_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
            """,
            (
                approval_id,
                conversation_id,
                eligibility.order_id,
                eligibility.requested_operation,
                eligibility.requested_reason,
                eligibility.final_refund_paise,
                eligibility.total_deductions_paise,
                eligibility.order_state_fingerprint,
                idempotency_key,
                json.dumps(breakdown),
                now_dt.isoformat(),
                expires_dt.isoformat(),
            ),
        )
    return {
        "approval_id": approval_id,
        "conversation_id": conversation_id,
        "order_id": eligibility.order_id,
        "operation": eligibility.requested_operation,
        "requested_reason": eligibility.requested_reason,
        "expected_refund_paise": eligibility.final_refund_paise,
        "expected_total_deductions_paise": eligibility.total_deductions_paise,
        "idempotency_key": idempotency_key,
        "status": "pending",
        "expires_at": expires_dt.isoformat(),
        "breakdown": breakdown,
    }


def get_approval(approval_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["breakdown"] = json.loads(d["breakdown_json"])
        return d
    finally:
        conn.close()


def mark_approval_decision(approval_id: str, decision: str, db_path: Path | None = None) -> dict[str, Any]:
    """Transition a pending approval to 'approved' or 'rejected' (never bypasses executed/invalidated)."""
    if decision not in ("approved", "rejected"):
        raise ValueError(f"Invalid decision: {decision}")
    now_dt = _now()
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if not row:
            raise ValueError(f"Approval '{approval_id}' not found.")
        if row["status"] == "executed" and decision == "approved":
            # Safe idempotent repeat click on already executed approval
            out = dict(row)
            out["breakdown"] = json.loads(out["breakdown_json"])
            return out
        if row["status"] == "approved" and decision == "approved":
            out = dict(row)
            out["breakdown"] = json.loads(out["breakdown_json"])
            return out
        if row["status"] != "pending":
            raise ValueError(
                f"Approval '{approval_id}' cannot be {decision} because its status is '{row['status']}'."
            )
        expires_at = datetime.fromisoformat(row["expires_at"])
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if now_dt > expires_at:
            conn.execute(
                "UPDATE approvals SET status = 'expired', decided_at = ? WHERE approval_id = ?",
                (now_dt.isoformat(), approval_id),
            )
            raise ValueError(f"Approval '{approval_id}' has expired. Please re-evaluate the order.")

        conn.execute(
            "UPDATE approvals SET status = ?, decided_at = ? WHERE approval_id = ?",
            (decision, now_dt.isoformat(), approval_id),
        )
        updated = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        out = dict(updated)
        out["breakdown"] = json.loads(out["breakdown_json"])
        return out
