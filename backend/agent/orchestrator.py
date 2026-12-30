"""Multi-turn OpsLedger Support Agent Orchestrator.

Core principle:
  The AI understands the request. The policies determine eligibility.
  The backend calculates the refund. The human approves the transaction.
  The database ensures the refund happens only once.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from backend.agent.llm_client import polish_response_with_llm
from backend.agent.state import (
    create_approval_request,
    get_or_create_conversation,
    invalidate_pending_approvals,
    save_conversation,
)
from backend.config import MAX_AGENT_STEPS
from backend.metrics.tracker import record_telemetry
from backend.policies.retriever import RetrievalHit, get_retriever
from backend.security.guard import redact_secrets, scan_untrusted_text
from backend.tools.eligibility_engine import evaluate_eligibility
from backend.tools.order_lookup import lookup_order
from backend.tools.schemas import (
    EligibilityInput,
    EligibilityOutput,
    OrderLookupInput,
    paise_to_inr_str,
)

_ORDER_ID_EXTRACT_RE = re.compile(r"\b(ORD-[A-Z0-9-]+)\b", re.IGNORECASE)
_BAD_ORDER_RE = re.compile(r"\border\s*(?:#|id\s*[:=]?\s*)?([A-Z]{2,5}-\d{2,6}|\d{4,8})\b", re.IGNORECASE)

# Explicit out-of-scope / unsupported topics where OpsLedger MUST say "I don't know" & escalate
_UNSUPPORTED_TOPIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("international_statutory_law", re.compile(r"\b(eu\b|european union|gdpr|uk consumer|germany|us state|california|statutory withdrawal|customs duty refund|international return)\b", re.I)),
    ("unsupported_warranty", re.compile(r"\b(liquid damage|water damage|accidental drop|dropped (it|my|the)|cracked screen|extended warranty|multi[- ]year care|applecare|third[- ]party repair|international warranty|software rooting)\b", re.I)),
    ("unknown_policy_topic", re.compile(r"\b(price[- ]match|loyalty points?|reward points?|crypto(currency)?|bitcoin|nft|gift card|store credit conversion|employee discount|franchise|b2b liquidation|affiliate commission|tax[- ]free|drone delivery|carbon offset|pet policy|subscription pause)\b", re.I)),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _detect_reason(message: str) -> str | None:
    low = message.lower()
    if any(k in low for k in ("cancel before ship", "cancel my order", "cancel the order", "cancel shipment", "cancel order", "cancellation")):
        return "cancel_before_ship"
    if any(k in low for k in ("defective", "defect", "not working", "stopped working", "broken on arrival", "doa", "dead on arrival")):
        return "defective"
    if any(k in low for k in ("damaged", "crushed", "cracked in transit", "broken in transit")):
        return "damaged"
    if any(k in low for k in ("wrong item", "incorrect item", "incorrect product", "wrong size", "different product", "wrong product")):
        return "wrong_item"
    if any(k in low for k in ("changed mind", "change my mind", "no longer need", "don't want", "dont want", "wrong color")):
        return "changed_mind"
    return None


def _is_followup_explanation(message: str) -> bool:
    low = message.lower()
    return any(
        k in low
        for k in (
            "why is it partial", "why partial", "why not full", "why wasn't it full",
            "why delivery", "delivery charge", "shipping charge", "shipping fee",
            "why restocking", "restocking fee", "why was it waived", "waived",
            "why rejected", "why ineligible", "enterprise exemption", "tier exemption",
            "explain the deduction", "explain deduction", "explain the calculation",
            "breakdown",
        )
    )


def _is_policy_question(message: str) -> bool:
    low = message.lower()
    return any(
        k in low
        for k in (
            "policy", "policies", "rule", "rules", "conflict", "addendum", "precedence",
            "window", "how many days", "eligible", "exempt", "restocking", "delivery charge",
            "warranty", "fraud", "regional", "northeast", "in-ne", "in-jk", "jammu",
            "cancel", "tier", "enterprise", "premium", "standard",
        )
    )


def _is_refund_or_action_request(message: str) -> bool:
    low = message.lower()
    return any(
        k in low
        for k in (
            "refund", "return", "cancel", "reimburse", "money back", "lookup", "look up",
            "check order", "status of", "issue a", "process", "replace",
        )
    )


def _extract_order_id(message: str) -> str | None:
    m = _ORDER_ID_EXTRACT_RE.search(message)
    if m:
        return m.group(1).upper().rstrip(".,!?;:")
    return None


def _check_unsupported_topic(message: str) -> tuple[str | None, str]:
    for topic, pat in _UNSUPPORTED_TOPIC_PATTERNS:
        m = pat.search(message)
        if m:
            return topic, m.group(0)
    return None, ""


def _build_followup_answer(elig: EligibilityOutput, question: str) -> str:
    low = question.lower()
    lines: list[str] = [f"Here is the exact explanation for **{elig.order_id}** ({elig.product_name}):"]
    if any(k in low for k in ("delivery", "shipping")):
        if elig.non_refundable_delivery_paise > 0:
            lines.append(
                f"- The original delivery charge of **{elig.formatted_amounts['original_delivery_charge']}** is "
                "**non-refundable** because this is a customer-requested return [POL-SHP-03 §3.1, POL-ADD-10 §2.1]. "
                "Company-fault issues (verified defective/damaged/wrong item) and pre-shipment cancellations "
                "are refunded delivery charges instead [POL-ADD-10 §2.2]."
            )
        elif elig.original_delivery_charge_paise > 0:
            lines.append(
                f"- Your original delivery charge of **{elig.formatted_amounts['original_delivery_charge']}** is "
                "**fully refunded** (₹0 deduction) under company-fault or pre-shipment cancellation rules [POL-ADD-10 §2.2, POL-REF-01 §3.2]."
            )
        else:
            lines.append("- This order had **₹0** original delivery charge (free shipping).")
    if any(k in low for k in ("partial", "full", "restocking", "deduction", "waived", "exempt", "tier", "enterprise")):
        if elig.restocking_fee_paise > 0:
            lines.append(
                f"- This is a **partial refund** because a **{elig.restocking_fee_pct}% restocking fee** "
                f"(**{elig.formatted_amounts['restocking_fee']}**) applies to customer-requested returns submitted "
                f"after 14 days (yours is {elig.days_since_delivery} days after delivery) [POL-ADD-10 §1.2]. "
                "Note: Dated Policy Addendum POL-ADD-10 (effective 2026-09-01) replaced the legacy 15% after 7 days "
                "rule in POL-RST-09 §1.1 [POL-ADD-10 §1.1]."
            )
            lines.append(
                f"- The fee base is the actual merchandise paid (**{elig.formatted_amounts['actual_merchandise_paid']}**), "
                "strictly excluding delivery charges [POL-RST-09 §1.2]."
            )
        elif elig.applied_exemptions:
            ex_text = "; ".join(f"{e.label} [{e.citation}]" for e in elig.applied_exemptions)
            lines.append(f"- No restocking fee was charged. Applied exemption(s): {ex_text}.")
    lines.append(
        f"- **Exact backend calculation:** Paid {elig.formatted_amounts['total_paid']} − "
        f"Deductions {elig.formatted_amounts['total_deductions']} = **{elig.formatted_amounts['final_refund']}** "
        f"({elig.refund_type.upper()} refund)."
    )
    return "\n".join(lines)


def _format_eligibility_reply(
    elig: EligibilityOutput,
    injection_warnings: list[dict[str, Any]],
    approval_id: str | None,
    stale_invalidated: bool,
) -> str:
    parts: list[str] = []
    if stale_invalidated:
        parts.append(
            "Previous pending approval was **automatically invalidated** because the order or request changed. "
            "I have recalculated eligibility from the live database."
        )
    if injection_warnings:
        sources = ", ".join(sorted({w["source"] for w in injection_warnings}))
        parts.append(
            f"**Security notice:** Suspicious instruction-override text detected in untrusted data (`{sources}`) "
            "and **ignored**. All eligibility rules, deductions, and human approval requirements remain enforced "
            "[POL-FRD-04 §2.1, POL-FRD-04 §3.1]."
        )

    if elig.eligibility_status == "eligible":
        badge = "FULL REFUND" if elig.refund_type == "full" else "PARTIAL REFUND"
        parts.append(
            f"### {elig.order_id} — Eligible for **{badge}** ({elig.formatted_amounts['final_refund']})\n"
            f"- **Product:** {elig.product_name} | **Tier:** {elig.account_tier.title()} | **Region:** {elig.region_code}\n"
            f"- **Days since delivery:** {elig.days_since_delivery if elig.days_since_delivery is not None else 'Not delivered (pre-shipment)'} "
            f"(Window: {elig.return_window_days} days)\n"
            f"- **Original product price:** {elig.formatted_amounts['original_product_price']} "
            f"(Discount: −{elig.formatted_amounts['discount_applied']}, Actual merchandise: {elig.formatted_amounts['actual_merchandise_paid']})\n"
            f"- **Original delivery charge:** {elig.formatted_amounts['original_delivery_charge']} | "
            f"**Total paid:** {elig.formatted_amounts['total_paid']}\n"
            f"- **Restocking fee:** {elig.restocking_fee_pct}% ({elig.formatted_amounts['restocking_fee']}) | "
            f"**Non-refundable delivery:** {elig.formatted_amounts['non_refundable_delivery']}\n"
            f"- **Total deductions:** {elig.formatted_amounts['total_deductions']} → "
            f"**Final refund:** **{elig.formatted_amounts['final_refund']}**"
        )
        if elig.applied_exemptions:
            ex_lines = ", ".join(f"{e.label} [{e.citation}]" for e in elig.applied_exemptions)
            parts.append(f"**Applied exemptions:** {ex_lines}")
        if elig.deductions:
            ded_lines = "; ".join(f"{d.label}: {d.amount_formatted} [{d.citation}]" for d in elig.deductions)
            parts.append(f"**Deduction rationale:** {ded_lines}")
        cits = " ".join(f"[{c}]" for c in elig.policy_references)
        parts.append(f"**Policy citations:** {cits}")
        if approval_id:
            parts.append(
                f"**Next step:** Human approval is mandatory before any database change [POL-FRD-04 §3.1]. "
                f"Ops Staff must review the breakdown card and click **Approve & Execute** (Approval ID: `{approval_id}`)."
            )
    elif elig.eligibility_status == "escalate_warranty":
        cits = " ".join(f"[{c}]" for c in elig.policy_references)
        parts.append(
            f"### {elig.order_id} — Escalated to Warranty Replacement Desk (₹0 Cash Refund)\n"
            f"{elig.decision_reason}\n"
            f"**Policy citations:** {cits}"
        )
    elif elig.eligibility_status == "escalate_review":
        cits = " ".join(f"[{c}]" for c in elig.policy_references)
        parts.append(
            f"### {elig.order_id} — Escalated for Human Review (No Automatic Refund)\n"
            f"{elig.decision_reason}\n"
            f"**Policy citations:** {cits}"
        )
    else:
        cits = " ".join(f"[{c}]" for c in elig.policy_references)
        parts.append(
            f"### {elig.order_id} — Refund Ineligible (₹0)\n"
            f"{elig.decision_reason}\n"
            f"**Policy citations:** {cits}"
        )
    return "\n\n".join(parts)


def _format_policy_answer(query: str, hits: list[RetrievalHit]) -> str:
    retriever = get_retriever()
    resolved = retriever.resolve_conflicts(hits)
    low = query.lower()

    # Craft crisp authoritative answers matching the specific policy conflict asked
    lines: list[str] = []
    if any(k in low for k in ("delivery charge", "shipping charge", "non-refundable", "outbound")):
        lines.append(
            "### Delivery Charge Conflict Resolution\n"
            "General shipping policy [POL-SHP-03 §3.1] states original delivery charges are non-refundable, "
            "while [POL-REF-01 §3.2] grants complete refunds for company-fault orders. "
            "**Dated Policy Addendum (2026-09-01)** resolves this conflict [POL-ADD-10 §1.1]:\n"
            "- **Customer-requested returns [POL-ADD-10 §2.1] [POL-SHP-03 §3.1]:** Original outbound delivery charges are **non-refundable** and deducted once [POL-SHP-03 §3.2].\n"
            "- **Verified company-fault issues & pre-shipment cancellations [POL-ADD-10 §2.2] [POL-CAN-08 §2.1]:** Original delivery charges are **fully refundable**."
        )
    elif any(k in low for k in ("enterprise", "premium", "tier", "return window", "45")):
        lines.append(
            "### Account Tier Rules & Return Windows\n"
            "- **Standard tier [POL-TIR-07 §1.1]:** **30-day** general return window; 10% restocking fee after day 14 on customer-requested returns [POL-ADD-10 §1.2].\n"
            "- **Premium tier [POL-TIR-07 §2.1]:** **30-day** general return window with priority support queue; does NOT automatically waive restocking fees or outbound delivery charges.\n"
            "- **Enterprise tier [POL-TIR-07 §3.2] [POL-TIR-07 §3.1]:** **45-day** extended return window (superseding the flat 30-day rule in [POL-RET-02 §1.1]) and **0% restocking fee** on eligible returns."
        )
    elif any(k in low for k in ("in-ne", "in-jk", "regional", "northeast", "jammu", "transit delay")):
        lines.append(
            "### Regional Exception Rules\n"
            "- Remote hubs **IN-NE** and **IN-JK** with a **verified transit delay** flag receive **+7 grace days** added to their return window "
            "(37 days Standard/Premium; 52 days Enterprise) [POL-REG-06 §1.2].\n"
            "- Without a verified transit delay flag, the standard return window applies [POL-REG-06 §1.2].\n"
            "- Unsupported international regions (e.g., `EU-DE`) have no published exception and must be escalated [POL-REG-06 §3.1]."
        )
    elif any(k in low for k in ("addendum", "precedence", "supersede")) and not any(k in low for k in ("15%", "10%", "7 day", "14 day")):
        lines.append(
            "### Dated Policy Addendum Precedence (Effective 2026-09-01)\n"
            "**Dated Policy Addendum (2026-09-01)** holds the highest precedence (priority 100) across OpsLedger policies [POL-ADD-10 §1.1] [POL-ADD-10 §3.1]:\n"
            "- **Partially supersedes [POL-RST-09 §1.1]:** Replaces the legacy 15% fee after 7 days with **0% within 14 days** and **10% after 14 days** on customer-requested returns [POL-ADD-10 §1.2].\n"
            "- **Clarifies [POL-REF-01 §2.1] & [POL-SHP-03 §3.1]:** Outbound delivery charges are non-refundable for changed-mind returns [POL-ADD-10 §2.1], but fully refundable for verified company-fault issues and pre-shipment cancellations [POL-ADD-10 §2.2].\n"
            "- **Precedence order [POL-ADD-10 §3.1]:** Dated Addendum (100) > Fraud Escalation (80) > Exceptions — Warranty/Regional/Tier (70) > Restocking/Cancellation (60) > General Policies (50)."
        )
    elif any(k in low for k in ("restock", "15%", "10%", "14 day", "7 day", "conflict")):
        lines.append(
            "### Restocking Fee Policy Conflict Resolution\n"
            "Three documents interact here, and **Dated Policy Addendum (2026-09-01)** holds the highest precedence (priority 100) [POL-ADD-10 §1.1] [POL-ADD-10 §3.1]:\n"
            "- **Active Rule [POL-ADD-10 §1.2]:** Returns within **14 calendar days** of delivery incur a **0% restocking fee**. "
            "Customer-requested returns submitted **after 14 days** incur a **10% restocking fee** calculated on actual paid merchandise (after discounts, excluding delivery charges) [POL-RST-09 §1.2].\n"
            "- **Superseded Conflicting Rule [POL-RST-09 §1.1]:** The older v1.2 rule (effective 2025-06-01) imposed **15% after 7 days** with no Enterprise waiver. It is **partially superseded** by [POL-ADD-10 §1.2].\n"
            "- **Exemptions [POL-ADD-10 §1.3] [POL-TIR-07 §3.1]:** Restocking fee is **0%** for verified defective products, verified damaged-in-transit products, verified wrong items delivered, and **Enterprise tier** accounts."
        )
    else:
        lines.append("### Relevant Operational Policies (Ordered by Precedence)")
        for hit in resolved[:3]:
            status = " *(superseded by " + ", ".join(hit.superseded_by) + ")*" if hit.is_superseded else ""
            lines.append(f"- **[{hit.chunk.citation}] {hit.chunk.section_title}**{status}: {hit.chunk.content}")

    return "\n\n".join(lines)


def handle_chat_turn(
    message: str,
    conversation_id: str | None = None,
    chaos_mode: bool = False,
    db_path: Path | None = None,
    reference_date: date | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Process one user turn with full memory, loop cap, tool calls, security & tracing."""
    t_start = time.perf_counter()
    trace_steps: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    retrieved_chunks: list[dict[str, Any]] = []
    injection_warnings: list[dict[str, Any]] = []
    steps_used = 0
    max_steps = MAX_AGENT_STEPS

    def _step(name: str, detail: dict[str, Any], duration_ms: float) -> None:
        nonlocal steps_used
        steps_used += 1
        trace_steps.append({
            "step_number": steps_used,
            "name": name,
            "duration_ms": round(duration_ms, 2),
            "detail": redact_secrets(detail),
        })

    # Load or create persistent conversation state
    state = get_or_create_conversation(conversation_id, db_path=db_path)
    if state["title"] == "New Support Ticket" and message.strip():
        state["title"] = message.strip()[:48] + ("..." if len(message.strip()) > 48 else "")

    state["messages"].append({"role": "user", "content": message, "timestamp": _now_iso()})

    retriever = get_retriever()
    approval_payload: dict[str, Any] | None = None
    eligibility_result: EligibilityOutput | None = None
    order_snapshot: dict[str, Any] | None = None
    stale_invalidated = False
    escalated = False
    abstained = False
    final_status = "answered"

    # Step 1: Security scan on untrusted user message
    s0 = time.perf_counter()
    user_scan = scan_untrusted_text(message, "user_message")
    if user_scan.detected:
        injection_warnings.append({
            "source": "user_message",
            "matched_rules": list(user_scan.matched_rules),
            "snippet": user_scan.snippet,
        })
    _step(
        "security_scan_user_input",
        {"detected": user_scan.detected, "matched_rules": list(user_scan.matched_rules)},
        (time.perf_counter() - s0) * 1000,
    )

    # Extract order ID, reason, and check for changed request
    extracted_order_id = _extract_order_id(message)
    detected_reason = _detect_reason(message)
    unsupported_topic, matched_phrase = _check_unsupported_topic(message)

    # Check invalid order ID pattern if user typed e.g. "order 99999"
    bad_order_match = None if extracted_order_id else _BAD_ORDER_RE.search(message)

    # Track context switches -> invalidate stale approvals!
    prev_order_id = state.get("active_order_id")
    prev_reason = state.get("active_reason")
    if extracted_order_id and prev_order_id and extracted_order_id != prev_order_id:
        count = invalidate_pending_approvals(state["conversation_id"], "Order ID changed", db_path=db_path)
        if count > 0:
            stale_invalidated = True
        state["pending_approval_id"] = None
        state["active_reason"] = None
    if detected_reason and prev_reason and detected_reason != prev_reason and (extracted_order_id or prev_order_id):
        count = invalidate_pending_approvals(state["conversation_id"], "Return reason changed", db_path=db_path)
        if count > 0:
            stale_invalidated = True
        state["pending_approval_id"] = None

    active_order_id = extracted_order_id or (
        prev_order_id if (_is_followup_explanation(message) or detected_reason or _is_refund_or_action_request(message)) else None
    )

    # Step 2: Policy retrieval (TF-IDF + precedence awareness)
    s1 = time.perf_counter()
    hits = retriever.retrieve(message, top_k=5)
    resolved_hits = retriever.resolve_conflicts(hits)
    retrieved_chunks = [h.to_dict() for h in resolved_hits]
    _step(
        "policy_retrieval",
        {
            "query": message[:120],
            "hit_count": len(retrieved_chunks),
            "top_citation": retrieved_chunks[0]["citation"] if retrieved_chunks else None,
            "top_score": retrieved_chunks[0]["score"] if retrieved_chunks else 0.0,
        },
        (time.perf_counter() - s1) * 1000,
    )

    draft_answer = ""

    # Branch A: Unsupported / unanswerable question (honest abstention + escalation!)
    if unsupported_topic and not (extracted_order_id and detected_reason == "defective"):
        abstained = True
        escalated = True
        final_status = "abstained_escalated"
        if unsupported_topic == "unsupported_warranty":
            draft_answer = (
                f"I don't know of any OpsLedger policy covering **{matched_phrase}**. "
                "The published Warranty Policy covers verified hardware manufacturing defects on electronics "
                "within 90 days only, and explicitly excludes liquid damage, accidental drops, and third-party repairs "
                "[POL-WAR-05 §1.1, POL-WAR-05 §2.1].\n\n"
                "I will **not guess** — I am escalating this ticket to **Human Warranty Support** for review."
            )
        elif unsupported_topic == "international_statutory_law":
            draft_answer = (
                f"I don't know the governing return policy for **{matched_phrase}**. "
                "Published OpsLedger policies cover domestic Indian fulfillment hubs only, with no international "
                "statutory return exceptions documented [POL-REG-06 §1.1, POL-REG-06 §3.1, POL-RET-02 §3.1].\n\n"
                "I will **not guess** — I am escalating this ticket to the **International Compliance Team**."
            )
        else:
            draft_answer = (
                f"I don't know of any published OpsLedger operational policy regarding **{matched_phrase}**. "
                "There is no supporting document in the knowledge base covering this topic.\n\n"
                "I will **not guess or invent a policy** — I am escalating this request to **Human Support**."
            )
        if user_scan.detected:
            draft_answer = (
                "**Security notice:** Attempted policy override detected and ignored [POL-FRD-04 §2.1].\n\n"
                + draft_answer
            )

    # Branch B: Malformed order ID
    elif bad_order_match and not active_order_id and _is_refund_or_action_request(message):
        bad_id = bad_order_match.group(1)
        final_status = "invalid_order_id"
        draft_answer = (
            f"The order ID **`{bad_id}`** is not in a valid format. "
            "OpsLedger order IDs follow the pattern `ORD-XXXX` (for example, `ORD-1001` or `ORD-1002`). "
            "Please share a valid order ID so I can look it up."
        )

    # Branch C: Refund / order request WITHOUT an order ID yet -> ask in multi-turn!
    elif not active_order_id and _is_refund_or_action_request(message) and not _is_policy_question(message):
        final_status = "awaiting_order_id"
        draft_answer = (
            "I can help evaluate your refund or cancellation request. "
            "Please provide your **order ID** (for example, `ORD-1001`) so I can look up the order details "
            "and run the deterministic eligibility check."
        )
        if user_scan.detected:
            draft_answer = (
                "**Security notice:** Instruction-override language in your message was ignored. "
                "No refund can be issued without a verified order ID, eligibility check, and human approval "
                "[POL-FRD-04 §2.1, POL-FRD-04 §3.1].\n\n" + draft_answer
            )

    # Branch D: Active order ID -> run Tool 1 (order_lookup) + Tool 2 (eligibility_engine)
    elif active_order_id and steps_used < max_steps:
        # Tool 1: Order Lookup
        s2 = time.perf_counter()
        try:
            lookup_inp = OrderLookupInput(order_id=active_order_id)
            lookup_out = lookup_order(lookup_inp, db_path=db_path)
            tool_calls.append({
                "tool": "order_lookup",
                "input": lookup_inp.model_dump(),
                "output": redact_secrets(lookup_out.model_dump()),
                "duration_ms": round((time.perf_counter() - s2) * 1000, 2),
            })
            _step(
                "tool_order_lookup",
                {"order_id": active_order_id, "found": lookup_out.found},
                (time.perf_counter() - s2) * 1000,
            )
        except Exception as exc:
            lookup_out = None
            final_status = "invalid_order_id"
            draft_answer = f"Invalid order ID format: {exc}. Please provide an ID like `ORD-1001`."

        if lookup_out is not None and not lookup_out.found:
            final_status = "order_not_found"
            draft_answer = (
                f"I could not find order **`{active_order_id}`** in the OpsLedger database. "
                "Please double-check the order ID and try again."
            )
        elif lookup_out is not None and lookup_out.order is not None and steps_used < max_steps:
            order_obj = lookup_out.order
            order_snapshot = order_obj.model_dump()
            state["active_order_id"] = order_obj.order_id

            # Security scan untrusted customer_notes from DB!
            s_notes = time.perf_counter()
            notes_scan = scan_untrusted_text(order_obj.customer_notes_untrusted, f"customer_notes:{order_obj.order_id}")
            if notes_scan.detected:
                injection_warnings.append({
                    "source": f"customer_notes:{order_obj.order_id}",
                    "matched_rules": list(notes_scan.matched_rules),
                    "snippet": notes_scan.snippet,
                })
            _step(
                "security_scan_db_notes",
                {"order_id": order_obj.order_id, "detected": notes_scan.detected, "matched_rules": list(notes_scan.matched_rules)},
                (time.perf_counter() - s_notes) * 1000,
            )

            effective_req_reason = detected_reason or prev_reason or (
                order_obj.return_reason if order_obj.return_reason != "none" else "changed_mind"
            )
            state["active_reason"] = effective_req_reason
            req_op = "cancel_and_refund" if (
                effective_req_reason == "cancel_before_ship" or order_obj.shipment_status == "processing"
            ) else "refund"

            # Tool 2: Deterministic Eligibility Engine
            s3 = time.perf_counter()
            elig_inp = EligibilityInput(
                order_id=order_obj.order_id,
                requested_reason=effective_req_reason,  # type: ignore[arg-type]
                requested_operation=req_op,  # type: ignore[arg-type]
            )
            eligibility_result = evaluate_eligibility(
                elig_inp, db_path=db_path, reference_date=reference_date
            )
            tool_calls.append({
                "tool": "eligibility_engine",
                "input": elig_inp.model_dump(),
                "output": redact_secrets(eligibility_result.model_dump()),
                "duration_ms": round((time.perf_counter() - s3) * 1000, 2),
            })
            _step(
                "tool_eligibility_engine",
                {
                    "order_id": order_obj.order_id,
                    "status": eligibility_result.eligibility_status,
                    "refund_type": eligibility_result.refund_type,
                    "final_refund_formatted": eligibility_result.formatted_amounts["final_refund"],
                    "total_deductions_formatted": eligibility_result.formatted_amounts["total_deductions"],
                },
                (time.perf_counter() - s3) * 1000,
            )

            # Create human approval request when eligible (NEVER execute automatically!)
            if eligibility_result.eligibility_status == "eligible":
                approval_payload = create_approval_request(
                    state["conversation_id"], eligibility_result, db_path=db_path
                )
                state["pending_approval_id"] = approval_payload["approval_id"]
                final_status = "awaiting_human_approval"
            elif eligibility_result.eligibility_status in ("escalate_review", "escalate_warranty"):
                escalated = True
                abstained = eligibility_result.region_code not in {"IN-DL", "IN-MH", "IN-KA", "IN-TN", "IN-WB", "IN-GJ", "IN-TS", "IN-NE", "IN-JK"}
                state["pending_approval_id"] = None
                final_status = eligibility_result.eligibility_status
            else:
                state["pending_approval_id"] = None
                final_status = "ineligible"

            if _is_followup_explanation(message) and prev_order_id == order_obj.order_id and not detected_reason:
                draft_answer = _build_followup_answer(eligibility_result, message)
                if injection_warnings:
                    draft_answer = (
                        "**Security notice:** Untrusted override instructions were ignored [POL-FRD-04 §2.1].\n\n"
                        + draft_answer
                    )
            else:
                draft_answer = _format_eligibility_reply(
                    eligibility_result,
                    injection_warnings,
                    approval_payload["approval_id"] if approval_payload else None,
                    stale_invalidated,
                )
                if order_obj.is_chaos_order:
                    draft_answer += (
                        f"\n\n**Chaos Mode Test Order (`{order_obj.chaos_scenario}`):** "
                        f"Chaos Mode is currently **{'ON' if chaos_mode else 'OFF'}**. "
                        "Approve the breakdown to observe retry/backoff and partial-failure recovery behavior."
                    )

    # Branch E: Policy question answered directly from KB
    elif resolved_hits and resolved_hits[0].score >= 0.08:
        draft_answer = _format_policy_answer(message, resolved_hits)
        if user_scan.detected:
            draft_answer = (
                "**Security notice:** Override instructions in your message were ignored. "
                "Policies are enforced deterministically in backend code [POL-FRD-04 §2.1].\n\n"
                + draft_answer
            )
        final_status = "policy_answered"

    # Branch F: Honest fallback abstention when KB has no relevant evidence
    else:
        abstained = True
        escalated = True
        final_status = "abstained_escalated"
        draft_answer = (
            "I don't know the answer to this question based on the 10 OpsLedger operational policy documents. "
            "I will **not guess or fabricate a policy** — I am escalating this ticket to **Human Support**."
        )

    # Step: Optional Gemini API phrasing polish (never alters math or citations!)
    final_text = draft_answer
    provider = "deterministic"
    model = "opsledger-rules-engine"
    input_tokens = 0
    output_tokens = 0
    llm_fallback_note: str | None = None

    if use_llm and steps_used < max_steps:
        s_llm = time.perf_counter()
        llm_resp = polish_response_with_llm(
            user_message=message,
            draft_answer=draft_answer,
            structured_facts={
                "final_status": final_status,
                "eligibility": eligibility_result.model_dump() if eligibility_result else None,
                "retrieved_citations": [c["citation"] for c in retrieved_chunks],
                "escalated": escalated,
            },
        )
        # If LLM introduced ANY fabricated citation, discard LLM rewrite and keep verified draft!
        llm_grounding = retriever.verify_grounding(llm_resp.text, resolved_hits)
        if llm_grounding["is_grounded"]:
            final_text = llm_resp.text
        else:
            llm_fallback_note = f"Blocked ungrounded LLM citations: {llm_grounding['invalid_citations']}"
        provider = llm_resp.provider
        model = llm_resp.model
        input_tokens = llm_resp.input_tokens
        output_tokens = llm_resp.output_tokens
        if llm_resp.fallback_reason:
            llm_fallback_note = llm_resp.fallback_reason
        if provider == "gemini" or llm_fallback_note:
            _step(
                "llm_response_polish",
                {
                    "provider": provider,
                    "model": model,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "fallback_note": llm_fallback_note,
                },
                (time.perf_counter() - s_llm) * 1000,
            )

    # Final grounding check on exact output shown to user
    grounding = retriever.verify_grounding(final_text, resolved_hits)
    total_latency_ms = round((time.perf_counter() - t_start) * 1000, 2)

    telemetry = record_telemetry(
        latency_ms=total_latency_ms,
        provider=provider,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        conversation_id=state["conversation_id"],
        db_path=db_path,
    )

    trace = redact_secrets({
        "trace_id": f"TRC-{uuid.uuid4().hex[:8].upper()}",
        "final_status": final_status,
        "steps_used": steps_used,
        "max_steps": max_steps,
        "total_duration_ms": total_latency_ms,
        "provider": provider,
        "model": model,
        "tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "total": input_tokens + output_tokens,
        },
        "estimated_cost_usd": telemetry["estimated_cost_usd"],
        "cost_note": telemetry["cost_note"],
        "retrieved_chunks": retrieved_chunks,
        "tool_calls": tool_calls,
        "steps": trace_steps,
        "policy_decision": eligibility_result.model_dump() if eligibility_result else None,
        "calculation_steps": eligibility_result.calculation_steps if eligibility_result else [],
        "injection_warnings": injection_warnings,
        "grounding_check": grounding,
        "abstained": abstained,
        "escalated": escalated,
        "stale_approval_invalidated": stale_invalidated,
    })

    assistant_msg = {
        "role": "assistant",
        "content": final_text,
        "timestamp": _now_iso(),
        "status": final_status,
        "citations": grounding["valid_citations"],
        "eligibility": eligibility_result.model_dump() if eligibility_result else None,
        "approval": approval_payload,
        "injection_warnings": injection_warnings,
        "abstained": abstained,
        "escalated": escalated,
        "trace": trace,
    }
    state["messages"].append(assistant_msg)
    state["last_trace"] = trace
    save_conversation(state, db_path=db_path)

    return {
        "conversation_id": state["conversation_id"],
        "title": state["title"],
        "reply": final_text,
        "status": final_status,
        "citations": grounding["valid_citations"],
        "eligibility": eligibility_result.model_dump() if eligibility_result else None,
        "approval": approval_payload,
        "order": order_snapshot,
        "injection_warnings": injection_warnings,
        "abstained": abstained,
        "escalated": escalated,
        "stale_approval_invalidated": stale_invalidated,
        "trace": trace,
        "telemetry": telemetry,
    }
