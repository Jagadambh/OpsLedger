# OpsLedger Architecture Overview

## Core Principle

> **The AI understands the request. The policies determine eligibility. The backend calculates the refund. The human approves the transaction. The database ensures that the refund happens only once.**

## System Flow

```mermaid
flowchart TD
    U[User / Staff Support Ticket] --> FE[React + Vite Dashboard]
    FE --> API[FastAPI Backend + Rate Limit + CORS]
    API --> SEC[Security Guard: Injection Scan & Untrusted Framing]
    SEC --> ORCH[Multi-Turn Agent Orchestrator\nHard Cap: MAX_AGENT_STEPS = 6]
    ORCH --> KB[TF-IDF Policy Retriever\n10 Docs + Conflict Precedence]
    ORCH --> T1[Tool 1: order_lookup\nParameterized SQLite]
    ORCH --> T2[Tool 2: eligibility_engine\nExact Paise / Decimal Math]
    T2 --> GRD[Grounding Check\nValidates Inline Citations]
    ORCH --> LLM[Optional Gemini API Polish\nNever Calculates Math]
    T2 --> APR[Human Approval Modal\nBound to Order + Amount + Fingerprint]
    APR -->|Approve & Execute| T3[Tool 3: refund_executor\nAtomic BEGIN IMMEDIATE + Chaos Mode]
    T3 --> DB[(SQLite DB\nUNIQUE order_id + UNIQUE idempotency_key)]
    T3 --> MET[Telemetry & Operation Logs]
    DB --> FE
```

## Policy Conflict Precedence Hierarchy

| Priority | Category | Documents |
|---:|---|---|
| **100** | Dated Addendum | `POL-ADD-10` (v2.0, effective `2026-09-01`) |
| **80** | Fraud & Risk Override | `POL-FRD-04` (v1.3) |
| **70** | Specific Exceptions | `POL-WAR-05`, `POL-REG-06`, `POL-TIR-07` |
| **60** | Operational Fees & Cancellations | `POL-RST-09` (partially superseded), `POL-CAN-08` |
| **50** | General Policies | `POL-REF-01`, `POL-RET-02`, `POL-SHP-03` |

Ties are resolved by newer `effective_date`.

## Security Boundaries

1. **Untrusted Data Isolation:** `customer_notes`, user messages, and policy excerpts are wrapped inside `<untrusted_data>` tags with XML escaping and scanned by `backend/security/guard.py`.
2. **Zero LLM Math or DB Authority:** The LLM never computes refund amounts or executes SQL.
3. **Approval Binding & Staleness:** Approvals store a SHA-256 `order_state_fingerprint`, exact `expected_refund_paise`, `operation`, and expiry timestamp. Any state or request change invalidates stale approvals.
4. **Exactly-Once Guarantee:** SQLite enforces `UNIQUE(order_id)` AND `UNIQUE(idempotency_key)` inside `BEGIN IMMEDIATE` transactions serialized by a lock.
5. **Trace Redaction:** `redact_secrets()` strips API keys, bearer tokens, and system prompts before traces reach the UI.
