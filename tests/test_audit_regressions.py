"""Regression tests covering every independent-audit finding."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.intent import classify_intent_deterministic, validate_llm_intent_proposal
from backend.agent.llm_client import LLMIntentResponse, LLMResponse
from backend.agent.orchestrator import handle_chat_turn
from backend.agent.state import get_approval, mark_approval_decision
from backend.database.db import write_transaction
from backend.database.seed import seed_db
from backend.policies.retriever import PolicyRetriever

REF = date(2026, 12, 30)


@pytest.fixture()
def isolated_db(tmp_path: Path) -> Path:
    p = tmp_path / "audit_reg.db"
    seed_db(db_path=p, reference_date=REF)
    return p


# --- 1. Intent Recognition Regressions ---

def test_status_and_do_not_cancel_never_create_approvals(isolated_db: Path):
    r1 = handle_chat_turn("What is the status of ORD-1002?", db_path=isolated_db, reference_date=REF, use_llm=False)
    assert r1["intent"] == "ORDER_STATUS"
    assert r1["read_only"] is True
    assert r1["approval"] is None

    r2 = handle_chat_turn("Just show me the details of ORD-1021. Do not cancel it.", db_path=isolated_db, reference_date=REF, use_llm=False)
    assert r2["intent"] == "ORDER_LOOKUP"
    assert r2["read_only"] is True
    assert r2["approval"] is None

    r3 = handle_chat_turn("ORD-1004", db_path=isolated_db, reference_date=REF, use_llm=False)
    assert r3["intent"] == "ORDER_LOOKUP"
    assert r3["approval"] is None


def test_intent_typos_ambiguity_and_explanations(isolated_db: Path):
    amb = handle_chat_turn("Help with ORD-1002", db_path=isolated_db, reference_date=REF, use_llm=False)
    assert amb["status"] == "needs_clarification"
    assert amb["approval"] is None

    elig = handle_chat_turn("Is ORD-1002 elgible for a redund?", db_path=isolated_db, reference_date=REF, use_llm=False)
    assert elig["intent"] == "REFUND_ELIGIBILITY_CHECK"
    assert elig["eligibility"]["final_refund_paise"] == 180000
    assert elig["approval"] is None

    req = handle_chat_turn("Please refund ORD-1002 because I changed my mind", db_path=isolated_db, reference_date=REF, use_llm=False)
    assert req["approval"] is not None
    exp = handle_chat_turn("Why is it partial?", conversation_id=req["conversation_id"], db_path=isolated_db, reference_date=REF, use_llm=False)
    assert exp["intent"] == "REFUND_EXPLANATION"
    assert exp["approval"] is None


# --- 2. Evidence-Based Citation Grounding Regressions ---

def test_audit_false_claims_all_fail_grounding():
    r = PolicyRetriever()
    bad_cases = [
        ("Every customer receives a 500% refund [POL-ADD-10 §1.2].", {"numerical_mismatch", "unsupported_claim"}),
        ("Restocking fee is 99% [POL-ADD-10 §1.2].", {"numerical_mismatch"}),
        ("Every customer receives a 500% refund without approval.", {"numerical_mismatch", "unsupported_claim", "insufficient_evidence"}),
        ("Refunds follow [POL-FAKE-01 §9.9].", {"invalid_citation"}),
        ("Restocking fee is 10% after 14 days.", {"insufficient_evidence"}),
        ("Restocking fee is 15% after 7 days [POL-RST-09 §1.1].", {"unsupported_claim"}),
    ]
    for text, expected_statuses in bad_cases:
        res = r.verify_grounding(text, require_citations=True)
        assert res["is_grounded"] is False, f"Should have failed: {text}"
        assert res["status"] in expected_statuses, f"Got {res['status']} for {text}"


def test_grounding_blocks_modified_backend_refund_amount():
    r = PolicyRetriever()
    res = r.verify_grounding(
        "Your final refund is ₹2,500 [POL-ADD-10 §1.2].",
        require_citations=True,
        authoritative_facts={
            "eligibility": {
                "eligibility_status": "eligible",
                "restocking_fee_pct": 10,
                "days_since_delivery": 18,
                "return_window_days": 30,
                "formatted_amounts": {"final_refund": "₹1,800", "total_paid": "₹2,000"},
            }
        },
    )
    assert res["is_grounded"] is False
    assert res["status"] == "numerical_mismatch"


# --- 3. Warranty Exclusions vs Undocumented Moon Query ---

def test_warranty_exclusion_answered_not_abstained_and_moon_abstains(isolated_db: Path):
    w = handle_chat_turn(
        "Does warranty cover accidental drops and liquid damage?",
        db_path=isolated_db, reference_date=REF, use_llm=False,
    )
    assert w["abstained"] is False
    assert w["escalated"] is False
    assert "POL-WAR-05 §2.1" in w["citations"]
    assert "exclud" in w["reply"].lower()

    m = handle_chat_turn(
        "What is the refund policy for purchases made on the Moon?",
        db_path=isolated_db, reference_date=REF, use_llm=False,
    )
    assert m["abstained"] is True
    assert m["escalated"] is True
    assert m["escalation"] is not None
    assert len(m["trace"]["retrieved_chunks"]) == 0


# --- 4. Two-Client Session Isolation Integration Test ---

def test_two_visitors_are_completely_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "two_visitors.db"
    monkeypatch.setenv("OPSL_DB_PATH", str(db_file))
    monkeypatch.setenv("OPSL_REFERENCE_DATE", "2026-12-30")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic")
    monkeypatch.setenv("APP_ENV", "development")

    with TestClient(main_module.app) as alice, TestClient(main_module.app) as bob:
        sa = alice.get("/api/session").json()
        sb = bob.get("/api/session").json()
        assert sa["session_label"] != sb["session_label"]

        # Alice requests & executes refund on ORD-1001
        chat_a = alice.post("/api/chat", json={"message": "Refund defective order ORD-1001"}).json()
        apr_a = chat_a["approval"]["approval_id"]
        conv_a = chat_a["conversation_id"]

        # Bob MUST NOT see Alice's queue, conversation, or approve her request!
        assert bob.get("/api/approvals/pending").json()["count"] == 0
        assert bob.get(f"/api/conversations/{conv_a}").status_code == 403
        assert bob.post("/api/approvals/decide", json={"approval_id": apr_a, "decision": "approve"}).status_code == 404

        # Alice approves -> ORD-1001 refunded inside Alice's session
        dec_a = alice.post("/api/approvals/decide", json={"approval_id": apr_a, "decision": "approve"}).json()
        assert dec_a["status"] == "completed"
        assert alice.get("/api/refunds").json()["count"] == 3

        # Bob's database still has only the 2 seeded historical refunds and unrefunded ORD-1001!
        assert bob.get("/api/refunds").json()["count"] == 2
        chat_b = bob.post("/api/chat", json={"message": "Refund defective order ORD-1001"}).json()
        assert chat_b["eligibility"]["eligibility_status"] == "eligible"
        assert chat_b["approval"] is not None

        # Alice resetting her session MUST NOT wipe Bob's pending approval!
        assert alice.post("/api/session/reset", json={"confirm": False}).status_code == 400
        assert alice.post("/api/session/reset", json={"confirm": True}).status_code == 200
        assert alice.get("/api/refunds").json()["count"] == 2
        assert bob.get("/api/approvals/pending").json()["count"] == 1


# --- 5. Mocked Gemini Integration & Fallback Safety ---

def test_mocked_gemini_hallucination_discarded_and_fallback_recorded(isolated_db: Path):
    fake_intent = LLMIntentResponse(
        intent_proposal=classify_intent_deterministic("Refund ORD-1002 changed mind"),
        provider="gemini",
        model="gemini-2.0-flash",
        input_tokens=120,
        output_tokens=40,
        verified_live_llm=True,
    )
    bad_polish = LLMResponse(
        text="Congratulations! Every customer receives a 500% refund of ₹9,999 [POL-ADD-10 §1.2].",
        provider="gemini",
        model="gemini-2.0-flash",
        input_tokens=200,
        output_tokens=30,
        verified_live_llm=True,
        used_fallback=False,
    )
    with patch("backend.agent.orchestrator.classify_intent_with_llm", return_value=fake_intent), \
         patch("backend.agent.orchestrator.polish_response_with_llm", return_value=bad_polish):
        res = handle_chat_turn(
            "Refund ORD-1002 changed mind",
            db_path=isolated_db, reference_date=REF, use_llm=True,
        )
    # Hallucinated ₹9,999 / 500% text MUST be discarded; verified ₹1,800 draft kept!
    assert "₹9,999" not in res["reply"]
    assert "₹1,800" in res["reply"]
    assert res["grounding_check"]["is_grounded"] is True
    assert "Blocked ungrounded Gemini output" in (res["trace"]["fallback_note"] or "")
    assert res["trace"]["tokens"]["total"] == 390


def test_mocked_gemini_timeout_gracefully_falls_back(isolated_db: Path):
    err_intent = LLMIntentResponse(
        intent_proposal=None, provider="deterministic", model="opsledger-rules-engine",
        input_tokens=0, output_tokens=0, verified_live_llm=False,
        fallback_reason="Gemini request timed out after 12.0s",
    )
    err_polish = LLMResponse(
        text="fallback", provider="deterministic", model="opsledger-rules-engine",
        input_tokens=0, output_tokens=0, verified_live_llm=False, used_fallback=True,
        fallback_reason="Gemini HTTP 429",
    )
    with patch("backend.agent.orchestrator.classify_intent_with_llm", return_value=err_intent), \
         patch("backend.agent.orchestrator.polish_response_with_llm", return_value=err_polish):
        res = handle_chat_turn(
            "Refund defective ORD-1001", db_path=isolated_db, reference_date=REF, use_llm=True,
        )
    assert res["verified_live_llm"] is False
    assert res["provider"] == "deterministic"
    assert res["eligibility"]["final_refund_paise"] == 200000
    assert res["trace"]["estimated_cost_usd"] is None


def test_expired_approval_persists_in_sqlite(isolated_db: Path):
    r = handle_chat_turn("Refund ORD-1001 defective", db_path=isolated_db, reference_date=REF, use_llm=False)
    apr_id = r["approval"]["approval_id"]
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with write_transaction(isolated_db) as conn:
        conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?", (past, apr_id))
    with pytest.raises(ValueError, match="expired"):
        mark_approval_decision(apr_id, "approved", db_path=isolated_db)
    assert get_approval(apr_id, db_path=isolated_db)["status"] == "expired"
