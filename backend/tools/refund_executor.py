"""Tool 3: Session-Isolated Refund Executor.

Executes approved refunds strictly inside atomic SQLite BEGIN IMMEDIATE transactions.
Guarantees:
1. Session ownership check: caller cannot approve/execute another visitor's approval.
2. Mandatory valid, non-expired, human-approved record bound to order + exact amount + operation.
3. Persists expired/invalidated/failed/pending_reconciliation statuses cleanly (no accidental rollback!).
4. Idempotency key replay returns original transaction without re-executing.
5. DB-level UNIQUE(session_id, order_id) blocks duplicate refunds even with different keys.
6. Narrowly scoped partial-failure reconciliation checks operation_logs for our OWN
   (session_id, order_id, idempotency_key) entry — unrelated order mutations stay rejected!
7. Chaos Mode support for ORD-CHAOS-503 & ORD-CHAOS-PARTIAL with accurate retry logs & timings.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import (
    CHAOS_BASE_BACKOFF_SECONDS,
    CHAOS_MAX_RETRIES,
    CHAOS_ORDER_503,
    CHAOS_ORDER_PARTIAL,
    DEFAULT_SESSION_ID,
)
from backend.database.db import get_connection, write_transaction
from backend.tools.eligibility_engine import evaluate_eligibility
from backend.tools.schemas import (
    EligibilityInput,
    RefundExecutorInput,
    RefundExecutorOutput,
    paise_to_inr_str,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _fetch_existing_refund(
    order_id: str,
    idempotency_key: str,
    session_id: str,
    db_path: Path | None,
) -> dict[str, Any] | None:
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT * FROM refunds
            WHERE session_id = ? AND (idempotency_key = ? OR order_id = ?)
            LIMIT 1
            """,
            (session_id, idempotency_key, order_id),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _record_operation_log(
    db_path: Path | None,
    session_id: str,
    order_id: str,
    idempotency_key: str,
    operation_type: str,
    status: str,
    attempts: int,
    duration_ms: float,
    details: dict[str, Any],
    conversation_id: str | None = None,
) -> None:
    now = _now_iso()
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO operation_logs
            (op_id, session_id, order_id, conversation_id, idempotency_key, operation_type,
             status, attempts, duration_ms, details_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"OP-{uuid.uuid4().hex[:10].upper()}",
                session_id,
                order_id,
                conversation_id,
                idempotency_key,
                operation_type,
                status,
                attempts,
                round(duration_ms, 2),
                json.dumps(details),
                now,
                now,
            ),
        )


def _update_approval_status(db_path: Path | None, approval_id: str, status: str) -> None:
    now_iso = _now_iso()
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE approvals SET status = ?, decided_at = ? WHERE approval_id = ?",
            (status, now_iso, approval_id),
        )


def execute_refund(
    inp: RefundExecutorInput,
    db_path: Path | None = None,
    reference_date: date | None = None,
    session_id: str = DEFAULT_SESSION_ID,
    sleep_fn=time.sleep,
) -> RefundExecutorOutput:
    """Execute an approved refund atomically with session isolation, idempotency & Chaos Mode."""
    t_start = time.perf_counter()
    retry_log: list[dict[str, Any]] = []
    now_dt = datetime.now(timezone.utc)

    # 1. Check idempotency / existing refund strictly inside this session
    existing = _fetch_existing_refund(inp.order_id, inp.idempotency_key, session_id, db_path)
    if existing is not None:
        same_key = existing["idempotency_key"] == inp.idempotency_key
        if same_key and existing["order_id"] == inp.order_id:
            return RefundExecutorOutput(
                status="already_processed",
                order_id=existing["order_id"],
                refund_id=existing["refund_id"],
                idempotency_key=existing["idempotency_key"],
                approval_id=existing["approval_id"] or inp.approval_id,
                original_amount_paid_paise=int(existing["original_amount_paid_paise"]),
                total_deductions_paise=int(existing["total_deductions_paise"]),
                final_refund_paise=int(existing["final_refund_paise"]),
                final_refund_formatted=paise_to_inr_str(int(existing["final_refund_paise"])),
                refund_type=existing["refund_type"],
                attempts=1,
                retry_log=[],
                message=(
                    f"Idempotent replay: refund {existing['refund_id']} for order {existing['order_id']} "
                    f"({paise_to_inr_str(int(existing['final_refund_paise']))}) was already committed. "
                    "No duplicate transaction created."
                ),
                policy_references=json.loads(existing["policy_references_json"] or "[]"),
                idempotent_replay=True,
            )
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            refund_id=existing["refund_id"],
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            original_amount_paid_paise=int(existing["original_amount_paid_paise"]),
            total_deductions_paise=int(existing["total_deductions_paise"]),
            final_refund_paise=0,
            final_refund_formatted="₹0",
            refund_type="ineligible",
            attempts=1,
            retry_log=[],
            message=(
                f"Duplicate refund rejected: order {inp.order_id} was already refunded via "
                f"{existing['refund_id']} (key={existing['idempotency_key']}). "
                "Database uniqueness constraint prevents a second refund even with a new idempotency key [POL-REF-01 §2.2]."
            ),
            policy_references=["POL-REF-01 §2.2"],
            idempotent_replay=False,
        )

    # 2. Validate mandatory human approval record AND session ownership
    conn = get_connection(db_path)
    try:
        apr = conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ? AND session_id = ?",
            (inp.approval_id, session_id),
        ).fetchone()
    finally:
        conn.close()

    if apr is None:
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            message="Refund blocked: no matching human approval record exists for this session [POL-FRD-04 §3.1].",
            policy_references=["POL-FRD-04 §3.1"],
        )

    # Allow retrying reconciliation on our own pending_reconciliation or failed approval;
    # if another thread finished executing OUR approval right between Step 1 and Step 2, replay cleanly!
    if apr["status"] == "executed":
        existing_exec = _fetch_existing_refund(inp.order_id, inp.idempotency_key, session_id, db_path)
        if existing_exec and existing_exec["idempotency_key"] == inp.idempotency_key:
            return RefundExecutorOutput(
                status="already_processed",
                order_id=existing_exec["order_id"],
                refund_id=existing_exec["refund_id"],
                idempotency_key=existing_exec["idempotency_key"],
                approval_id=existing_exec["approval_id"] or inp.approval_id,
                original_amount_paid_paise=int(existing_exec["original_amount_paid_paise"]),
                total_deductions_paise=int(existing_exec["total_deductions_paise"]),
                final_refund_paise=int(existing_exec["final_refund_paise"]),
                final_refund_formatted=paise_to_inr_str(int(existing_exec["final_refund_paise"])),
                refund_type=existing_exec["refund_type"],
                attempts=1,
                retry_log=[],
                message=(
                    f"Concurrent idempotent replay: refund {existing_exec['refund_id']} for order "
                    f"{existing_exec['order_id']} was already committed. No duplicate transaction created."
                ),
                policy_references=json.loads(existing_exec["policy_references_json"] or "[]"),
                idempotent_replay=True,
            )

    if apr["status"] not in ("approved", "pending_reconciliation", "failed"):
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            message=(
                f"Refund blocked: approval '{inp.approval_id}' status is '{apr['status']}', "
                "not 'approved'. Mandatory human confirmation is required [POL-FRD-04 §3.1]."
            ),
            policy_references=["POL-FRD-04 §3.1"],
        )

    if apr["order_id"] != inp.order_id:
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            message="Refund blocked: approval is bound to a different order ID [POL-FRD-04 §3.1].",
            policy_references=["POL-FRD-04 §3.1"],
        )

    # Check expiry and PERSIST 'expired' cleanly before returning
    expires_at = datetime.fromisoformat(apr["expires_at"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if now_dt > expires_at:
        _update_approval_status(db_path, inp.approval_id, "expired")
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            message="Refund blocked: approval has expired. Please re-evaluate eligibility and re-approve.",
            policy_references=["POL-FRD-04 §3.1"],
        )

    if int(apr["expected_refund_paise"]) != inp.expected_refund_paise:
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            message=(
                f"Refund blocked: client-supplied amount ({paise_to_inr_str(inp.expected_refund_paise)}) "
                f"does not match approved amount ({paise_to_inr_str(int(apr['expected_refund_paise']))}). "
                "Tampered or mismatched amounts are rejected."
            ),
            policy_references=["POL-REF-01 §1.2", "POL-FRD-04 §3.1"],
        )

    # 3. Revalidate eligibility against LIVE database state (detect stale approvals!)
    elig = evaluate_eligibility(
        EligibilityInput(
            order_id=inp.order_id,
            requested_reason=apr["requested_reason"],  # type: ignore[arg-type]
            requested_operation=apr["operation"],  # type: ignore[arg-type]
        ),
        db_path=db_path,
        reference_date=reference_date,
        session_id=session_id,
    )

    # Narrowly scoped recovery check: ONLY allow our own recorded partial failure transition!
    # Verify (a) operation_log exists for same session+order+idempotency_key, AND
    # (b) unrelated financial/tier fields did NOT change (only shipment_status/refund_status moved).
    is_partial_recovery = False
    if elig.order_state_fingerprint != apr["order_state_fingerprint"] and apr["operation"] == "cancel_and_refund":
        rconn = get_connection(db_path)
        try:
            op_row = rconn.execute(
                """
                SELECT details_json FROM operation_logs
                WHERE session_id = ? AND order_id = ? AND idempotency_key = ?
                  AND status = 'partial_failure_escalated'
                LIMIT 1
                """,
                (session_id, inp.order_id, inp.idempotency_key),
            ).fetchone()
            ord_row = rconn.execute(
                "SELECT shipment_status, refund_status, total_paid_paise, discount_paise, delivery_charge_paise FROM orders WHERE session_id = ? AND order_id = ?",
                (session_id, inp.order_id),
            ).fetchone()
            orig_bd = json.loads(apr["breakdown_json"] or "{}")
            if (
                op_row is not None
                and ord_row is not None
                and ord_row["shipment_status"] == "cancelled"
                and ord_row["refund_status"] == "pending_review"
                and int(ord_row["total_paid_paise"]) == int(orig_bd.get("total_paid_paise", -1))
                and int(ord_row["discount_paise"]) == int(orig_bd.get("discount_applied_paise", -1))
                and int(ord_row["delivery_charge_paise"]) == int(orig_bd.get("original_delivery_charge_paise", -1))
            ):
                is_partial_recovery = True
        finally:
            rconn.close()

    if (
        elig.eligibility_status != "eligible"
        or elig.final_refund_paise != int(apr["expected_refund_paise"])
        or (elig.order_state_fingerprint != apr["order_state_fingerprint"] and not is_partial_recovery)
    ):
        # Concurrent race check: if OUR OWN approval/idempotency key just committed the refund
        # between Step 1 and Step 3, return an idempotent replay instead of marking it invalidated!
        existing_race = _fetch_existing_refund(inp.order_id, inp.idempotency_key, session_id, db_path)
        if existing_race and existing_race["idempotency_key"] == inp.idempotency_key:
            return RefundExecutorOutput(
                status="already_processed",
                order_id=existing_race["order_id"],
                refund_id=existing_race["refund_id"],
                idempotency_key=existing_race["idempotency_key"],
                approval_id=existing_race["approval_id"] or inp.approval_id,
                original_amount_paid_paise=int(existing_race["original_amount_paid_paise"]),
                total_deductions_paise=int(existing_race["total_deductions_paise"]),
                final_refund_paise=int(existing_race["final_refund_paise"]),
                final_refund_formatted=paise_to_inr_str(int(existing_race["final_refund_paise"])),
                refund_type=existing_race["refund_type"],
                attempts=1,
                retry_log=[],
                message=(
                    f"Concurrent idempotent replay: refund {existing_race['refund_id']} for order "
                    f"{existing_race['order_id']} was already committed. No duplicate transaction created."
                ),
                policy_references=json.loads(existing_race["policy_references_json"] or "[]"),
                idempotent_replay=True,
            )
        _update_approval_status(db_path, inp.approval_id, "invalidated")
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            message=(
                "Stale approval rejected: the order state, eligibility, or calculated refund amount "
                f"changed (approved={paise_to_inr_str(int(apr['expected_refund_paise']))}, "
                f"current={paise_to_inr_str(elig.final_refund_paise)}). Re-approval is required."
            ),
            policy_references=elig.policy_references,
        )

    is_cancel_flow = apr["operation"] == "cancel_and_refund"
    attempts = 0
    shipment_status_after: str | None = None

    # 4. Chaos Mode Scenario B: Partial backend failure (cancel succeeds, refund times out!)
    if inp.chaos_mode and inp.order_id == CHAOS_ORDER_PARTIAL:
        t_step = time.perf_counter()
        with write_transaction(db_path) as wconn:
            s_row = wconn.execute(
                "SELECT shipment_status FROM orders WHERE session_id = ? AND order_id = ?",
                (session_id, inp.order_id),
            ).fetchone()
            if s_row and s_row["shipment_status"] == "processing":
                now_iso = _now_iso()
                wconn.execute(
                    "UPDATE orders SET shipment_status = 'cancelled' WHERE session_id = ? AND order_id = ?",
                    (session_id, inp.order_id),
                )
                wconn.execute(
                    "UPDATE shipments SET status = 'cancelled', cancelled_at = ? WHERE session_id = ? AND order_id = ?",
                    (now_iso, session_id, inp.order_id),
                )
                retry_log.append({
                    "step": "cancel_shipment",
                    "attempt": 1,
                    "outcome": "succeeded",
                    "duration_ms": round((time.perf_counter() - t_step) * 1000, 2),
                    "detail": "Shipment cancelled in DB (processing -> cancelled).",
                })
            else:
                retry_log.append({
                    "step": "cancel_shipment",
                    "attempt": 1,
                    "outcome": "skipped_already_cancelled",
                    "duration_ms": round((time.perf_counter() - t_step) * 1000, 2),
                    "detail": "Shipment already cancelled; skipped duplicate cancellation.",
                })
        shipment_status_after = "cancelled"

        attempts = 1
        retry_log.append({
            "step": "refund_commit",
            "attempt": 1,
            "outcome": "timeout",
            "duration_ms": 0.0,
            "detail": "Simulated gateway timeout after shipment cancellation. Checking DB commit state before retry.",
        })
        check_existing = _fetch_existing_refund(inp.order_id, inp.idempotency_key, session_id, db_path)
        retry_log.append({
            "step": "reconcile_check",
            "attempt": 1,
            "outcome": "not_committed",
            "duration_ms": 0.0,
            "detail": (
                "Verified refunds table using preserved idempotency key: "
                f"{'found existing' if check_existing else 'no refund committed yet'}."
            ),
        })

        if not inp.simulate_retry_recovery:
            with write_transaction(db_path) as wconn:
                wconn.execute(
                    "UPDATE orders SET refund_status = 'pending_review' WHERE session_id = ? AND order_id = ? AND refund_status = 'none'",
                    (session_id, inp.order_id),
                )
            _update_approval_status(db_path, inp.approval_id, "pending_reconciliation")
            _record_operation_log(
                db_path, session_id, inp.order_id, inp.idempotency_key, "cancel_and_refund",
                "partial_failure_escalated", attempts,
                (time.perf_counter() - t_start) * 1000,
                {
                    "shipment_cancelled": True,
                    "refund_committed": False,
                    "approved_refund_paise": elig.final_refund_paise,
                    "retry_log": retry_log,
                },
                conversation_id=apr["conversation_id"],
            )
            return RefundExecutorOutput(
                status="partial_failure_escalated",
                order_id=inp.order_id,
                idempotency_key=inp.idempotency_key,
                approval_id=inp.approval_id,
                original_amount_paid_paise=elig.total_paid_paise,
                total_deductions_paise=elig.total_deductions_paise,
                final_refund_paise=0,
                final_refund_formatted="₹0 (Pending Reconciliation)",
                shipment_status_after="cancelled",
                attempts=attempts,
                retry_log=retry_log,
                message=(
                    f"PARTIAL FAILURE ESCALATED: Shipment for {inp.order_id} WAS cancelled, "
                    "but refund execution timed out and is NOT committed in the database. "
                    f"Order marked 'pending_review' with preserved idempotency key '{inp.idempotency_key}'. "
                    f"Pending refund amount remains {paise_to_inr_str(elig.final_refund_paise)}. "
                    "Do NOT re-cancel the shipment [POL-CAN-08 §2.2]."
                ),
                policy_references=["POL-CAN-08 §2.2", "POL-REF-01 §1.2"],
                escalation_required=True,
            )

        backoff = CHAOS_BASE_BACKOFF_SECONDS
        sleep_fn(backoff)
        attempts = 2
        retry_log.append({
            "step": "refund_commit",
            "attempt": 2,
            "backoff_seconds": backoff,
            "outcome": "retrying_with_same_idempotency_key",
            "duration_ms": round(backoff * 1000, 2),
            "detail": f"Retrying refund commit for {paise_to_inr_str(elig.final_refund_paise)} without re-cancelling shipment.",
        })

    # 5. Chaos Mode Scenario A: Temporary HTTP 503 with exponential backoff
    if inp.chaos_mode and inp.order_id == CHAOS_ORDER_503:
        fail_count = 2 if inp.simulate_retry_recovery else (CHAOS_MAX_RETRIES + 1)
        for attempt_idx in range(1, CHAOS_MAX_RETRIES + 1):
            attempts = attempt_idx
            if attempt_idx <= fail_count:
                backoff = round(CHAOS_BASE_BACKOFF_SECONDS * (2 ** (attempt_idx - 1)), 3)
                retry_log.append({
                    "step": "refund_gateway",
                    "attempt": attempt_idx,
                    "backoff_seconds": backoff,
                    "outcome": "http_503_temporary_failure",
                    "duration_ms": round(backoff * 1000, 2),
                    "detail": (
                        f"Simulated HTTP 503 Service Unavailable (attempt {attempt_idx}/{CHAOS_MAX_RETRIES}). "
                        f"Preserving amount {paise_to_inr_str(elig.final_refund_paise)} & key '{inp.idempotency_key}'."
                    ),
                })
                if attempt_idx < CHAOS_MAX_RETRIES:
                    sleep_fn(backoff)
            else:
                retry_log.append({
                    "step": "refund_gateway",
                    "attempt": attempt_idx,
                    "outcome": "recovered",
                    "duration_ms": 0.0,
                    "detail": f"Service recovered on attempt {attempt_idx}/{CHAOS_MAX_RETRIES}. Proceeding to atomic DB commit.",
                })
                break
        else:
            _update_approval_status(db_path, inp.approval_id, "failed")
            _record_operation_log(
                db_path, session_id, inp.order_id, inp.idempotency_key, "refund",
                "failed_escalated", attempts,
                (time.perf_counter() - t_start) * 1000,
                {"error": "HTTP 503 persisted after max retries", "retry_log": retry_log},
                conversation_id=apr["conversation_id"],
            )
            return RefundExecutorOutput(
                status="failed_escalated",
                order_id=inp.order_id,
                idempotency_key=inp.idempotency_key,
                approval_id=inp.approval_id,
                original_amount_paid_paise=elig.total_paid_paise,
                total_deductions_paise=elig.total_deductions_paise,
                final_refund_paise=0,
                final_refund_formatted="₹0 (Not Executed)",
                attempts=attempts,
                retry_log=retry_log,
                message=(
                    f"ESCALATED: Temporary HTTP 503 persisted after {CHAOS_MAX_RETRIES} retries with exponential backoff. "
                    f"No refund was committed for {inp.order_id}. "
                    f"Approved amount {paise_to_inr_str(elig.final_refund_paise)} and idempotency key "
                    f"'{inp.idempotency_key}' are preserved for safe manual retry."
                ),
                policy_references=elig.policy_references,
                escalation_required=True,
            )

    if attempts == 0:
        attempts = 1

    # 6. Atomic DB commit inside BEGIN IMMEDIATE (UNIQUE(session_id, order_id) guarantees once!)
    refund_id = f"RFD-{uuid.uuid4().hex[:8].upper()}"
    now_iso = _now_iso()
    exemptions_list = [e.code for e in elig.applied_exemptions]

    try:
        with write_transaction(db_path) as wconn:
            locked_apr = wconn.execute(
                "SELECT status FROM approvals WHERE approval_id = ? AND session_id = ?",
                (inp.approval_id, session_id),
            ).fetchone()
            if not locked_apr or locked_apr["status"] not in ("approved", "pending_reconciliation", "failed"):
                raise RuntimeError(f"Approval {inp.approval_id} is no longer active.")

            if is_cancel_flow and shipment_status_after is None:
                s_row = wconn.execute(
                    "SELECT shipment_status FROM orders WHERE session_id = ? AND order_id = ?",
                    (session_id, inp.order_id),
                ).fetchone()
                if s_row and s_row["shipment_status"] == "processing":
                    wconn.execute(
                        "UPDATE orders SET shipment_status = 'cancelled' WHERE session_id = ? AND order_id = ?",
                        (session_id, inp.order_id),
                    )
                    wconn.execute(
                        "UPDATE shipments SET status = 'cancelled', cancelled_at = ? WHERE session_id = ? AND order_id = ?",
                        (now_iso, session_id, inp.order_id),
                    )
                shipment_status_after = "cancelled"

            wconn.execute(
                """
                INSERT INTO refunds
                (session_id, refund_id, order_id, idempotency_key, approval_id,
                 original_amount_paid_paise, restocking_fee_paise,
                 non_refundable_delivery_paise, other_deductions_paise,
                 total_deductions_paise, final_refund_paise,
                 refund_type, refund_status, applied_exemptions_json,
                 policy_references_json, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    refund_id,
                    inp.order_id,
                    inp.idempotency_key,
                    inp.approval_id,
                    elig.total_paid_paise,
                    elig.restocking_fee_paise,
                    elig.non_refundable_delivery_paise,
                    elig.other_deductions_paise,
                    elig.total_deductions_paise,
                    elig.final_refund_paise,
                    elig.refund_type,
                    json.dumps(exemptions_list),
                    json.dumps(elig.policy_references),
                    elig.effective_reason,
                    now_iso,
                ),
            )
            wconn.execute(
                "UPDATE orders SET refund_status = 'refunded' WHERE session_id = ? AND order_id = ?",
                (session_id, inp.order_id),
            )
            wconn.execute(
                "UPDATE approvals SET status = 'executed', decided_at = ? WHERE approval_id = ? AND session_id = ?",
                (now_iso, inp.approval_id, session_id),
            )
            wconn.execute(
                """
                INSERT INTO operation_logs
                (op_id, session_id, order_id, conversation_id, idempotency_key, operation_type,
                 status, attempts, duration_ms, details_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?)
                """,
                (
                    f"OP-{uuid.uuid4().hex[:10].upper()}",
                    session_id,
                    inp.order_id,
                    apr["conversation_id"],
                    inp.idempotency_key,
                    apr["operation"],
                    attempts,
                    round((time.perf_counter() - t_start) * 1000, 2),
                    json.dumps({
                        "refund_id": refund_id,
                        "final_refund_paise": elig.final_refund_paise,
                        "total_deductions_paise": elig.total_deductions_paise,
                        "retry_log": retry_log,
                    }),
                    now_iso,
                    now_iso,
                ),
            )
    except sqlite3.IntegrityError:
        existing_after = _fetch_existing_refund(inp.order_id, inp.idempotency_key, session_id, db_path)
        if existing_after and existing_after["idempotency_key"] == inp.idempotency_key:
            return RefundExecutorOutput(
                status="already_processed",
                order_id=inp.order_id,
                refund_id=existing_after["refund_id"],
                idempotency_key=existing_after["idempotency_key"],
                approval_id=inp.approval_id,
                original_amount_paid_paise=int(existing_after["original_amount_paid_paise"]),
                total_deductions_paise=int(existing_after["total_deductions_paise"]),
                final_refund_paise=int(existing_after["final_refund_paise"]),
                final_refund_formatted=paise_to_inr_str(int(existing_after["final_refund_paise"])),
                refund_type=existing_after["refund_type"],
                attempts=attempts,
                retry_log=retry_log,
                message=f"Concurrent replay safely deduplicated: returning committed refund {existing_after['refund_id']}.",
                policy_references=json.loads(existing_after["policy_references_json"] or "[]"),
                idempotent_replay=True,
            )
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            refund_id=existing_after["refund_id"] if existing_after else None,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            final_refund_paise=0,
            final_refund_formatted="₹0",
            attempts=attempts,
            retry_log=retry_log,
            message="Duplicate refund prevented atomically by database UNIQUE constraint [POL-REF-01 §2.2].",
            policy_references=["POL-REF-01 §2.2"],
        )
    except RuntimeError as exc:
        existing_after = _fetch_existing_refund(inp.order_id, inp.idempotency_key, session_id, db_path)
        if existing_after and existing_after["idempotency_key"] == inp.idempotency_key:
            return RefundExecutorOutput(
                status="already_processed",
                order_id=inp.order_id,
                refund_id=existing_after["refund_id"],
                idempotency_key=existing_after["idempotency_key"],
                approval_id=inp.approval_id,
                original_amount_paid_paise=int(existing_after["original_amount_paid_paise"]),
                total_deductions_paise=int(existing_after["total_deductions_paise"]),
                final_refund_paise=int(existing_after["final_refund_paise"]),
                final_refund_formatted=paise_to_inr_str(int(existing_after["final_refund_paise"])),
                refund_type=existing_after["refund_type"],
                attempts=attempts,
                retry_log=retry_log,
                message=f"Already executed refund {existing_after['refund_id']} returned safely.",
                policy_references=json.loads(existing_after["policy_references_json"] or "[]"),
                idempotent_replay=True,
            )
        return RefundExecutorOutput(
            status="rejected",
            order_id=inp.order_id,
            idempotency_key=inp.idempotency_key,
            approval_id=inp.approval_id,
            attempts=attempts,
            retry_log=retry_log,
            message=str(exc),
            policy_references=["POL-FRD-04 §3.1"],
        )

    if shipment_status_after is None:
        conn = get_connection(db_path)
        try:
            s_row = conn.execute(
                "SELECT shipment_status FROM orders WHERE session_id = ? AND order_id = ?",
                (session_id, inp.order_id),
            ).fetchone()
            shipment_status_after = s_row["shipment_status"] if s_row else None
        finally:
            conn.close()

    recovered_note = (
        f" Recovered after {attempts} attempt(s) with exponential backoff."
        if attempts > 1
        else ""
    )
    return RefundExecutorOutput(
        status="completed",
        order_id=inp.order_id,
        refund_id=refund_id,
        idempotency_key=inp.idempotency_key,
        approval_id=inp.approval_id,
        original_amount_paid_paise=elig.total_paid_paise,
        total_deductions_paise=elig.total_deductions_paise,
        final_refund_paise=elig.final_refund_paise,
        final_refund_formatted=paise_to_inr_str(elig.final_refund_paise),
        refund_type=elig.refund_type,
        shipment_status_after=shipment_status_after,
        attempts=attempts,
        retry_log=retry_log,
        message=(
            f"Refund {refund_id} committed to database: {paise_to_inr_str(elig.final_refund_paise)} "
            f"({elig.refund_type} refund) for order {inp.order_id}.{recovered_note}"
        ),
        policy_references=elig.policy_references,
    )
