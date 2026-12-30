"""Performance & Cost Metrics tracker (V3 — Per-Ticket Cost Aggregation).

Tracks individual API calls, chat messages, refund executions, and withdrawals —
and aggregates USD cost PER SUPPORT TICKET (grouped by `conversation_id`), never
treating each individual message as a separate ticket.
"""

from __future__ import annotations

import math
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import GEMINI_INPUT_PRICE_PER_1M, GEMINI_OUTPUT_PRICE_PER_1M
from backend.database.db import get_connection, write_transaction


def estimate_cost_usd(input_tokens: int, output_tokens: int, provider: str) -> tuple[float | None, str]:
    if provider != "gemini":
        return (None, "Deterministic local mode (no verified Gemini API call; USD cost N/A)")
    cost = (
        (input_tokens / 1_000_000.0) * GEMINI_INPUT_PRICE_PER_1M
        + (output_tokens / 1_000_000.0) * GEMINI_OUTPUT_PRICE_PER_1M
    )
    note = (
        f"Estimated using ${GEMINI_INPUT_PRICE_PER_1M:.2f}/1M input, "
        f"${GEMINI_OUTPUT_PRICE_PER_1M:.2f}/1M output."
    )
    return (round(cost, 8), note)


def record_telemetry(
    latency_ms: float,
    provider: str,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    conversation_id: str | None = None,
    session_id: str | None = None,
    event_kind: str = "chat",
    fallback_used: bool = False,
    grounding_failed: bool = False,
    duplicate_prevented: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    total_tokens = input_tokens + output_tokens
    est_cost, note = estimate_cost_usd(input_tokens, output_tokens, provider)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    event_id = f"MET-{uuid.uuid4().hex[:10].upper()}"
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO telemetry_events
            (event_id, session_id, conversation_id, event_kind, provider, model, latency_ms,
             input_tokens, output_tokens, total_tokens, estimated_cost_usd,
             fallback_used, grounding_failed, duplicate_prevented, cost_note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id, session_id, conversation_id, event_kind, provider, model,
                round(latency_ms, 2), input_tokens, output_tokens, total_tokens,
                est_cost, 1 if fallback_used else 0, 1 if grounding_failed else 0,
                1 if duplicate_prevented else 0, note, now,
            ),
        )
    return {
        "event_id": event_id,
        "event_kind": event_kind,
        "provider": provider,
        "model": model,
        "latency_ms": round(latency_ms, 2),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": est_cost,
        "fallback_used": fallback_used,
        "grounding_failed": grounding_failed,
        "duplicate_prevented": duplicate_prevented,
        "cost_note": note,
    }


def _percentile(sorted_values: list[float], p: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (len(sorted_values) - 1) * (p / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(sorted_values[low], 2)
    return round(sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (rank - low), 2)


def get_metrics_summary(
    db_path: Path | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    conn = get_connection(db_path)
    try:
        if session_id:
            rows = conn.execute(
                "SELECT * FROM telemetry_events WHERE session_id = ? ORDER BY created_at DESC LIMIT 1000",
                (session_id,),
            ).fetchall()
            ref_row = conn.execute(
                "SELECT COUNT(*) AS c FROM refunds WHERE session_id = ? AND refund_status = 'completed' AND idempotency_key NOT LIKE 'seed-%'",
                (session_id,),
            ).fetchone()
        else:
            rows = conn.execute(
                "SELECT * FROM telemetry_events ORDER BY created_at DESC LIMIT 1000"
            ).fetchall()
            ref_row = conn.execute(
                "SELECT COUNT(*) AS c FROM refunds WHERE refund_status = 'completed' AND idempotency_key NOT LIKE 'seed-%'"
            ).fetchone()
        successful_refund_count = int(ref_row["c"]) if ref_row else 0
    finally:
        conn.close()

    if not rows:
        return {
            "total_requests": 0,
            "total_tickets": 0,
            "chat_requests": 0,
            "refund_execution_requests": 0,
            "withdrawal_requests": 0,
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "chat_p50_latency_ms": None,
            "chat_p95_latency_ms": None,
            "exec_p50_latency_ms": None,
            "exec_p95_latency_ms": None,
            "avg_latency_ms": None,
            "llm_requests": 0,
            "deterministic_requests": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_tokens": 0,
            "avg_cost_usd_per_ticket": None,
            "avg_cost_usd_per_llm_ticket": None,
            "total_estimated_cost_usd": None,
            "provider_fallback_count": 0,
            "grounding_failure_count": 0,
            "successful_refund_count": successful_refund_count,
            "prevented_duplicate_refund_count": 0,
            "pricing_assumption": {
                "input_usd_per_1m": GEMINI_INPUT_PRICE_PER_1M,
                "output_usd_per_1m": GEMINI_OUTPUT_PRICE_PER_1M,
            },
            "note": "No tickets processed yet in this session.",
        }

    latencies = sorted(float(r["latency_ms"]) for r in rows)
    chat_lats = sorted(float(r["latency_ms"]) for r in rows if r["event_kind"] == "chat")
    exec_lats = sorted(float(r["latency_ms"]) for r in rows if r["event_kind"] == "refund_execution")
    withdrawal_count = sum(1 for r in rows if r["event_kind"] == "withdrawal")
    llm_rows = [r for r in rows if r["provider"] == "gemini" and r["estimated_cost_usd"] is not None]
    total_in = sum(int(r["input_tokens"]) for r in rows)
    total_out = sum(int(r["output_tokens"]) for r in rows)
    total_tok = sum(int(r["total_tokens"]) for r in rows)
    fallback_count = sum(int(r["fallback_used"]) for r in rows)
    grounding_fail_count = sum(int(r["grounding_failed"]) for r in rows)
    dup_prevented_count = sum(int(r["duplicate_prevented"]) for r in rows)

    # Aggregate cost strictly PER SUPPORT TICKET (grouped by conversation_id!)
    ticket_ids = {r["conversation_id"] for r in rows if r["conversation_id"]}
    cost_by_ticket: dict[str, float] = defaultdict(float)
    for r in llm_rows:
        tid = r["conversation_id"] or r["event_id"]
        cost_by_ticket[tid] += float(r["estimated_cost_usd"])

    total_cost = round(sum(cost_by_ticket.values()), 8) if cost_by_ticket else None
    avg_cost_per_llm_ticket = round(total_cost / len(cost_by_ticket), 8) if (total_cost is not None and cost_by_ticket) else None

    return {
        "total_requests": len(rows),
        "total_tickets": len(ticket_ids),
        "chat_requests": len(chat_lats),
        "refund_execution_requests": len(exec_lats),
        "withdrawal_requests": withdrawal_count,
        "p50_latency_ms": _percentile(latencies, 50),
        "p95_latency_ms": _percentile(latencies, 95),
        "chat_p50_latency_ms": _percentile(chat_lats, 50),
        "chat_p95_latency_ms": _percentile(chat_lats, 95),
        "exec_p50_latency_ms": _percentile(exec_lats, 50),
        "exec_p95_latency_ms": _percentile(exec_lats, 95),
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2),
        "llm_requests": len(llm_rows),
        "deterministic_requests": len(rows) - len(llm_rows),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_tokens": total_tok,
        "avg_cost_usd_per_ticket": avg_cost_per_llm_ticket,
        "avg_cost_usd_per_llm_ticket": avg_cost_per_llm_ticket,
        "total_estimated_cost_usd": total_cost,
        "provider_fallback_count": fallback_count,
        "grounding_failure_count": grounding_fail_count,
        "successful_refund_count": successful_refund_count,
        "prevented_duplicate_refund_count": dup_prevented_count,
        "pricing_assumption": {
            "input_usd_per_1m": GEMINI_INPUT_PRICE_PER_1M,
            "output_usd_per_1m": GEMINI_OUTPUT_PRICE_PER_1M,
        },
        "note": (
            "Measured from live requests in this session. Cost per ticket aggregates all verified "
            "Gemini API calls sharing the same conversation_id; deterministic fallback reports N/A."
        ),
    }
