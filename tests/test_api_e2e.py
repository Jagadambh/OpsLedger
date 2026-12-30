"""End-to-end FastAPI integration tests using TestClient and an isolated temp DB."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.database.seed import seed_db


@pytest.fixture()
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "api_e2e.db"
    monkeypatch.setenv("OPSL_DB_PATH", str(db_file))
    monkeypatch.setenv("OPSL_REFERENCE_DATE", "2026-12-30")
    monkeypatch.setenv("LLM_PROVIDER", "deterministic")
    seed_db(db_path=db_file)
    with TestClient(main_module.app) as client:
        yield client


def test_health_and_seeded_tables(api_client: TestClient):
    h = api_client.get("/api/health").json()
    assert h["status"] == "ok"
    assert h["chaos_orders"]["temp_503"] == "ORD-CHAOS-503"
    orders = api_client.get("/api/orders").json()
    assert orders["count"] == 31
    refunds = api_client.get("/api/refunds").json()
    assert refunds["count"] == 2
    policies = api_client.get("/api/policies").json()
    assert policies["count"] == 10


def test_full_multi_turn_approve_and_double_click_flow(api_client: TestClient):
    t1 = api_client.post("/api/chat", json={"message": "I want a refund please"}).json()
    assert t1["status"] == "awaiting_order_id"

    t2 = api_client.post(
        "/api/chat",
        json={"message": "Order ORD-1004, I changed my mind", "conversation_id": t1["conversation_id"]},
    ).json()
    assert t2["eligibility"]["final_refund_paise"] == 180000
    assert t2["approval"] is not None
    apr_id = t2["approval"]["approval_id"]

    # Pending approvals queue surfaces the request for Ops Staff View
    pending = api_client.get("/api/approvals/pending").json()
    assert pending["count"] == 1
    assert pending["approvals"][0]["approval_id"] == apr_id

    # Reject tampered payload from client
    bad = api_client.post(
        "/api/approvals/decide",
        json={"approval_id": apr_id, "decision": "approve", "expected_refund_paise": 210000},
    )
    assert bad.status_code == 400

    # Approve legitimately
    ok1 = api_client.post(
        "/api/approvals/decide",
        json={"approval_id": apr_id, "decision": "approve", "expected_refund_paise": 180000},
    ).json()
    assert ok1["status"] == "completed"
    assert ok1["execution"]["final_refund_paise"] == 180000

    # Double click replay returns already_processed
    ok2 = api_client.post(
        "/api/approvals/decide",
        json={"approval_id": apr_id, "decision": "approve", "expected_refund_paise": 180000},
    ).json()
    assert ok2["status"] == "already_processed"

    # Refund table updated once (2 seeded + 1 new = 3)
    refunds = api_client.get("/api/refunds").json()
    assert refunds["count"] == 3

    # Metrics recorded separately for chat vs refund_execution
    met = api_client.get("/api/metrics").json()
    assert met["total_requests"] >= 2
    assert met["chat_requests"] >= 2
    assert met["refund_execution_requests"] >= 1
    assert met["p50_latency_ms"] is not None
