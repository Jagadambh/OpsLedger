"""Tests for tool validation, approvals, stale rejection, idempotency, concurrency & Chaos Mode."""

from __future__ import annotations

import concurrent.futures
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.agent.state import create_approval_request, mark_approval_decision
from backend.config import CHAOS_ORDER_503, CHAOS_ORDER_PARTIAL
from backend.database.db import get_connection, write_transaction
from backend.database.seed import seed_db
from backend.tools.eligibility_engine import evaluate_eligibility
from backend.tools.order_lookup import lookup_order
from backend.tools.refund_executor import execute_refund
from backend.tools.schemas import EligibilityInput, OrderLookupInput, RefundExecutorInput

REF = date(2026, 12, 30)


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_tools.db"
    seed_db(db_path=db_path, reference_date=REF)
    return db_path


def test_invalid_order_id_rejected_by_pydantic():
    with pytest.raises(ValidationError):
        OrderLookupInput(order_id="DROP TABLE orders")
    with pytest.raises(ValidationError):
        OrderLookupInput(order_id="12345")


def test_nonexistent_order_handled_gracefully(seeded_db: Path):
    res = lookup_order(OrderLookupInput(order_id="ORD-9999"), db_path=seeded_db)
    assert res.found is False
    assert res.order is None
    assert "not found" in (res.error or "").lower()


def test_missing_approval_blocks_execution(seeded_db: Path):
    out = execute_refund(
        RefundExecutorInput(
            order_id="ORD-1001",
            approval_id="APR-MISSING123",
            idempotency_key="idemp-missing-001",
            expected_refund_paise=200000,
        ),
        db_path=seeded_db,
        reference_date=REF,
    )
    assert out.status == "rejected"


def test_unapproved_pending_approval_blocks_execution(seeded_db: Path):
    elig = evaluate_eligibility(EligibilityInput(order_id="ORD-1001"), db_path=seeded_db, reference_date=REF)
    apr = create_approval_request("CONV-1", elig, db_path=seeded_db)
    out = execute_refund(
        RefundExecutorInput(
            order_id="ORD-1001",
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
        ),
        db_path=seeded_db,
        reference_date=REF,
    )
    assert out.status == "rejected"


def test_tampered_refund_amount_rejected(seeded_db: Path):
    elig = evaluate_eligibility(EligibilityInput(order_id="ORD-1002"), db_path=seeded_db, reference_date=REF)
    apr = create_approval_request("CONV-2", elig, db_path=seeded_db)
    mark_approval_decision(apr["approval_id"], "approved", db_path=seeded_db)
    out = execute_refund(
        RefundExecutorInput(
            order_id="ORD-1002",
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=200000,  # tampered! approved is 180000
        ),
        db_path=seeded_db,
        reference_date=REF,
    )
    assert out.status == "rejected"
    assert "does not match" in out.message.lower()


def test_stale_approval_rejected_when_order_state_changes(seeded_db: Path):
    elig = evaluate_eligibility(EligibilityInput(order_id="ORD-1002"), db_path=seeded_db, reference_date=REF)
    apr = create_approval_request("CONV-3", elig, db_path=seeded_db)
    mark_approval_decision(apr["approval_id"], "approved", db_path=seeded_db)

    # Mutate order state behind the scenes (e.g. changed to enterprise / discount changed)
    with write_transaction(seeded_db) as conn:
        conn.execute("UPDATE orders SET delivery_charge_paise = 15000, total_paid_paise = 215000 WHERE order_id = 'ORD-1002'")

    out = execute_refund(
        RefundExecutorInput(
            order_id="ORD-1002",
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
        ),
        db_path=seeded_db,
        reference_date=REF,
    )
    assert out.status == "rejected"
    assert "stale approval" in out.message.lower()


def test_concurrent_execution_commits_exactly_once(seeded_db: Path):
    elig = evaluate_eligibility(EligibilityInput(order_id="ORD-1001"), db_path=seeded_db, reference_date=REF)
    apr = create_approval_request("CONV-RACE", elig, db_path=seeded_db)
    mark_approval_decision(apr["approval_id"], "approved", db_path=seeded_db)

    def run_once(idx: int):
        return execute_refund(
            RefundExecutorInput(
                order_id="ORD-1001",
                approval_id=apr["approval_id"],
                idempotency_key=apr["idempotency_key"] if idx < 3 else f"different-key-{idx}-xyz",
                expected_refund_paise=elig.final_refund_paise,
            ),
            db_path=seeded_db,
            reference_date=REF,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(run_once, range(8)))

    assert sum(1 for r in results if r.status == "completed") == 1
    conn = get_connection(seeded_db)
    try:
        rows = conn.execute("SELECT COUNT(*) AS c FROM refunds WHERE order_id = 'ORD-1001'").fetchone()
        assert int(rows["c"]) == 1
    finally:
        conn.close()


def test_expired_approval_rejected(seeded_db: Path):
    elig = evaluate_eligibility(EligibilityInput(order_id="ORD-1003"), db_path=seeded_db, reference_date=REF)
    apr = create_approval_request("CONV-EXP", elig, db_path=seeded_db)
    mark_approval_decision(apr["approval_id"], "approved", db_path=seeded_db)
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with write_transaction(seeded_db) as conn:
        conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?", (past, apr["approval_id"]))

    out = execute_refund(
        RefundExecutorInput(
            order_id="ORD-1003",
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
        ),
        db_path=seeded_db,
        reference_date=REF,
    )
    assert out.status == "rejected"
    assert "expired" in out.message.lower()


def test_chaos_503_recovery_and_exhaustion(seeded_db: Path):
    elig = evaluate_eligibility(EligibilityInput(order_id=CHAOS_ORDER_503), db_path=seeded_db, reference_date=REF)
    apr = create_approval_request("CONV-C503", elig, db_path=seeded_db)
    mark_approval_decision(apr["approval_id"], "approved", db_path=seeded_db)

    exhausted = execute_refund(
        RefundExecutorInput(
            order_id=CHAOS_ORDER_503,
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
            chaos_mode=True,
            simulate_retry_recovery=False,
        ),
        db_path=seeded_db,
        reference_date=REF,
        sleep_fn=lambda _s: None,
    )
    assert exhausted.status == "failed_escalated"
    assert exhausted.escalation_required is True

    recovered = execute_refund(
        RefundExecutorInput(
            order_id=CHAOS_ORDER_503,
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
            chaos_mode=True,
            simulate_retry_recovery=True,
        ),
        db_path=seeded_db,
        reference_date=REF,
        sleep_fn=lambda _s: None,
    )
    assert recovered.status == "completed"
    assert recovered.attempts == 3
    assert recovered.final_refund_paise == 260000


def test_chaos_partial_failure_and_idempotent_recovery(seeded_db: Path):
    elig = evaluate_eligibility(
        EligibilityInput(order_id=CHAOS_ORDER_PARTIAL, requested_operation="cancel_and_refund"),
        db_path=seeded_db,
        reference_date=REF,
    )
    apr = create_approval_request("CONV-CPART", elig, db_path=seeded_db)
    mark_approval_decision(apr["approval_id"], "approved", db_path=seeded_db)

    partial = execute_refund(
        RefundExecutorInput(
            order_id=CHAOS_ORDER_PARTIAL,
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
            chaos_mode=True,
            simulate_retry_recovery=False,
        ),
        db_path=seeded_db,
        reference_date=REF,
        sleep_fn=lambda _s: None,
    )
    assert partial.status == "partial_failure_escalated"
    assert partial.shipment_status_after == "cancelled"

    recovered = execute_refund(
        RefundExecutorInput(
            order_id=CHAOS_ORDER_PARTIAL,
            approval_id=apr["approval_id"],
            idempotency_key=apr["idempotency_key"],
            expected_refund_paise=elig.final_refund_paise,
            chaos_mode=True,
            simulate_retry_recovery=True,
        ),
        db_path=seeded_db,
        reference_date=REF,
        sleep_fn=lambda _s: None,
    )
    assert recovered.status == "completed"
    assert any(r["outcome"] == "skipped_already_cancelled" for r in recovered.retry_log)
    assert recovered.final_refund_paise == 310000
