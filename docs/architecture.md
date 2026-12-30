# OpsLedger Architecture Overview

## Core Principle

> **The AI understands the request. The policies determine eligibility. The backend calculates the refund. The human approves the transaction. The database ensures that the refund happens only once.**

## System Flow

```mermaid
flowchart TD
    U[Customer / Ops Staff Demo View] --> FE[React + Vite Dashboard]
    FE -->|HttpOnly Session Cookie| API[FastAPI Backend + Rate Limit + CORS]
    API --> SEC[Security Guard: Injection Scan & Untrusted Framing]
    SEC --> ORCH[Multi-Turn Agent Orchestrator\nHard Cap: MAX_AGENT_STEPS = 8]
    ORCH --> INT[16-Intent Classifier\nDeterministic + Validated Gemini JSON]
    ORCH --> KB[TF-IDF Policy Retriever\n10 Docs + OOV Gate + Conflict Precedence]
    ORCH --> T1[Tool 1: order_lookup\nSession-Scoped Parameterized SQLite]
    ORCH --> T2[Tool 2: eligibility_engine\nExact Paise / Decimal Math]
    ORCH --> WDR[Atomic Refund Withdrawal\nCustomer View Only -> cancelled]
    T2 --> GRD[Exact Decimal & Semantic Grounding Check\nRuns on Draft & Gemini Outputs]
    ORCH --> LLM[Optional Gemini API\ngemini-3.5-flash-lite — Never Math or DB Writes]
    T2 --> APR[Ops Staff Approval Gate\n9-State Lifecycle + SHA-256 Fingerprint]
    APR -->|Approve & Execute / Reject| T3[Tool 3: refund_executor\nAtomic BEGIN IMMEDIATE + Chaos Mode]
    T3 --> DB[(SQLite DB v3\nUNIQUE session_id+order_id & idempotency_key)]
    T3 --> MET[Per-Ticket Telemetry & Operation Logs]
    DB --> FE
```

## Role Separation (Demo UX Toggle — No Login)

- **Customer View:** Submits requests, views read-only estimates/status, and can click **Withdraw Refund Request** on active pending requests. Cannot self-approve or jump directly into the Ops Staff Queue from a customer card.
- **Ops Staff View:** Reviews the isolated approval queue, executes **Approve & Execute**, **Reject**, or Chaos Mode **Reconcile / Retry**, and inspects read-only tables, traces, and metrics. Does not display a customer **Withdraw** button.
- *Note:* The switcher is a demonstration toggle (zero login per assignment brief), not production RBAC.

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

1. **Anonymous Session Isolation:** Server-generated `HttpOnly` cookies isolate each visitor's 31 orders, refunds, approvals, escalations, conversations, operation logs, and traces.
2. **Untrusted Data Isolation:** `customer_notes`, user messages, and policy excerpts are wrapped inside `<untrusted_data>` tags with XML escaping and scanned by `backend/security/guard.py`.
3. **Zero LLM Math or DB Authority:** The LLM never computes refund amounts, alters verified order IDs, or executes SQL.
4. **Exact Decimal & Semantic Grounding:** Verifies citations, exact `Decimal` numbers (`10% != 1% != 100% != 1000%`), INR figures against backend tool outputs, tier/section applicability, and superseded rules.
5. **Approval Binding & Staleness:** Approvals store a SHA-256 `order_state_fingerprint`, exact `expected_refund_paise`, `operation`, and expiry timestamp. Withdrawn (`cancelled`) approvals are blocked with HTTP `409`.
6. **Exactly-Once Guarantee:** SQLite enforces `UNIQUE(session_id, order_id)` AND `UNIQUE(session_id, idempotency_key)` inside `BEGIN IMMEDIATE` transactions serialized by a lock.
7. **Trace Redaction:** `redact_secrets()` strips API keys, bearer tokens, and system prompts before traces reach the UI.
