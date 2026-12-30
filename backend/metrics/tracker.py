"""Performance & Cost Metrics tracker (Stretch 3).

Stores actual measured per-ticket latency, token counts, and estimated USD cost
in SQLite. When running in deterministic local mode (no external LLM call),
token counts are 0 and cost is marked clearly as unavailable/N/A rather than fabricated.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import GEMINI_INPUT_PRICE_PER_1M, GEMINI_OUTPUT_PRICE_PER_1M
from backend.database.db import get_connection, write_transaction


def estimate_cost_usd(input_tokens: int, output_tokens: int, provider: str) -> tuple[float | None, str]:
    if provider != "gemini":
        return (None, "Deterministic local mode (no external LLM API call; USD cost N/A)")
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
            (event_id, conversation_id, provider, model, latency_ms,
             input_tokens, output_tokens, total_tokens, estimated_cost_usd,
             cost_note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id, conversation_id, provider, model, round(latency_ms, 2),
                input_tokens, output_tokens, total_tokens, est_cost, note, now,
            ),
        )
    return {
        "event_id": event_id,
        "provider": provider,
        "model": model,
        "latency_ms": round(latency_ms, 2),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": est_cost,
        "cost_note": note,
    }


def _percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (len(sorted_values) - 1) * (p / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(sorted_values[low], 2)
    val = sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (rank - low)
    return round(val, 2)


def get_metrics_summary(db_path: Path | None = None) -> dict[str, Any]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM telemetry_events ORDER BY created_at DESC LIMIT 500"
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return {
            "total_requests": 0,
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "avg_latency_ms": None,
            "llm_requests": 0,
            "deterministic_requests": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_tokens": 0,
            "avg_cost_usd_per_llm_ticket": None,
            "total_estimated_cost_usd": None,
            "pricing_assumption": {
                "input_usd_per_1m": GEMINI_INPUT_PRICE_PER_1M,
                "output_usd_per_1m": GEMINI_OUTPUT_PRICE_PER_1M,
            },
            "note": "No tickets processed yet.",
        }

    latencies = sorted(float(r["latency_ms"]) for r in rows)
    llm_rows = [r for r in rows if r["provider"] == "gemini" and r["estimated_cost_usd"] is not None]
    total_in = sum(int(r["input_tokens"]) for r in rows)
    total_out = sum(int(r["output_tokens"]) for r in rows)
    total_tok = sum(int(r["total_tokens"]) for r in rows)

    total_cost = round(sum(float(r["estimated_cost_usd"]) for r in llm_rows), 6) if llm_rows else None
    avg_cost = round(total_cost / len(llm_rows), 6) if (total_cost is not None and llm_rows) else None

    return {
        "total_requests": len(rows),
        "p50_latency_ms": _percentile(latencies, 50),
        "p95_latency_ms": _percentile(latencies, 95),
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2),
        "llm_requests": len(llm_rows),
        "deterministic_requests": len(rows) - len(llm_rows),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_tokens": total_tok,
        "avg_cost_usd_per_llm_ticket": avg_cost,
        "total_estimated_cost_usd": total_cost,
        "pricing_assumption": {
            "input_usd_per_1m": GEMINI_INPUT_PRICE_PER_1M,
            "output_usd_per_1m": GEMINI_OUTPUT_PRICE_PER_1M,
        },
        "note": (
            "Measured from live requests. Token/USD metrics reflect real Gemini API usage only; "
            "deterministic local fallback requests record 0 API tokens and N/A cost."
        ),
    }
