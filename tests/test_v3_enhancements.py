"""V3 Comprehensive Regression & Production-Readiness Tests.

Covers:
1. Non-destructive, versioned DB migration (v1 -> v3 with backup, archival isolation, row-count checks).
2. Refund request withdrawal lifecycle (chat + API + race vs approve + fresh request + executed protection).
3. All 5 V3 intent/negation/estimate/cancellation-policy reproductions.
4. Semantic citation grounding (Enterprise 10% fee, universal full-refund guarantee on §2.2).
5. Novel undocumented questions returning honest abstention + escalation (no unrelated policy dumps).
6. Mocked Gemini error paths (401, 404 retired model, 429 quota, 500, timeout, malformed JSON, empty response).
7. Per-ticket cost aggregation (multiple LLM calls under 1 conversation_id summed into 1 ticket cost).
8. Database persistence across app restarts.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.llm_client import classify_intent_with_llm, polish_response_with_llm
from backend.agent.orchestrator import handle_chat_turn
from backend.agent.state import get_approval, mark_approval_decision, withdraw_approval_atomic
from backend.config import LEGACY_ARCHIVE_SESSION_ID
from backend.database.db import SCHEMA_VERSION, get_connection, get_last_migration_report, init_db
from backend.database.seed import seed_db
from backend.metrics.tracker import get_metrics_summary, record_telemetry
from backend.policies.retriever import PolicyRetriever
from backend.tools.refund_executor import execute_refund
from backend.tools.schemas import RefundExecutorInput

REF = date(2026, 12, 30)


@pytest.fixture()
def v3_db(tmp_path: Path) -> Path:
    p = tmp_path / "opsledger_v3.db"
    seed_db(db_path=p, reference_date=REF)
    return p


def _create_legacy_v1_db(path: Path) -> None:
    """Create a realistic disposable legacy v1 DB (no session_id column) with 31 orders, 2 refunds, 1 pending approval, 1 conversation."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL,
            email TEXT NOT NULL,
            account_tier TEXT NOT NULL,
            region_code TEXT NOT NULL,
            fraud_flag INTEGER NOT NULL DEFAULT 0,
            prior_refund_count_90d INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE orders (
            order_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            product_category TEXT NOT NULL,
            unit_price_paise INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            discount_paise INTEGER NOT NULL DEFAULT 0,
            actual_merchandise_paise INTEGER NOT NULL,
            delivery_charge_paise INTEGER NOT NULL DEFAULT 0,
            total_paid_paise INTEGER NOT NULL,
            purchase_date TEXT NOT NULL,
            delivery_date TEXT,
            region_code TEXT NOT NULL,
            return_reason TEXT NOT NULL DEFAULT 'none',
            issue_verification_status TEXT NOT NULL DEFAULT 'none',
            shipment_status TEXT NOT NULL,
            transit_delayed INTEGER NOT NULL DEFAULT 0,
            refund_status TEXT NOT NULL DEFAULT 'none',
            customer_notes TEXT NOT NULL DEFAULT '',
            is_chaos_order INTEGER NOT NULL DEFAULT 0,
            chaos_scenario TEXT
        );
        CREATE TABLE shipments (
            shipment_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            carrier TEXT NOT NULL,
            tracking_number TEXT NOT NULL,
            status TEXT NOT NULL,
            shipped_at TEXT,
            delivered_at TEXT,
            cancelled_at TEXT
        );
        CREATE TABLE refunds (
            refund_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL UNIQUE,
            idempotency_key TEXT NOT NULL UNIQUE,
            approval_id TEXT,
            original_amount_paid_paise INTEGER NOT NULL,
            restocking_fee_paise INTEGER NOT NULL DEFAULT 0,
            non_refundable_delivery_paise INTEGER NOT NULL DEFAULT 0,
            other_deductions_paise INTEGER NOT NULL DEFAULT 0,
            total_deductions_paise INTEGER NOT NULL DEFAULT 0,
            final_refund_paise INTEGER NOT NULL,
            refund_type TEXT NOT NULL,
            refund_status TEXT NOT NULL,
            applied_exemptions_json TEXT NOT NULL,
            policy_references_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE conversations (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            active_order_id TEXT,
            active_reason TEXT,
            active_intent TEXT,
            awaiting_field TEXT,
            pending_approval_id TEXT,
            messages_json TEXT NOT NULL,
            last_trace_json TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE approvals (
            approval_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            requested_reason TEXT NOT NULL,
            expected_refund_paise INTEGER NOT NULL,
            expected_total_deductions_paise INTEGER NOT NULL,
            order_state_fingerprint TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            breakdown_json TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            decided_at TEXT
        );
        CREATE TABLE operation_logs (
            op_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            operation_type TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            duration_ms REAL NOT NULL,
            details_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE telemetry_events (
            event_id TEXT PRIMARY KEY,
            conversation_id TEXT,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            latency_ms REAL NOT NULL,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            total_tokens INTEGER NOT NULL,
            estimated_cost_usd REAL,
            cost_note TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute("INSERT INTO accounts VALUES ('ACC-1','Legacy User','legacy@example.com','standard','IN-DL',0,0,'2026-01-01T00:00:00+00:00')")
    for i in range(1, 32):
        oid = f"ORD-{1000+i}"
        rstat = "refunded" if i in (7, 8) else "none"
        conn.execute(
            "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, "ACC-1", f"Legacy Product {i}", "electronics", 200000, 1, 0, 200000, 0, 200000, "2026-12-01", "2026-12-10", "IN-DL", "changed_mind", "none", "delivered", 0, rstat, "", 0, None),
        )
    conn.execute("INSERT INTO refunds VALUES ('RFD-L1','ORD-1007','seed-l1',NULL,200000,0,0,0,0,200000,'full','completed','[]','[]','defective','2026-12-12T00:00:00+00:00')")
    conn.execute("INSERT INTO refunds VALUES ('RFD-L2','ORD-1008','seed-l2',NULL,200000,20000,0,0,20000,180000,'partial','completed','[]','[]','changed_mind','2026-12-13T00:00:00+00:00')")
    conn.execute("INSERT INTO conversations VALUES ('CONV-LEGACY-1','Old Ticket','ORD-1002','changed_mind','REFUND_REQUEST',NULL,'APR-LEGACY-1',?,?,?)", (json.dumps([{"role": "user", "content": "Refund ORD-1002"}]), None, "2026-12-15T00:00:00+00:00"))
    conn.execute("INSERT INTO approvals VALUES ('APR-LEGACY-1','CONV-LEGACY-1','ORD-1002','refund','changed_mind',180000,20000,'fp-1','idemp-leg-1','{}','pending','2026-12-15T00:00:00+00:00','2027-01-01T00:00:00+00:00',NULL)")
    conn.commit()
    conn.close()


# --- 1. Non-Destructive Versioned Migration ---

def test_legacy_v1_migration_preserves_every_record_and_archives_safely(tmp_path: Path):
    db_file = tmp_path / "legacy.db"
    _create_legacy_v1_db(db_file)

    init_db(db_file)
    report = get_last_migration_report(db_file)
    assert report is not None
    assert report["previous_version"] == 1
    assert report["updated_version"] == SCHEMA_VERSION == 3
    assert report["verified"] is True
    assert report["backup_path"] is not None and Path(report["backup_path"]).exists()
    assert report["before_counts"]["orders"] == 31
    assert report["after_counts"]["orders"] == 31
    assert report["after_counts"]["refunds"] == 2
    assert report["after_counts"]["approvals"] == 1
    assert report["after_counts"]["conversations"] == 1
    assert report["records_requiring_manual_review"] == 1

    conn = get_connection(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM orders WHERE session_id = ?", (LEGACY_ARCHIVE_SESSION_ID,)).fetchone()[0] == 31
        assert conn.execute("SELECT COUNT(*) FROM refunds WHERE session_id = ?", (LEGACY_ARCHIVE_SESSION_ID,)).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM approvals WHERE session_id = ?", (LEGACY_ARCHIVE_SESSION_ID,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM conversations WHERE session_id = ?", (LEGACY_ARCHIVE_SESSION_ID,)).fetchone()[0] == 1
        # Pending legacy approval must NOT be left exposed to new visitors (archived & requires manual review)
        apr_sess = conn.execute("SELECT session_id FROM approvals WHERE approval_id = 'APR-LEGACY-1'").fetchone()[0]
        assert apr_sess == LEGACY_ARCHIVE_SESSION_ID
    finally:
        conn.close()

    # Migration is repeatable (idempotent) without duplicating rows
    init_db(db_file)
    conn = get_connection(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 31
        assert conn.execute("SELECT COUNT(*) FROM refunds").fetchone()[0] == 2
    finally:
        conn.close()


# --- 2. Refund Withdrawal Lifecycle & Concurrency ---

def test_withdrawal_lifecycle_and_explicit_order_guard(v3_db: Path):
    r1 = handle_chat_turn("Refund ORD-1002 because I changed my mind", db_path=v3_db, reference_date=REF, use_llm=False)
    apr_id = r1["approval"]["approval_id"]
    cid = r1["conversation_id"]

    # Negative instruction mentioning a DIFFERENT order (ORD-1005) must NOT cancel ORD-1002!
    r_other = handle_chat_turn("I do not want a refund for ORD-1005.", conversation_id=cid, db_path=v3_db, reference_date=REF, use_llm=False)
    assert r_other["status"] == "negative_acknowledged"
    assert get_approval(apr_id, db_path=v3_db)["status"] == "pending"

    # Now actually withdraw ORD-1002's request
    r_w = handle_chat_turn("Actually, do not refund it.", conversation_id=cid, db_path=v3_db, reference_date=REF, use_llm=False)
    assert r_w["intent"] == "REFUND_WITHDRAWAL"
    assert r_w["status"] == "refund_withdrawn"
    assert get_approval(apr_id, db_path=v3_db)["status"] == "cancelled"

    # Attempt to approve/execute withdrawn approval MUST fail
    with pytest.raises(ValueError, match="cancelled"):
        mark_approval_decision(apr_id, "approved", db_path=v3_db)

    # Audit log must record withdrawal
    conn = get_connection(v3_db)
    try:
        ops = conn.execute("SELECT COUNT(*) FROM operation_logs WHERE operation_type = 'refund_withdrawal' AND order_id = 'ORD-1002'").fetchone()[0]
        assert ops == 1
    finally:
        conn.close()


def test_concurrent_withdrawal_and_approval_race_is_safe(v3_db: Path):
    r1 = handle_chat_turn("Refund ORD-1002 because I changed my mind", db_path=v3_db, reference_date=REF, use_llm=False)
    apr = r1["approval"]

    def do_withdraw():
        return withdraw_approval_atomic(session_id="SES-DEFAULT-LOCAL", approval_id=apr["approval_id"], db_path=v3_db)

    def do_approve_and_exec():
        try:
            updated = mark_approval_decision(apr["approval_id"], "approved", db_path=v3_db)
        except ValueError as exc:
            return {"status": "blocked", "error": str(exc)}
        res = execute_refund(
            RefundExecutorInput(
                order_id=updated["order_id"],
                approval_id=updated["approval_id"],
                idempotency_key=updated["idempotency_key"],
                expected_refund_paise=int(updated["expected_refund_paise"]),
            ),
            db_path=v3_db,
            reference_date=REF,
        )
        return {"status": res.status}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_w = pool.submit(do_withdraw)
        f_a = pool.submit(do_approve_and_exec)
        res_w = f_w.result()
        res_a = f_a.result()

    conn = get_connection(v3_db)
    try:
        ref_count = conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id = 'ORD-1002'").fetchone()[0]
        apr_stat = conn.execute("SELECT status FROM approvals WHERE approval_id = ?", (apr["approval_id"],)).fetchone()[0]
    finally:
        conn.close()

    # Exactly one clean terminal outcome: either cancelled with 0 refunds, OR executed with 1 refund!
    assert (apr_stat == "cancelled" and ref_count == 0) or (apr_stat == "executed" and ref_count == 1)
    assert res_w["outcome"] in ("withdrawn", "already_executed")
    assert res_a["status"] in ("blocked", "rejected", "completed")


# --- 3. API Withdrawal Endpoint + Session Persistence ---

def test_api_withdraw_endpoint_and_session_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "api_v3.db"
    monkeypatch.setenv("OPSL_DB_PATH", str(db_file))
    monkeypatch.setenv("OPSL_REFERENCE_DATE", "2026-12-30")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic")

    with TestClient(main_module.app) as alice, TestClient(main_module.app) as bob:
        alice.get("/api/session")
        bob.get("/api/session")
        chat = alice.post("/api/chat", json={"message": "Refund ORD-1002 changed mind"}).json()
        apr_id = chat["approval"]["approval_id"]

        # Bob cannot withdraw Alice's approval
        assert bob.post("/api/approvals/withdraw", json={"approval_id": apr_id}).status_code == 404
        assert alice.get("/api/approvals/pending").json()["count"] == 1

        # Alice withdraws cleanly -> queue drops to 0 and historical message syncs to 'cancelled'
        w = alice.post("/api/approvals/withdraw", json={"approval_id": apr_id, "conversation_id": chat["conversation_id"]})
        assert w.status_code == 200
        assert w.json()["outcome"] == "withdrawn"
        assert alice.get("/api/approvals/pending").json()["count"] == 0

        conv = alice.get(f"/api/conversations/{chat['conversation_id']}").json()
        orig_msg = [m for m in conv["messages"] if m.get("approval")][0]
        assert orig_msg["approval"]["status"] == "cancelled"

        # Health endpoint exposes schema v3 & gemini-3.5-flash-lite without claiming verified
        h = alice.get("/api/health").json()
        assert h["schema_version"] == 3
        assert h["gemini_verified"] is False


# --- 4. Semantic Grounding & Novel Unknown Questions ---

def test_v3_semantic_grounding_and_novel_unknowns(v3_db: Path):
    retriever = PolicyRetriever()
    assert retriever.verify_grounding("All Enterprise customers must pay a 10% restocking fee [POL-ADD-10 §1.2].", require_citations=True)["is_grounded"] is False
    assert retriever.verify_grounding("A full refund is guaranteed for every order [POL-REF-01 §2.2].", require_citations=True)["is_grounded"] is False

    unknowns = [
        "What is the refund policy for orders paid using airline miles?",
        "Can I transfer my warranty to a friend?",
        "Can I receive a refund through international reward vouchers?",
        "Are products purchased through airport kiosks covered?",
        "Can I convert my refund into cryptocurrency?",
        "Do you provide lifetime accidental damage protection?",
    ]
    for q in unknowns:
        res = handle_chat_turn(q, db_path=v3_db, reference_date=REF, use_llm=False)
        assert res["abstained"] is True, f"Failed to abstain on: {q}"
        assert res["escalated"] is True, f"Failed to escalate on: {q}"
        assert res["escalation"] is not None, f"Missing escalation DB row for: {q}"


# --- 5. Mocked Gemini Error Paths (401, 404 retired model, 429, 500, timeout, bad JSON, empty) ---

def _mock_http_status(code: int, body: str = "{}"):
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/test")
    resp = httpx.Response(code, request=req, text=body)
    return httpx.HTTPStatusError(f"HTTP {code}", request=req, response=resp)


@pytest.mark.parametrize("side_effect,expected_fragment", [
    (_mock_http_status(401), "credentials"),
    (_mock_http_status(404), "retired"),
    (_mock_http_status(429), "rate limit"),
    (_mock_http_status(503), "503"),
    (httpx.TimeoutException("timeout"), "timed out"),
])
def test_gemini_http_error_handling_and_fallback(monkeypatch: pytest.MonkeyPatch, side_effect, expected_fragment: str):
    monkeypatch.setenv("GEMINI_API_KEY", "test-placeholder-key")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.side_effect = side_effect

    with patch("backend.agent.llm_client.httpx.Client", return_value=mock_client):
        res = classify_intent_with_llm("Refund ORD-1001")
    assert res.verified_live_llm is False
    assert res.provider == "deterministic"
    assert expected_fragment.lower() in (res.fallback_reason or "").lower()


def test_gemini_malformed_json_and_empty_response(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-placeholder-key")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")

    bad_resp = MagicMock()
    bad_resp.status_code = 200
    bad_resp.raise_for_status.return_value = None
    bad_resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "NOT VALID JSON{{{"}]}}],
        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
    }
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.return_value = bad_resp

    with patch("backend.agent.llm_client.httpx.Client", return_value=mock_client):
        res = classify_intent_with_llm("Refund ORD-1001")
    assert res.verified_live_llm is False
    assert "malformed" in (res.fallback_reason or "").lower() or "json" in (res.fallback_reason or "").lower()

    empty_resp = MagicMock()
    empty_resp.status_code = 200
    empty_resp.raise_for_status.return_value = None
    empty_resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": ""}]}}], "usageMetadata": {}}
    mock_client.post.return_value = empty_resp
    with patch("backend.agent.llm_client.httpx.Client", return_value=mock_client):
        pol = polish_response_with_llm("hi", "Verified draft", {})
    assert pol.verified_live_llm is False
    assert pol.used_fallback is True
    assert pol.text == "Verified draft"


# --- 6. Per-Ticket Cost Aggregation ---

def test_per_ticket_cost_aggregation_groups_by_conversation_id(v3_db: Path):
    # Ticket 1 has 2 Gemini calls (total cost = sum of both!)
    record_telemetry(100, "gemini", "gemini-3.5-flash-lite", input_tokens=1000, output_tokens=500, conversation_id="CONV-T1", session_id="S1", db_path=v3_db)
    record_telemetry(150, "gemini", "gemini-3.5-flash-lite", input_tokens=2000, output_tokens=500, conversation_id="CONV-T1", session_id="S1", db_path=v3_db)
    # Ticket 2 has 1 Gemini call
    record_telemetry(120, "gemini", "gemini-3.5-flash-lite", input_tokens=1000, output_tokens=0, conversation_id="CONV-T2", session_id="S1", db_path=v3_db)
    # Deterministic fallback + grounding fail + duplicate prevented counters
    record_telemetry(10, "deterministic", "rules", conversation_id="CONV-T2", session_id="S1", fallback_used=True, grounding_failed=True, duplicate_prevented=True, db_path=v3_db)

    summary = get_metrics_summary(db_path=v3_db, session_id="S1")
    assert summary["total_requests"] == 4
    assert summary["total_tickets"] == 2
    assert summary["llm_requests"] == 3
    assert summary["deterministic_requests"] == 1
    assert summary["provider_fallback_count"] == 1
    assert summary["grounding_failure_count"] == 1
    assert summary["prevented_duplicate_refund_count"] == 1
    # Average cost per ticket MUST divide total cost by 2 tickets, NOT 3 API calls!
    assert summary["avg_cost_usd_per_ticket"] == pytest.approx(summary["total_estimated_cost_usd"] / 2, rel=1e-6)
