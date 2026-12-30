# Technical Interview Preparation Guide — OpsLedger

This concise guide helps you explain **every major file and design decision** clearly and confidently during a live code walkthrough or extension interview.

## 1. The One-Sentence Pitch
> *"OpsLedger separates language understanding from business authority: the AI parses tickets and explains grounded policies, deterministic Python computes exact refund math in integer paise, human approval gates every mutation, and SQLite enforces exactly-once execution via unique constraints."*

## 2. File-by-File Map

| File | Responsibility | Likely Interview Question & Answer |
|---|---|---|
| `backend/config.py` | Env settings, pricing constants, precedence weights, rule thresholds | *Why put rule thresholds here?* Single source of truth mirrored against the 10 policy docs; no magic numbers buried in functions. |
| `backend/database/db.py` | SQLite schema, `BEGIN IMMEDIATE` atomic write lock | *How do you prevent race conditions?* Process-level `RLock` + `BEGIN IMMEDIATE` + DB-level `UNIQUE(order_id)` and `UNIQUE(idempotency_key)` on `refunds`. |
| `backend/database/seed.py` | Idempotent seed of 31 realistic orders relative to `reference_date` | *Why relative dates?* So `ORD-1002` is always 18 days after delivery no matter what calendar date an evaluator opens the app. |
| `backend/policies/loader.py` | Parses YAML-like frontmatter & numbered `##` sections into `PolicyChunk` | *How are conflicts tracked?* Each doc declares `precedence`, `effective_date`, and `supersedes: ["POL-RST-09 §1.1"]`. |
| `backend/policies/retriever.py` | Pure-Python TF-IDF retriever, conflict sorter, citation grounding check | *Why pure Python TF-IDF?* Zero heavy ML deps (runs smoothly on 512MB Render tier), fully explainable cosine similarity, fast (<2ms). |
| `backend/tools/schemas.py` | Strict Pydantic v2 `extra="forbid"` schemas + `Decimal` INR helpers | *Why `extra="forbid"` and integer paise?* Blocks unexpected tampered JSON fields and completely avoids floating-point rounding drift (`0.1 + 0.2 != 0.3`). |
| `backend/tools/order_lookup.py` | Tool 1: parameterized SQL order + account + shipment + refund lookup | *Why rename `customer_notes` to `customer_notes_untrusted`?* Explicit naming reminds developers and prompts to treat DB text as untrusted data. |
| `backend/tools/eligibility_engine.py` | Tool 2: 7 ordered gates + exact deduction & exemption math | *What if a customer lies that an item is defective?* Gate 6 checks `issue_verification_status == 'verified'` in the DB. Unverified claims escalate instead of waiving fees. |
| `backend/tools/refund_executor.py` | Tool 3: approval check, stale fingerprint check, Chaos Mode, atomic commit | *What if someone sends two requests with DIFFERENT idempotency keys?* `UNIQUE(order_id)` rejects the second request even with a brand-new key. |
| `backend/security/guard.py` | Injection scanner, `<untrusted_data>` XML escaping, secret redaction | *Is regex enough for security?* No! Regex is defense-in-depth for alerting/logging. Real security is that policy checks, math, and approval live **outside the LLM**. |
| `backend/agent/state.py` | SQLite conversation store + approval lifecycle (`pending/approved/rejected/executed/invalidated/expired`) | *How do you handle a changed request?* Changing order ID or reason calls `invalidate_pending_approvals()` so stale approvals can never be clicked. |
| `backend/agent/orchestrator.py` | Multi-turn loop with `MAX_AGENT_STEPS` cap, tool dispatch, trace & metrics | *How does abstention work?* Explicit unsupported topics & low-score KB misses trigger honest `"I don't know"` + escalation without guessing. |
| `backend/agent/llm_client.py` | Optional Gemini REST client via `httpx` | *What if the evaluator has no API key?* Auto-falls back to deterministic local phrasing and marks token cost honestly as `N/A (local)`. |
| `backend/metrics/tracker.py` | Records real latencies/tokens/cost into SQLite; computes p50/p95 | *How do you avoid fake metrics?* Cost is only estimated when `provider == "gemini"`; deterministic calls record `0` tokens and `None` cost. |
| `backend/evals/cases.py` & `runner.py` | 38 isolated-DB end-to-end tests (15 mandatory + 23 extended) | *How do you rerun them?* Single command: `python -m backend.evals.runner`. |

## 3. Common Live-Extension Prompts You Should Be Ready For
- **"Add a new tier (e.g., VIP with 60-day window):"** Update `POL-TIR-07`, add `VIP_RETURN_WINDOW_DAYS = 60` in `config.py`, add the `elif` in `eligibility_engine.py`, extend DB `CHECK` constraint on `account_tier`, add a Pytest case.
- **"Add a flat ₹50 pickup fee for remote hubs:"** Update `POL-REG-06`, append a `DeductionLine(code='remote_pickup_fee')` to `deductions` inside `eligibility_engine.py` (making sure `total_deductions` includes it and stays `<= total_paid_paise`), add a boundary test.
- **"Add hybrid search (TF-IDF + embeddings) with RRF:"** Add a second scorer in `retriever.py` and fuse ranks using `1 / (60 + rank_tfidf) + 1 / (60 + rank_vec)`.
