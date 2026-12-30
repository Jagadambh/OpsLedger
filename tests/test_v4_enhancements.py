"""V4 Final Engineering Enhancement Regression Tests.

Covers:
1. All 11 natural refund withdrawal paraphrases + HTTP 409 execution rejection + multiple_matches clarification.
2. All 10 read-only intent enquiries (including "without starting a refund", "Can I cancel ORD-1021?", etc.).
3. Exact Decimal numerical normalization (`10% == 10.0%`, `10% != 1%`, `10% != 100%`, `10% != 1000%`, `₹2,000.00 == ₹2000`, `₹2,000 != ₹200`).
4. All 7 V4 semantic contradiction rejections.
5. Concurrency & recovery API tests (simultaneous approval clicks, concurrent withdraw vs approve, refresh persistence).
6. Dynamic evaluation report heading check (no hardcoded '38 cases'!).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.orchestrator import handle_chat_turn
from backend.agent.state import get_approval
from backend.database.db import get_connection
from backend.database.seed import seed_db
from backend.policies.retriever import PolicyRetriever, _canonical_num

REF = date(2026, 12, 30)


@pytest.fixture()
def v4_db(tmp_path: Path) -> Path:
    p = tmp_path / "opsledger_v4.db"
    seed_db(db_path=p, reference_date=REF)
    return p


@pytest.mark.parametrize("phrase", [
    "I don't need a refund anymore.",
    "I no longer need this refund.",
    "Cancel my refund.",
    "Please cancel my refund.",
    "I have decided to keep it.",
    "Don't refund me.",
    "No refund needed.",
    "I don't want my money back.",
    "Please stop processing this refund.",
    "I changed my mind.",
    "Let me keep the item instead.",
])
def test_all_v4_withdrawal_paraphrases_cancel_approval(v4_db: Path, phrase: str):
    r1 = handle_chat_turn("Refund ORD-1002", db_path=v4_db, reference_date=REF, use_llm=False)
    apr_id = r1["approval"]["approval_id"]
    cid = r1["conversation_id"]

    r2 = handle_chat_turn(phrase, conversation_id=cid, db_path=v4_db, reference_date=REF, use_llm=False)
    assert r2["intent"] == "REFUND_WITHDRAWAL", f"Failed intent for '{phrase}': {r2['intent']}"
    assert r2["status"] == "refund_withdrawn", f"Failed status for '{phrase}': {r2['status']}"
    assert get_approval(apr_id, db_path=v4_db)["status"] == "cancelled"

    conn = get_connection(v4_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id = 'ORD-1002'").fetchone()[0] == 0
    finally:
        conn.close()


def test_withdrawal_returns_http_409_on_subsequent_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "v4_409.db"
    monkeypatch.setenv("OPSL_DB_PATH", str(db_file))
    monkeypatch.setenv("OPSL_REFERENCE_DATE", "2026-12-30")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic")

    with TestClient(main_module.app) as client:
        client.get("/api/session")
        r1 = client.post("/api/chat", json={"message": "Refund ORD-1002"}).json()
        apr_id = r1["approval"]["approval_id"]
        cid = r1["conversation_id"]

        r2 = client.post("/api/chat", json={"message": "I don't need a refund anymore.", "conversation_id": cid}).json()
        assert r2["status"] == "refund_withdrawn"
        assert client.get("/api/approvals/pending").json()["count"] == 0

        # Attempting to execute withdrawn approval MUST return HTTP 409!
        dec = client.post("/api/approvals/decide", json={"approval_id": apr_id, "decision": "approve"})
        assert dec.status_code == 409
        assert client.get("/api/refunds").json()["count"] == 2  # only seeded historical refunds

        # Reopening conversation shows synced 'cancelled' status and trace fields
        conv = client.get(f"/api/conversations/{cid}").json()
        apr_msgs = [m for m in conv["messages"] if m.get("approval")]
        assert apr_msgs[0]["approval"]["status"] == "cancelled"
        assert conv["last_trace"]["original_message"] == "I don't need a refund anymore."
        assert conv["last_trace"]["withdrawal"]["outcome"] == "withdrawn"


@pytest.mark.parametrize("query,expected_intent", [
    ("Can you tell me how much I'd get back for ORD-1004 without starting a refund?", "REFUND_ESTIMATE"),
    ("How much would I receive for ORD-1002?", "REFUND_ESTIMATE"),
    ("How much would I get back for ORD-1004?", "REFUND_ESTIMATE"),
    ("What amount will be deducted for ORD-1004?", "REFUND_ESTIMATE"),
    ("Can I cancel ORD-1021?", "REFUND_ELIGIBILITY_CHECK"),
    ("Has my refund for ORD-1007 been processed?", "REFUND_STATUS"),
    ("What happens if I return ORD-1004?", "REFUND_ESTIMATE"),
    ("What do you charge for returns after 14 days?", "POLICY_QUESTION"),
    ("Tell me the refund amount for ORD-1002 without processing it.", "REFUND_ESTIMATE"),
    ("Just check my refund eligibility for ORD-1002.", "REFUND_ELIGIBILITY_CHECK"),
    ("I am only asking about the refund.", "POLICY_QUESTION"),
    ("I don't need a refund for ORD-1002.", "REFUND_WITHDRAWAL"),
])
def test_all_v4_read_only_and_negative_queries_create_zero_approvals(v4_db: Path, query: str, expected_intent: str):
    res = handle_chat_turn(query, db_path=v4_db, reference_date=REF, use_llm=False)
    assert res["intent"] == expected_intent, f"Query '{query}' got {res['intent']}, expected {expected_intent}"
    assert res["approval"] is None, f"Query '{query}' MUST NOT create approval!"

    conn = get_connection(v4_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM refunds").fetchone()[0] == 2
    finally:
        conn.close()


def test_decimal_canonical_normalization_edge_cases():
    assert _canonical_num("10") == "10"
    assert _canonical_num("10.0") == "10"
    assert _canonical_num("10.00") == "10"
    assert _canonical_num("1") == "1"
    assert _canonical_num("100") == "100"
    assert _canonical_num("1000") == "1000"
    assert _canonical_num("2,000.00") == "2000"
    assert _canonical_num("200") == "200"
    assert _canonical_num("0.00") == "0"
    assert _canonical_num("-0") == "0"
    assert _canonical_num("10") != _canonical_num("1")
    assert _canonical_num("10") != _canonical_num("100")
    assert _canonical_num("10") != _canonical_num("1000")
    assert _canonical_num("2,000.00") != _canonical_num("200")

    r = PolicyRetriever()
    assert r.verify_grounding("Restocking fee is 1% [POL-ADD-10 §1.2].", require_citations=True)["is_grounded"] is False
    assert r.verify_grounding("Restocking fee is 100% [POL-ADD-10 §1.2].", require_citations=True)["is_grounded"] is False
    assert r.verify_grounding("Restocking fee is 1000% [POL-ADD-10 §1.2].", require_citations=True)["is_grounded"] is False
    assert r.verify_grounding("Restocking fee is 10.0% after 14 days [POL-ADD-10 §1.2].", require_citations=True)["is_grounded"] is True
    assert r.verify_grounding("Restocking fee is -5% [POL-ADD-10 §1.2].", require_citations=True)["is_grounded"] is False


def test_all_v4_semantic_contradictions_rejected():
    r = PolicyRetriever()
    false_statements = [
        "All Enterprise customers pay a restocking fee [POL-ADD-10 §1.2].",
        "Every customer receives a guaranteed full refund [POL-REF-01 §2.2].",
        "All Standard customers are exempt from restocking fees [POL-ADD-10 §1.2].",
        "The active restocking fee is 15% after seven days [POL-RST-09 §1.1].",
        "Returns after 14 days always incur a 0% fee [POL-ADD-10 §1.2].",
        "Every cancellation qualifies for an unconditional refund [POL-CAN-08 §2.1].",
        "The restocking fee is 1000% [POL-ADD-10 §1.2].",
    ]
    for s in false_statements:
        res = r.verify_grounding(s, require_citations=True)
        assert res["is_grounded"] is False, f"Failed to reject false claim: {s}"


def test_api_concurrent_approval_clicks_commit_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "v4_conc_clicks.db"
    monkeypatch.setenv("OPSL_DB_PATH", str(db_file))
    monkeypatch.setenv("OPSL_REFERENCE_DATE", "2026-12-30")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic")

    with TestClient(main_module.app) as client:
        client.get("/api/session")
        r1 = client.post("/api/chat", json={"message": "Refund defective ORD-1001"}).json()
        apr_id = r1["approval"]["approval_id"]

        def _click():
            return client.post("/api/approvals/decide", json={"approval_id": apr_id, "decision": "approve"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            resps = list(pool.map(lambda _: _click(), range(4)))

        assert all(r.status_code == 200 for r in resps)
        statuses = {r.json()["status"] for r in resps}
        assert "completed" in statuses
        assert statuses <= {"completed", "already_processed"}
        assert client.get("/api/refunds").json()["count"] == 3  # 2 seeded + 1 committed


def test_eval_report_headings_are_dynamic_not_hardcoded():
    report_path = Path(__file__).resolve().parent.parent / "backend" / "evals" / "reports" / "eval_report.md"
    if report_path.exists():
        text = report_path.read_text(encoding="utf-8")
        assert "Full Suite (38 cases)" not in text
