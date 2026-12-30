"""Session-isolated SQLite conversation memory, escalations, and approval lifecycle (V3).

Adds atomic `withdraw_approval_atomic()` handling concurrent withdrawal vs execution cleanly:
- Pending / approved / failed / pending_reconciliation -> immediately transitions to `cancelled`
  (withdrawn), logs `refund_withdrawal` audit record, clears `pending_approval_id`, prevents execution!
- Already `executed` -> NEVER reverses/erases a completed refund; reports exact committed refund ID!
- Always preserves `expired` persistence outside rolled-back transactions.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend.config import APPROVAL_TTL_SECONDS, DEFAULT_SESSION_ID
from backend.database.db import get_connection, write_transaction
from backend.tools.schemas import EligibilityOutput


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _now_iso() -> str:
    return _now().isoformat()


def _expire_stale_pending_approvals(session_id: str, db_path: Path | None = None) -> int:
    now_iso = _now_iso()
    with write_transaction(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE approvals
            SET status = 'expired', decided_at = ?
            WHERE session_id = ? AND status IN ('pending', 'approved') AND expires_at < ?
            """,
            (now_iso, session_id, now_iso),
        )
        return cur.rowcount


def _sync_message_approvals(messages: list[dict[str, Any]], session_id: str, db_path: Path | None = None) -> list[dict[str, Any]]:
    apr_ids = [
        m["approval"]["approval_id"]
        for m in messages
        if isinstance(m.get("approval"), dict) and m["approval"].get("approval_id")
    ]
    if not apr_ids:
        return messages
    placeholders = ",".join("?" for _ in apr_ids)
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT approval_id, status, decided_at FROM approvals WHERE session_id = ? AND approval_id IN ({placeholders})",
            [session_id, *apr_ids],
        ).fetchall()
        status_map = {r["approval_id"]: (r["status"], r["decided_at"]) for r in rows}
    finally:
        conn.close()

    for m in messages:
        apr = m.get("approval")
        if isinstance(apr, dict) and apr.get("approval_id") in status_map:
            live_status, decided_at = status_map[apr["approval_id"]]
            apr["status"] = live_status
            if decided_at:
                apr["decided_at"] = decided_at
    return messages


def get_or_create_conversation(
    conversation_id: str | None = None,
    db_path: Path | None = None,
    session_id: str = DEFAULT_SESSION_ID,
    *,
    strict_ownership: bool = False,
) -> dict[str, Any]:
    _expire_stale_pending_approvals(session_id, db_path=db_path)
    cid = conversation_id or f"CONV-{uuid.uuid4().hex[:10].upper()}"
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT * FROM conversations WHERE conversation_id = ?", (cid,)).fetchone()
    finally:
        conn.close()

    if row is not None:
        if row["session_id"] != session_id:
            if strict_ownership:
                raise PermissionError("Access denied: conversation belongs to a different session.")
            cid = f"CONV-{uuid.uuid4().hex[:10].upper()}"
        else:
            msgs = _sync_message_approvals(json.loads(row["messages_json"] or "[]"), session_id, db_path=db_path)
            pending_id = row["pending_approval_id"]
            if pending_id:
                apr = get_approval(pending_id, db_path=db_path, session_id=session_id)
                if not apr or apr["status"] not in ("pending", "approved", "pending_reconciliation", "failed"):
                    pending_id = None
            return {
                "conversation_id": row["conversation_id"],
                "session_id": row["session_id"],
                "title": row["title"],
                "active_order_id": row["active_order_id"],
                "active_reason": row["active_reason"],
                "active_intent": row["active_intent"],
                "awaiting_field": row["awaiting_field"],
                "pending_approval_id": pending_id,
                "messages": msgs,
                "last_trace": json.loads(row["last_trace_json"]) if row["last_trace_json"] else None,
                "updated_at": row["updated_at"],
            }

    now = _now_iso()
    with write_transaction(db_path) as wconn:
        wconn.execute(
            """
            INSERT INTO conversations
            (conversation_id, session_id, title, active_order_id, active_reason,
             active_intent, awaiting_field, pending_approval_id, messages_json, last_trace_json, updated_at)
            VALUES (?, ?, 'New Support Ticket', NULL, NULL, NULL, NULL, NULL, '[]', NULL, ?)
            """,
            (cid, session_id, now),
        )
    return {
        "conversation_id": cid, "session_id": session_id, "title": "New Support Ticket",
        "active_order_id": None, "active_reason": None, "active_intent": None,
        "awaiting_field": None, "pending_approval_id": None, "messages": [],
        "last_trace": None, "updated_at": now,
    }


def save_conversation(state: dict[str, Any], db_path: Path | None = None) -> None:
    now = _now_iso()
    state["updated_at"] = now
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE conversations
            SET title = ?, active_order_id = ?, active_reason = ?,
                active_intent = ?, awaiting_field = ?, pending_approval_id = ?,
                messages_json = ?, last_trace_json = ?, updated_at = ?
            WHERE conversation_id = ? AND session_id = ?
            """,
            (
                state["title"], state.get("active_order_id"), state.get("active_reason"),
                state.get("active_intent"), state.get("awaiting_field"),
                state.get("pending_approval_id"), json.dumps(state["messages"]),
                json.dumps(state["last_trace"]) if state.get("last_trace") is not None else None,
                now, state["conversation_id"], state["session_id"],
            ),
        )


def list_conversations(limit: int = 30, db_path: Path | None = None, session_id: str = DEFAULT_SESSION_ID) -> list[dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT conversation_id, title, active_order_id, active_intent,
                   pending_approval_id, messages_json, updated_at
            FROM conversations WHERE session_id = ?
            ORDER BY updated_at DESC LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
        return [
            {
                "conversation_id": r["conversation_id"], "title": r["title"],
                "active_order_id": r["active_order_id"], "active_intent": r["active_intent"],
                "pending_approval_id": r["pending_approval_id"],
                "message_count": len(json.loads(r["messages_json"] or "[]")),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def invalidate_pending_approvals(
    conversation_id: str,
    reason_note: str = "Request or order changed",
    db_path: Path | None = None,
    session_id: str = DEFAULT_SESSION_ID,
) -> int:
    now = _now_iso()
    with write_transaction(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE approvals SET status = 'invalidated', decided_at = ?
            WHERE session_id = ? AND conversation_id = ? AND status IN ('pending', 'approved')
            """,
            (now, session_id, conversation_id),
        )
        return cur.rowcount


def withdraw_approval_atomic(
    *,
    session_id: str,
    approval_id: str | None = None,
    conversation_id: str | None = None,
    order_id: str | None = None,
    reason: str = "Withdrawn by customer",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically withdraw an active refund request/approval inside BEGIN IMMEDIATE.

    Prevents execution immediately, clears staff queue & pending_approval_id, logs audit
    entry, and NEVER reverses or erases an already-executed refund!
    """
    now_iso = _now_iso()
    with write_transaction(db_path) as conn:
        row = None
        if approval_id:
            row = conn.execute(
                "SELECT * FROM approvals WHERE session_id = ? AND approval_id = ?",
                (session_id, approval_id),
            ).fetchone()
        elif order_id:
            # When an explicit order_id is provided, NEVER withdraw a different order's approval!
            if conversation_id:
                row = conn.execute(
                    """
                    SELECT * FROM approvals
                    WHERE session_id = ? AND conversation_id = ? AND order_id = ?
                      AND status IN ('pending', 'approved', 'failed', 'pending_reconciliation', 'executed')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (session_id, conversation_id, order_id),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT * FROM approvals
                    WHERE session_id = ? AND order_id = ?
                      AND status IN ('pending', 'approved', 'failed', 'pending_reconciliation', 'executed')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (session_id, order_id),
                ).fetchone()
        elif conversation_id:
            row = conn.execute(
                """
                SELECT * FROM approvals
                WHERE session_id = ? AND conversation_id = ?
                  AND status IN ('pending', 'approved', 'failed', 'pending_reconciliation', 'executed')
                ORDER BY created_at DESC LIMIT 1
                """,
                (session_id, conversation_id),
            ).fetchone()
            if row is None:
                # Check if user has multiple active pending approvals across other conversations
                active_rows = conn.execute(
                    """
                    SELECT approval_id, order_id, status FROM approvals
                    WHERE session_id = ? AND status IN ('pending', 'approved', 'pending_reconciliation', 'failed')
                    ORDER BY created_at DESC
                    """,
                    (session_id,),
                ).fetchall()
                if len(active_rows) > 1:
                    return {
                        "outcome": "multiple_matches",
                        "approval_id": None,
                        "order_id": None,
                        "status": None,
                        "matches": [dict(r) for r in active_rows],
                        "message": (
                            "You have multiple active refund requests in this session ("
                            + ", ".join(f"`{r['order_id']}` / `{r['approval_id']}`" for r in active_rows)
                            + "). Please specify which **order ID** you would like to withdraw."
                        ),
                    }
                if len(active_rows) == 1:
                    row = conn.execute(
                        "SELECT * FROM approvals WHERE session_id = ? AND approval_id = ?",
                        (session_id, active_rows[0]["approval_id"]),
                    ).fetchone()

        if row is None:
            return {
                "outcome": "none_active",
                "approval_id": None,
                "order_id": order_id,
                "status": None,
                "message": "No active refund request was found to withdraw. Your order and ledger are unchanged.",
            }

        cur_status = row["status"]
        target_apr_id = row["approval_id"]
        target_ord_id = row["order_id"]

        if cur_status == "executed":
            ref_row = conn.execute(
                "SELECT refund_id, final_refund_paise FROM refunds WHERE session_id = ? AND order_id = ?",
                (session_id, target_ord_id),
            ).fetchone()
            ref_id = ref_row["refund_id"] if ref_row else "existing transaction"
            return {
                "outcome": "already_executed",
                "approval_id": target_apr_id,
                "order_id": target_ord_id,
                "status": "executed",
                "refund_id": ref_id,
                "message": (
                    f"Refund for **{target_ord_id}** has **already been executed** (`{ref_id}`). "
                    "Completed refunds cannot be automatically reversed or erased — I will escalate "
                    "this ticket if you need manual reversal assistance."
                ),
            }

        if cur_status in ("cancelled", "rejected", "expired", "invalidated"):
            return {
                "outcome": "already_inactive",
                "approval_id": target_apr_id,
                "order_id": target_ord_id,
                "status": cur_status,
                "message": f"Approval `{target_apr_id}` for **{target_ord_id}** is already `{cur_status}`. No refund will execute.",
            }

        # Atomic transition: pending/approved/failed/pending_reconciliation -> cancelled (withdrawn!)
        conn.execute(
            "UPDATE approvals SET status = 'cancelled', decided_at = ? WHERE session_id = ? AND approval_id = ?",
            (now_iso, session_id, target_apr_id),
        )
        conn.execute(
            "UPDATE conversations SET pending_approval_id = NULL, updated_at = ? WHERE session_id = ? AND pending_approval_id = ?",
            (now_iso, session_id, target_apr_id),
        )
        conn.execute(
            """
            INSERT INTO operation_logs
            (op_id, session_id, order_id, conversation_id, idempotency_key, operation_type,
             status, attempts, duration_ms, details_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'refund_withdrawal', 'withdrawn', 1, 0.0, ?, ?, ?)
            """,
            (
                f"OP-{uuid.uuid4().hex[:10].upper()}",
                session_id,
                target_ord_id,
                row["conversation_id"],
                row["idempotency_key"],
                json.dumps({"approval_id": target_apr_id, "previous_status": cur_status, "reason": reason}),
                now_iso,
                now_iso,
            ),
        )
        return {
            "outcome": "withdrawn",
            "approval_id": target_apr_id,
            "order_id": target_ord_id,
            "conversation_id": row["conversation_id"],
            "previous_status": cur_status,
            "status": "cancelled",
            "message": (
                f"Your refund request (`{target_apr_id}`) for order **{target_ord_id}** has been "
                "**withdrawn and cancelled**. It has been removed from the Ops Staff queue and cannot "
                "be executed. Your order and refund ledger remain unchanged."
            ),
        }


def create_approval_request(
    conversation_id: str,
    eligibility: EligibilityOutput,
    db_path: Path | None = None,
    ttl_seconds: int = APPROVAL_TTL_SECONDS,
    session_id: str = DEFAULT_SESSION_ID,
) -> dict[str, Any]:
    invalidate_pending_approvals(conversation_id, "Replaced by updated evaluation", db_path=db_path, session_id=session_id)

    approval_id = f"APR-{uuid.uuid4().hex[:10].upper()}"
    idempotency_key = f"idemp-{eligibility.order_id.lower()}-{uuid.uuid4().hex[:10]}"
    now_dt = _now()
    expires_dt = now_dt + timedelta(seconds=ttl_seconds)
    breakdown = eligibility.model_dump()

    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO approvals
            (approval_id, session_id, conversation_id, order_id, operation, requested_reason,
             expected_refund_paise, expected_total_deductions_paise,
             order_state_fingerprint, idempotency_key, breakdown_json,
             status, created_at, expires_at, decided_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
            """,
            (
                approval_id, session_id, conversation_id, eligibility.order_id,
                eligibility.requested_operation, eligibility.requested_reason,
                eligibility.final_refund_paise, eligibility.total_deductions_paise,
                eligibility.order_state_fingerprint, idempotency_key, json.dumps(breakdown),
                now_dt.isoformat(), expires_dt.isoformat(),
            ),
        )
    return {
        "approval_id": approval_id, "session_id": session_id, "conversation_id": conversation_id,
        "order_id": eligibility.order_id, "operation": eligibility.requested_operation,
        "requested_reason": eligibility.requested_reason,
        "expected_refund_paise": eligibility.final_refund_paise,
        "expected_total_deductions_paise": eligibility.total_deductions_paise,
        "idempotency_key": idempotency_key, "status": "pending",
        "expires_at": expires_dt.isoformat(), "breakdown": breakdown,
    }


def get_approval(approval_id: str, db_path: Path | None = None, session_id: str = DEFAULT_SESSION_ID) -> dict[str, Any] | None:
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ? AND session_id = ?",
            (approval_id, session_id),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["breakdown"] = json.loads(d["breakdown_json"])
        return d
    finally:
        conn.close()


def mark_approval_decision(
    approval_id: str,
    decision: str,
    db_path: Path | None = None,
    session_id: str = DEFAULT_SESSION_ID,
) -> dict[str, Any]:
    if decision not in ("approved", "rejected", "cancelled"):
        raise ValueError(f"Invalid decision: {decision}")

    now_dt = _now()
    expired_error: str | None = None

    with write_transaction(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ? AND session_id = ?",
            (approval_id, session_id),
        ).fetchone()
        if not row:
            raise ValueError(f"Approval '{approval_id}' not found in this session.")

        current_status = row["status"]
        if decision == "approved" and current_status in ("executed", "approved", "pending_reconciliation", "failed"):
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if current_status != "executed" and now_dt > expires_at:
                conn.execute(
                    "UPDATE approvals SET status = 'expired', decided_at = ? WHERE approval_id = ? AND session_id = ?",
                    (now_dt.isoformat(), approval_id, session_id),
                )
                expired_error = f"Approval '{approval_id}' has expired. Please re-evaluate the order."
            else:
                out = dict(row)
                out["breakdown"] = json.loads(out["breakdown_json"])
                return out
        elif current_status != "pending":
            raise ValueError(f"Approval '{approval_id}' cannot be {decision} because its status is '{current_status}'.")
        else:
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if now_dt > expires_at:
                conn.execute(
                    "UPDATE approvals SET status = 'expired', decided_at = ? WHERE approval_id = ? AND session_id = ?",
                    (now_dt.isoformat(), approval_id, session_id),
                )
                expired_error = f"Approval '{approval_id}' has expired. Please re-evaluate the order."
            else:
                conn.execute(
                    "UPDATE approvals SET status = ?, decided_at = ? WHERE approval_id = ? AND session_id = ?",
                    (decision, now_dt.isoformat(), approval_id, session_id),
                )
                updated = conn.execute(
                    "SELECT * FROM approvals WHERE approval_id = ? AND session_id = ?",
                    (approval_id, session_id),
                ).fetchone()
                out = dict(updated)
                out["breakdown"] = json.loads(out["breakdown_json"])
                return out

    if expired_error:
        raise ValueError(expired_error)
    raise ValueError(f"Could not update approval '{approval_id}'.")


def create_escalation(
    session_id: str,
    category: str,
    summary: str,
    *,
    conversation_id: str | None = None,
    order_id: str | None = None,
    policy_references: list[str] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    esc_id = f"ESC-{uuid.uuid4().hex[:8].upper()}"
    now_iso = _now_iso()
    refs = policy_references or []
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO escalations
            (escalation_id, session_id, conversation_id, order_id, category,
             summary, policy_references_json, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
            """,
            (esc_id, session_id, conversation_id, order_id, category, summary, json.dumps(refs), now_iso),
        )
    return {
        "escalation_id": esc_id, "session_id": session_id, "conversation_id": conversation_id,
        "order_id": order_id, "category": category, "summary": summary,
        "policy_references": refs, "status": "open", "created_at": now_iso,
    }


def list_escalations(session_id: str = DEFAULT_SESSION_ID, db_path: Path | None = None, limit: int = 50) -> list[dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM escalations WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["policy_references"] = json.loads(d.pop("policy_references_json") or "[]")
            out.append(d)
        return out
    finally:
        conn.close()
