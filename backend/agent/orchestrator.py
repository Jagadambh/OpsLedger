"""Multi-turn OpsLedger Support Agent Orchestrator (V3 — 16-Intent + Withdrawal + Semantic Grounding).

Core principle:
  The AI understands the request. The policies determine eligibility.
  The backend calculates the refund. The human approves the transaction.
  The database ensures the refund happens only once.

Key V3 enhancements:
1. Dedicated REFUND_WITHDRAWAL intent: atomically cancels active pending approvals, removes
   them from the staff queue, updates historical cards, logs audit records, and escalates
   (never reverses) already-executed refunds.
2. Dedicated REFUND_ESTIMATE & CANCELLATION_POLICY intents: estimates and policy explanations
   remain strictly read-only and never ask for an unnecessary order ID or create approvals.
3. Explicit negative instructions ("I do not want a refund for ORD-1005") never create approvals.
4. Evidence-based semantic citation grounding runs on BOTH deterministic and Gemini outputs.
5. Honest abstention + real escalation when retrieval returns no relevant evidence (no
   unrelated policy dumps).
6. Per-ticket telemetry records `fallback_used` and `grounding_failed` truthfully.
"""

from __future__ import annotations

import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from backend.agent.intent import (
    IntentResult,
    classify_intent_deterministic,
    validate_llm_intent_proposal,
)
from backend.agent.llm_client import classify_intent_with_llm, polish_response_with_llm
from backend.agent.state import (
    create_approval_request,
    create_escalation,
    get_or_create_conversation,
    invalidate_pending_approvals,
    save_conversation,
    withdraw_approval_atomic,
)
from backend.config import DEFAULT_SESSION_ID, MAX_AGENT_STEPS
from backend.metrics.tracker import record_telemetry
from backend.policies.retriever import RetrievalHit, get_retriever
from backend.security.guard import redact_secrets, scan_untrusted_text
from backend.tools.eligibility_engine import evaluate_eligibility
from backend.tools.order_lookup import lookup_order
from backend.tools.schemas import (
    EligibilityInput,
    EligibilityOutput,
    OrderDetails,
    OrderLookupInput,
    paise_to_inr_str,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _format_read_only_order_reply(
    order: OrderDetails,
    intent_name: str,
    injection_warnings: list[dict[str, Any]],
    negated_note: str | None = None,
) -> str:
    parts: list[str] = []
    if negated_note:
        parts.append(negated_note)
    if injection_warnings:
        sources = ", ".join(sorted({w["source"] for w in injection_warnings}))
        parts.append(
            f"**Security notice:** Suspicious override text detected in untrusted data (`{sources}`) "
            "and **ignored** [POL-FRD-04 §2.1]."
        )

    heading = {
        "ORDER_STATUS": "Order Status",
        "SHIPMENT_STATUS": "Shipment Status",
        "REFUND_STATUS": "Refund Status",
    }.get(intent_name, "Order Details")

    lines = [
        f"### {order.order_id} — {heading} *(Read-Only — No Action Initiated)*",
        f"- **Product:** {order.product_name} ({order.quantity} × {paise_to_inr_str(order.unit_price_paise)})",
        f"- **Customer Tier / Region:** {order.account_tier.title()} · {order.region_code}",
        f"- **Amount Paid:** {paise_to_inr_str(order.total_paid_paise)} "
        f"(Merchandise: {paise_to_inr_str(order.actual_merchandise_paise)}, "
        f"Discount: −{paise_to_inr_str(order.discount_paise)}, "
        f"Delivery: {paise_to_inr_str(order.delivery_charge_paise)})",
        f"- **Purchase Date:** {order.purchase_date} | **Delivery Date:** {order.delivery_date or 'Not delivered yet'}",
        f"- **Shipment Status:** `{order.shipment_status}`"
        + (f" ({order.carrier}, tracking `{order.tracking_number}`)" if order.tracking_number else ""),
        f"- **Refund Status:** `{order.refund_status}`",
    ]
    if order.existing_refund:
        r = order.existing_refund
        lines.append(
            f"- **Completed Refund:** `{r.refund_id}` — {paise_to_inr_str(r.final_refund_paise)} "
            f"({r.refund_type} refund, {r.created_at[:10]}) [POL-REF-01 §2.2]"
        )
    if order.return_reason != "none":
        lines.append(
            f"- **Recorded Return Reason:** `{order.return_reason}` (verification: `{order.issue_verification_status}`)"
        )
    lines.append(
        "\nNo refund or cancellation request was created. Say **\"request refund for "
        f"{order.order_id}\"** or **\"check eligibility for {order.order_id}\"** if you'd like to proceed."
    )
    parts.append("\n".join(lines))
    return "\n\n".join(parts)


def _build_followup_answer(elig: EligibilityOutput, question: str) -> str:
    low = question.lower()
    lines: list[str] = [f"Here is the exact explanation for **{elig.order_id}** ({elig.product_name}):"]
    if any(k in low for k in ("delivery", "shipping")):
        if elig.non_refundable_delivery_paise > 0:
            lines.append(
                f"- The original delivery charge of **{elig.formatted_amounts['original_delivery_charge']}** is "
                "**non-refundable** because this is a customer-requested return [POL-SHP-03 §3.1] [POL-ADD-10 §2.1]. "
                "Company-fault issues (verified defective/damaged/wrong item) and pre-shipment cancellations "
                "receive refunded delivery charges instead [POL-ADD-10 §2.2]."
            )
        elif elig.original_delivery_charge_paise > 0:
            lines.append(
                f"- The original delivery charge of **{elig.formatted_amounts['original_delivery_charge']}** is "
                "**fully refunded** (₹0 deduction) under company-fault or pre-shipment cancellation rules [POL-ADD-10 §2.2] [POL-REF-01 §3.2]."
            )
        else:
            lines.append("- This order had **₹0** original delivery charge (free shipping).")
    if any(k in low for k in ("partial", "full", "restocking", "deduction", "waived", "exempt", "tier", "enterprise", "calculated")):
        if elig.restocking_fee_paise > 0:
            lines.append(
                f"- This is a **partial refund** because a **{elig.restocking_fee_pct}% restocking fee** "
                f"(**{elig.formatted_amounts['restocking_fee']}**) applies to customer-requested returns submitted "
                f"after 14 days (this order is {elig.days_since_delivery} days after delivery) [POL-ADD-10 §1.2]. "
                "Dated Policy Addendum POL-ADD-10 (effective 2026-09-01) replaced the legacy 15% after 7 days "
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
    *,
    is_read_only_estimate: bool = False,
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
            "[POL-FRD-04 §2.1] [POL-FRD-04 §3.1]."
        )

    if elig.eligibility_status == "eligible":
        badge = "FULL REFUND" if elig.refund_type == "full" else "PARTIAL REFUND"
        mode_tag = " *(Eligibility Estimate — No Approval Created)*" if is_read_only_estimate else ""
        parts.append(
            f"### {elig.order_id} — Eligible for **{badge}** ({elig.formatted_amounts['final_refund']}){mode_tag}\n"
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
        elif is_read_only_estimate:
            parts.append(
                f"This was a **read-only eligibility check** — no approval request was created. "
                f"Say **\"request refund for {elig.order_id}\"** when you want to submit it for Ops Staff approval."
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


def _format_warranty_answer(query: str) -> tuple[str, bool, bool]:
    """Distinguish EXPLICITLY EXCLUDED warranty conditions from undocumented warranty extras.

    Returns (reply_text, abstained, escalated).
    """
    low = query.lower()
    explicitly_excluded_terms = (
        ("accidental drop", "accidental drops"),
        ("dropped", "accidental drops"),
        ("liquid damage", "liquid/water damage"),
        ("water damage", "liquid/water damage"),
        ("cracked screen", "customer-caused cracked screens"),
        ("software rooting", "software rooting"),
        ("third-party repair", "unauthorized third-party repairs"),
        ("cosmetic wear", "normal cosmetic wear"),
    )
    found_excluded = list(dict.fromkeys(label for kw, label in explicitly_excluded_terms if kw in low))

    if found_excluded:
        items = " and ".join(found_excluded)
        return (
            f"### Warranty Coverage — Explicitly **Excluded**\n"
            f"**No** — the OpsLedger Warranty Policy **explicitly excludes {items}** [POL-WAR-05 §2.1].\n\n"
            "- **What is covered [POL-WAR-05 §1.1] [POL-WAR-05 §1.2]:** Eligible electronics carry a **90-day** "
            "limited warranty covering verified hardware manufacturing defects under normal indoor use "
            "(such as dead sensors, factory battery failures, or non-functional ports).\n"
            "- **What is excluded [POL-WAR-05 §2.1]:** Liquid or water damage, accidental drops, cracked screens "
            "from customer handling, normal cosmetic wear, software rooting, and unauthorized third-party repairs.",
            False,
            False,
        )

    if any(
        k in low
        for k in (
            "extended warranty", "multi-year", "applecare", "international warranty",
            "lifetime warranty", "lifetime accidental", "transfer my warranty", "transfer warranty",
            "transferable", "to a friend", "second owner",
        )
    ):
        return (
            "I don't know of any OpsLedger policy covering extended multi-year care plans, lifetime accidental "
            "damage protection, warranty transfers, or international warranty coverage [POL-WAR-05 §2.1]. "
            "The published Warranty Policy covers 90-day electronics manufacturing defects only [POL-WAR-05 §1.1].\n\n"
            "I will **not guess** — I have created an escalation ticket for **Human Warranty Support**.",
            True,
            True,
        )

    return (
        "### Electronics Warranty Policy\n"
        "- **Window & Scope [POL-WAR-05 §1.1]:** Eligible electronics carry a **90-day** limited manufacturer defect warranty "
        "from the verified delivery date. Past the general return window (30 days Standard/Premium, 45 days Enterprise), "
        "verified manufacturing defects escalate to the Warranty Replacement Desk rather than an automatic cash refund.\n"
        "- **Covered [POL-WAR-05 §1.2]:** Verified hardware manufacturing defects under normal indoor use.\n"
        "- **Excluded [POL-WAR-05 §2.1]:** Liquid/water damage, accidental drops, cracked screens from handling, "
        "cosmetic wear, software rooting, and unauthorized third-party repairs.",
        False,
        False,
    )


def _format_cancellation_policy_answer() -> str:
    return (
        "### Order Cancellation Policy\n"
        "- **Pre-shipment cancellation [POL-CAN-08 §1.1] [POL-CAN-08 §2.1]:** Orders still in `processing` "
        "(before carrier dispatch) may be cancelled for a **full 100% refund**, including original outbound "
        "delivery charges, with **0% restocking fee** [POL-ADD-10 §2.2].\n"
        "- **Post-shipment / in-transit orders [POL-CAN-08 §2.2]:** Once handed to a carrier (`shipped` or "
        "`in_transit`), orders **cannot be cancelled** mid-transit and must follow the standard return workflow "
        "after delivery.\n"
        "- **Human approval & withdrawal [POL-FRD-04 §3.1]:** Executing a cancellation or refund requires Ops Staff "
        "approval. If you change your mind about a *pending refund request*, simply say **\"withdraw my refund request\"** "
        "and it will be cancelled immediately before execution."
    )


def _format_policy_answer(query: str, hits: list[RetrievalHit]) -> str:
    retriever = get_retriever()
    resolved = retriever.resolve_conflicts(hits)
    low = query.lower()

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


def _is_explicit_international_or_undocumented(low: str) -> tuple[bool, str]:
    """Detect clearly undocumented/out-of-domain domains even if one generic word matched."""
    checks = (
        ("international_compliance", ("eu ", "european union", "gdpr", "uk consumer", "germany", "california", "statutory withdrawal", "customs duty")),
        ("out_of_domain", ("moon", "mars", "jupiter", "saturn", "outer space", "planet", "weather", "stock price", "cricket", "football", "recipe")),
        ("undocumented_policy", ("price-match", "price match", "loyalty point", "reward point", "cryptocurrency", "crypto", "bitcoin", "nft", "gift card", "employee discount", "franchise", "pet insurance", "drone delivery", "carbon offset")),
    )
    for category, terms in checks:
        for t in terms:
            if t in low:
                return True, category
    return False, ""


def handle_chat_turn(
    message: str,
    conversation_id: str | None = None,
    chaos_mode: bool = False,
    db_path: Path | None = None,
    reference_date: date | None = None,
    use_llm: bool = True,
    session_id: str = DEFAULT_SESSION_ID,
) -> dict[str, Any]:
    """Process one user turn with intent-first routing, session isolation, grounding & tracing."""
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

    # Load or create session-isolated conversation state
    state = get_or_create_conversation(conversation_id, db_path=db_path, session_id=session_id)
    if state["title"] == "New Support Ticket" and message.strip():
        state["title"] = message.strip()[:48] + ("..." if len(message.strip()) > 48 else "")

    state["messages"].append({"role": "user", "content": message, "timestamp": _now_iso()})
    retriever = get_retriever()

    approval_payload: dict[str, Any] | None = None
    escalation_record: dict[str, Any] | None = None
    eligibility_result: EligibilityOutput | None = None
    order_snapshot: dict[str, Any] | None = None
    stale_invalidated = False
    escalated = False
    abstained = False
    require_citations = False
    final_status = "answered"

    # Track LLM usage across intent + explanation calls
    llm_provider_used = "deterministic"
    llm_model_used = "opsledger-rules-engine"
    total_in_tok = 0
    total_out_tok = 0
    verified_live_llm = False
    llm_fallback_note: str | None = None
    fallback_used = False
    grounding_failed_flag = False
    withdrawal_result: dict[str, Any] | None = None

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

    # Step 2: Structured Intent Classification (deterministic + optional validated Gemini proposal)
    s_int = time.perf_counter()
    det_intent = classify_intent_deterministic(
        message,
        active_order_id=state.get("active_order_id"),
        awaiting_field=state.get("awaiting_field"),
        active_intent=state.get("active_intent"),
        has_pending_approval=bool(state.get("pending_approval_id")),
    )
    intent_res: IntentResult = det_intent
    if use_llm:
        llm_int = classify_intent_with_llm(
            message,
            context={
                "active_order_id": state.get("active_order_id"),
                "active_intent": state.get("active_intent"),
                "awaiting_field": state.get("awaiting_field"),
                "has_pending_approval": bool(state.get("pending_approval_id")),
            },
        )
        total_in_tok += llm_int.input_tokens
        total_out_tok += llm_int.output_tokens
        if llm_int.verified_live_llm and llm_int.intent_proposal is not None:
            intent_res = validate_llm_intent_proposal(llm_int.intent_proposal, det_intent)
            llm_provider_used = llm_int.provider
            llm_model_used = llm_int.model
            verified_live_llm = True
        elif llm_int.fallback_reason:
            llm_fallback_note = llm_int.fallback_reason
            fallback_used = True
    _step(
        "intent_classification",
        {
            "intent": intent_res.intent,
            "confidence": intent_res.confidence,
            "read_only": intent_res.read_only,
            "order_id": intent_res.order_id,
            "negated_cancel": intent_res.negated_cancel,
            "negated_refund": intent_res.negated_refund,
            "selected_tools": intent_res.selected_tools,
            "source": intent_res.classifier_source,
        },
        (time.perf_counter() - s_int) * 1000,
    )

    # Handle stale approval invalidation when customer changes order or switches intent/reason
    prev_order_id = state.get("active_order_id")
    prev_reason = state.get("active_reason")
    if intent_res.order_id and prev_order_id and intent_res.order_id != prev_order_id and intent_res.intent in ("REFUND_REQUEST", "CANCELLATION_REQUEST", "CHANGE_REQUEST"):
        count = invalidate_pending_approvals(state["conversation_id"], "Order ID changed", db_path=db_path, session_id=session_id)
        if count > 0:
            stale_invalidated = True
        state["pending_approval_id"] = None
        state["active_reason"] = None
    if intent_res.requested_reason and prev_reason and intent_res.requested_reason != prev_reason and not intent_res.read_only:
        count = invalidate_pending_approvals(state["conversation_id"], "Return reason changed", db_path=db_path, session_id=session_id)
        if count > 0:
            stale_invalidated = True
        state["pending_approval_id"] = None

    # Step 3: Policy Retrieval with relevance + coverage validation
    norm_low = intent_res.normalized_message.lower()
    is_undoc, undoc_cat = _is_explicit_international_or_undocumented(norm_low)

    s1 = time.perf_counter()
    if intent_res.intent in (
        "GENERAL_CONVERSATION", "ORDER_LOOKUP", "ORDER_STATUS",
        "SHIPMENT_STATUS", "REFUND_STATUS", "REFUND_WITHDRAWAL",
    ):
        hits: list[RetrievalHit] = []
    elif is_undoc and undoc_cat == "out_of_domain":
        hits = []
    else:
        hits = retriever.retrieve(intent_res.normalized_message, top_k=5)
    resolved_hits = retriever.resolve_conflicts(hits)
    retrieved_chunks = [h.to_dict() for h in resolved_hits]
    _step(
        "policy_retrieval",
        {
            "hit_count": len(retrieved_chunks),
            "top_citation": retrieved_chunks[0]["citation"] if retrieved_chunks else None,
            "top_score": retrieved_chunks[0]["score"] if retrieved_chunks else 0.0,
            "top_coverage": retrieved_chunks[0]["term_coverage"] if retrieved_chunks else 0.0,
        },
        (time.perf_counter() - s1) * 1000,
    )

    draft_answer = ""

    # --- INTENT ROUTING ---

    # 1. Greeting / small talk
    if intent_res.intent == "GENERAL_CONVERSATION":
        final_status = "answered"
        draft_answer = (
            "Hello! I'm **OpsLedger**. I can look up order/shipment/refund status, explain our 10 operational "
            "policies (with inline citations), estimate refund amounts (read-only), submit refund/cancellation "
            "requests for Ops Staff approval, or withdraw a pending refund request. How can I help?"
        )

    # 1b. Explicit REFUND_WITHDRAWAL (CRITICAL: cancels active pending approval immediately!)
    elif intent_res.intent == "REFUND_WITHDRAWAL":
        state["awaiting_field"] = None
        w_res = withdraw_approval_atomic(
            session_id=session_id,
            conversation_id=state["conversation_id"],
            order_id=intent_res.order_id,
            reason=message[:240],
            db_path=db_path,
        )
        withdrawal_result = w_res
        outcome = w_res["outcome"]
        if outcome == "withdrawn":
            state["pending_approval_id"] = None
            state["active_intent"] = "REFUND_WITHDRAWAL"
            final_status = "refund_withdrawn"
            draft_answer = w_res["message"]
        elif outcome == "already_executed":
            # Pure negative phrasing without an active pending request (e.g. "I do not want a refund for ORD-1005")
            is_explicit_withdraw = any(
                k in norm_low
                for k in ("withdraw", "cancel my refund", "cancel the refund", "stop the refund", "retract", "actually", "changed my mind")
            )
            if is_explicit_withdraw:
                escalated = True
                final_status = "already_executed_escalated"
                escalation_record = create_escalation(
                    session_id,
                    "withdrawal_after_execution",
                    f"Customer requested withdrawal after refund already executed on {w_res['order_id']} ({w_res.get('refund_id')}).",
                    conversation_id=state["conversation_id"],
                    order_id=w_res["order_id"],
                    policy_references=["POL-REF-01 §2.2"],
                    db_path=db_path,
                )
                draft_answer = (
                    w_res["message"]
                    + f"\n\nEscalation created: `{escalation_record['escalation_id']}`."
                )
            else:
                final_status = "negative_acknowledged"
                draft_answer = (
                    f"Understood — no new refund request was initiated"
                    + (f" for **{intent_res.order_id}**" if intent_res.order_id else "")
                    + ". Your order and refund ledger remain unchanged."
                )
        elif outcome == "already_inactive":
            state["pending_approval_id"] = None
            final_status = "refund_already_inactive"
            draft_answer = w_res["message"]
        elif outcome == "multiple_matches":
            final_status = "needs_clarification"
            draft_answer = w_res["message"]
        else:
            state["pending_approval_id"] = None
            final_status = "negative_acknowledged"
            if intent_res.order_id:
                draft_answer = (
                    f"Understood — I will **not** initiate a refund for **{intent_res.order_id}**. "
                    "No active pending refund request exists, and your order and ledger remain unchanged."
                )
            else:
                draft_answer = (
                    "Understood — no active pending refund request was found to withdraw. "
                    "No refund will be initiated, and your order and ledger remain unchanged."
                )
        _step(
            "refund_withdrawal",
            {"outcome": outcome, "approval_id": w_res.get("approval_id"), "order_id": w_res.get("order_id")},
            0.0,
        )

    # 1c. CANCELLATION_POLICY (NEVER ask for an order ID!)
    elif intent_res.intent == "CANCELLATION_POLICY":
        require_citations = True
        final_status = "policy_answered"
        draft_answer = _format_cancellation_policy_answer()
        # Ensure grounding hits include cited cancellation policy chunks even if phrasing was brief
        extra_cits = ["POL-CAN-08 §1.1", "POL-CAN-08 §2.1", "POL-CAN-08 §2.2", "POL-ADD-10 §2.2", "POL-FRD-04 §3.1"]
        seen_cits = {h.chunk.citation for h in resolved_hits}
        for cit in extra_cits:
            if cit not in seen_cits:
                ch = retriever.get_chunk(cit)
                if ch:
                    resolved_hits.append(RetrievalHit(chunk=ch, score=0.5, term_coverage=1.0, is_superseded=False, superseded_by=()))
                    retrieved_chunks.append(resolved_hits[-1].to_dict())

    # 2. Ambiguous request needing clarification (NO approval created!)
    elif intent_res.needs_clarification and intent_res.clarification_prompt:
        final_status = "needs_clarification"
        if intent_res.order_id:
            state["active_order_id"] = intent_res.order_id
        draft_answer = intent_res.clarification_prompt

    # 3. Warranty questions (explicitly excluded vs undocumented extras!)
    elif intent_res.intent == "WARRANTY_QUESTION" and not intent_res.order_id:
        draft_answer, abstained, escalated = _format_warranty_answer(intent_res.normalized_message)
        require_citations = True
        if abstained and escalated:
            final_status = "abstained_escalated"
            escalation_record = create_escalation(
                session_id, "warranty_unsupported", draft_answer[:280],
                conversation_id=state["conversation_id"],
                policy_references=["POL-WAR-05 §1.1", "POL-WAR-05 §2.1"],
                db_path=db_path,
            )
        else:
            final_status = "policy_answered"

    # 4. Out-of-domain / undocumented policy question (honest abstention + REAL escalation record!)
    elif is_undoc and not intent_res.order_id:
        abstained = True
        escalated = True
        final_status = "abstained_escalated"
        if undoc_cat == "international_compliance":
            draft_answer = (
                "I don't know the governing return policy for that international region or statutory directive. "
                "Published OpsLedger policies cover domestic Indian fulfillment hubs only [POL-REG-06 §1.1] "
                "[POL-REG-06 §3.1].\n\nI will **not guess** — I have escalated this ticket to the "
                "**International Compliance Team**."
            )
            esc_refs = ["POL-REG-06 §1.1", "POL-REG-06 §3.1"]
        else:
            draft_answer = (
                "I don't know of any documented OpsLedger policy covering this request. "
                "No relevant policy section exists in the knowledge base.\n\n"
                "I will **not guess or cite unrelated policies** — I have escalated this ticket to **Human Support**."
            )
            esc_refs = []
        escalation_record = create_escalation(
            session_id, undoc_cat, message[:280],
            conversation_id=state["conversation_id"],
            policy_references=esc_refs,
            db_path=db_path,
        )
        if user_scan.detected:
            draft_answer = "**Security notice:** Attempted policy override detected and ignored [POL-FRD-04 §2.1].\n\n" + draft_answer

    # 5. Malformed order ID
    elif intent_res.invalid_order_id and not intent_res.order_id:
        final_status = "invalid_order_id"
        draft_answer = (
            f"The order ID **`{intent_res.invalid_order_id}`** is not in a valid format. "
            "OpsLedger order IDs follow the pattern `ORD-XXXX` (for example, `ORD-1001` or `ORD-1002`). "
            "Please share a valid order ID so I can look it up."
        )

    # 6. Missing order ID for an order/refund/cancel request -> multi-turn prompt!
    elif not intent_res.order_id and intent_res.intent in (
        "REFUND_REQUEST", "CANCELLATION_REQUEST", "REFUND_ELIGIBILITY_CHECK",
        "REFUND_ESTIMATE", "ORDER_LOOKUP", "ORDER_STATUS", "SHIPMENT_STATUS", "REFUND_STATUS",
    ):
        final_status = "awaiting_order_id"
        state["awaiting_field"] = "order_id"
        state["active_intent"] = intent_res.intent
        draft_answer = (
            "I can help with that. Please provide your **order ID** (for example, `ORD-1001`) "
            "so I can look up the order details safely."
        )
        if user_scan.detected:
            draft_answer = (
                "**Security notice:** Instruction-override language in your message was ignored. "
                "No refund can be issued without a verified order ID, eligibility check, and human approval "
                "[POL-FRD-04 §2.1] [POL-FRD-04 §3.1].\n\n" + draft_answer
            )

    # 7. Order ID present -> Tool 1 (order_lookup), then conditional Tool 2 (eligibility_engine)
    elif intent_res.order_id and steps_used < max_steps:
        state["awaiting_field"] = None
        state["active_intent"] = intent_res.intent

        # Tool 1: Order Lookup (ALWAYS session-isolated)
        s2 = time.perf_counter()
        try:
            lookup_inp = OrderLookupInput(order_id=intent_res.order_id)
            lookup_out = lookup_order(lookup_inp, db_path=db_path, session_id=session_id)
            tool_calls.append({
                "tool": "order_lookup",
                "input": lookup_inp.model_dump(),
                "output": redact_secrets(lookup_out.model_dump()),
                "duration_ms": round((time.perf_counter() - s2) * 1000, 2),
            })
            _step("tool_order_lookup", {"order_id": intent_res.order_id, "found": lookup_out.found}, (time.perf_counter() - s2) * 1000)
        except Exception as exc:
            lookup_out = None
            final_status = "invalid_order_id"
            draft_answer = f"Invalid order ID format: {exc}. Please provide an ID like `ORD-1001`."

        if lookup_out is not None and not lookup_out.found:
            final_status = "order_not_found"
            draft_answer = (
                f"I could not find order **`{intent_res.order_id}`** in your session's OpsLedger database. "
                "Please double-check the order ID and try again."
            )
        elif lookup_out is not None and lookup_out.order is not None and steps_used < max_steps:
            order_obj = lookup_out.order
            order_snapshot = order_obj.model_dump()
            state["active_order_id"] = order_obj.order_id

            # Scan untrusted customer_notes from DB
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

            # BRANCH 7a: STRICTLY READ-ONLY order/shipment/refund status & negative instructions!
            if intent_res.intent in ("ORDER_LOOKUP", "ORDER_STATUS", "SHIPMENT_STATUS", "REFUND_STATUS"):
                neg_note = None
                if intent_res.negated_cancel or intent_res.negated_refund:
                    neg_note = "Understood — I am **not** initiating any cancellation or refund. Here are the current read-only details:"
                final_status = "read_only_info"
                draft_answer = _format_read_only_order_reply(order_obj, intent_res.intent, injection_warnings, neg_note)

            # BRANCH 7b: Eligibility evaluation (read-only estimate OR mutating refund/cancel request OR explanation!)
            else:
                effective_req_reason = intent_res.requested_reason or (
                    state.get("active_reason") if intent_res.intent == "REFUND_EXPLANATION" else None
                ) or (order_obj.return_reason if order_obj.return_reason != "none" else "changed_mind")
                state["active_reason"] = effective_req_reason

                req_op = "cancel_and_refund" if (
                    intent_res.intent == "CANCELLATION_REQUEST"
                    or effective_req_reason == "cancel_before_ship"
                    or (intent_res.intent == "CHANGE_REQUEST" and intent_res.requested_operation == "cancel_and_refund")
                    or order_obj.shipment_status == "processing"
                ) else "refund"

                s3 = time.perf_counter()
                elig_inp = EligibilityInput(
                    order_id=order_obj.order_id,
                    requested_reason=effective_req_reason,  # type: ignore[arg-type]
                    requested_operation=req_op,  # type: ignore[arg-type]
                )
                eligibility_result = evaluate_eligibility(
                    elig_inp, db_path=db_path, reference_date=reference_date, session_id=session_id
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
                    },
                    (time.perf_counter() - s3) * 1000,
                )
                require_citations = True

                # Explanations, estimates & read-only eligibility checks MUST NEVER create approval requests!
                if intent_res.intent == "REFUND_EXPLANATION":
                    final_status = "explanation"
                    draft_answer = _build_followup_answer(eligibility_result, intent_res.normalized_message)
                    if injection_warnings:
                        draft_answer = "**Security notice:** Untrusted override instructions were ignored [POL-FRD-04 §2.1].\n\n" + draft_answer

                elif intent_res.intent == "REFUND_ESTIMATE":
                    final_status = (
                        "estimate_read_only" if eligibility_result.eligibility_status == "eligible"
                        else eligibility_result.eligibility_status
                    )
                    if eligibility_result.eligibility_status in ("escalate_review", "escalate_warranty"):
                        escalated = True
                        abstained = is_undoc or eligibility_result.region_code not in {"IN-DL", "IN-MH", "IN-KA", "IN-TN", "IN-WB", "IN-GJ", "IN-TS", "IN-NE", "IN-JK"}
                        escalation_record = create_escalation(
                            session_id,
                            eligibility_result.eligibility_status,
                            eligibility_result.decision_reason[:280],
                            conversation_id=state["conversation_id"],
                            order_id=order_obj.order_id,
                            policy_references=eligibility_result.policy_references,
                            db_path=db_path,
                        )
                    draft_answer = _format_eligibility_reply(
                        eligibility_result, injection_warnings, None, stale_invalidated,
                        is_read_only_estimate=True,
                    )

                elif intent_res.intent == "REFUND_ELIGIBILITY_CHECK":
                    final_status = (
                        "eligibility_checked" if eligibility_result.eligibility_status == "eligible"
                        else eligibility_result.eligibility_status
                    )
                    if eligibility_result.eligibility_status in ("escalate_review", "escalate_warranty"):
                        escalated = True
                        abstained = is_undoc or eligibility_result.region_code not in {"IN-DL", "IN-MH", "IN-KA", "IN-TN", "IN-WB", "IN-GJ", "IN-TS", "IN-NE", "IN-JK"}
                        escalation_record = create_escalation(
                            session_id,
                            eligibility_result.eligibility_status,
                            eligibility_result.decision_reason[:280],
                            conversation_id=state["conversation_id"],
                            order_id=order_obj.order_id,
                            policy_references=eligibility_result.policy_references,
                            db_path=db_path,
                        )
                    draft_answer = _format_eligibility_reply(
                        eligibility_result, injection_warnings, None, stale_invalidated,
                        is_read_only_estimate=True,
                    )

                else:
                    # Explicit REFUND_REQUEST / CANCELLATION_REQUEST / CHANGE_REQUEST
                    if eligibility_result.eligibility_status == "eligible":
                        approval_payload = create_approval_request(
                            state["conversation_id"], eligibility_result,
                            db_path=db_path, session_id=session_id,
                        )
                        state["pending_approval_id"] = approval_payload["approval_id"]
                        final_status = "awaiting_human_approval"
                    elif eligibility_result.eligibility_status in ("escalate_review", "escalate_warranty"):
                        escalated = True
                        abstained = eligibility_result.region_code not in {"IN-DL", "IN-MH", "IN-KA", "IN-TN", "IN-WB", "IN-GJ", "IN-TS", "IN-NE", "IN-JK"}
                        state["pending_approval_id"] = None
                        final_status = eligibility_result.eligibility_status
                        escalation_record = create_escalation(
                            session_id,
                            eligibility_result.eligibility_status,
                            eligibility_result.decision_reason[:280],
                            conversation_id=state["conversation_id"],
                            order_id=order_obj.order_id,
                            policy_references=eligibility_result.policy_references,
                            db_path=db_path,
                        )
                    else:
                        state["pending_approval_id"] = None
                        final_status = "ineligible"

                    draft_answer = _format_eligibility_reply(
                        eligibility_result,
                        injection_warnings,
                        approval_payload["approval_id"] if approval_payload else None,
                        stale_invalidated,
                        is_read_only_estimate=False,
                    )
                    if order_obj.is_chaos_order:
                        draft_answer += (
                            f"\n\n**Chaos Mode Test Order (`{order_obj.chaos_scenario}`):** "
                            f"Chaos Mode is currently **{'ON' if chaos_mode else 'OFF'}**. "
                            "Approve the breakdown to observe retry/backoff and partial-failure recovery behavior."
                        )

    # 8. Policy question with strong evidence hits
    elif intent_res.intent == "POLICY_QUESTION" and resolved_hits:
        require_citations = True
        draft_answer = _format_policy_answer(intent_res.normalized_message, resolved_hits)
        if user_scan.detected:
            draft_answer = (
                "**Security notice:** Override instructions in your message were ignored. "
                "Policies are enforced deterministically in backend code [POL-FRD-04 §2.1].\n\n"
                + draft_answer
            )
        final_status = "policy_answered"

    # 9. Honest abstention + real escalation when evidence is insufficient / out-of-domain
    else:
        abstained = True
        escalated = True
        final_status = "abstained_escalated"
        draft_answer = (
            "I don't know the answer to this question based on the 10 OpsLedger operational policy documents. "
            "No relevant policy evidence was found.\n\n"
            "I will **not guess or fabricate a policy** — I have escalated this ticket to **Human Support**."
        )
        escalation_record = create_escalation(
            session_id, "undocumented_question", message[:280],
            conversation_id=state["conversation_id"],
            db_path=db_path,
        )

    # Authoritative facts for grounding verifier & optional Gemini rewrite
    auth_facts = {
        "final_status": final_status,
        "intent": intent_res.intent,
        "eligibility": eligibility_result.model_dump() if eligibility_result else None,
        "order": order_snapshot,
        "retrieved_citations": [c["citation"] for c in retrieved_chunks],
        "escalated": escalated,
    }

    # Verify deterministic draft BEFORE optional LLM rewrite
    draft_grounding = retriever.verify_grounding(
        draft_answer, resolved_hits,
        require_citations=require_citations,
        authoritative_facts=auth_facts,
    )
    if not draft_grounding["is_grounded"] and require_citations:
        grounding_failed_flag = True
        abstained = True
        escalated = True
        final_status = "abstained_escalated"
        draft_answer = (
            "I could not verify all policy claims against the active operational documents, "
            "so I am **abstaining** rather than giving an unverified answer.\n\n"
            "I have escalated this ticket to **Human Support**."
        )
        escalation_record = create_escalation(
            session_id,
            "grounding_verification_failed",
            f"Blocked draft reply ({draft_grounding['status']}): {'; '.join(draft_grounding['issues'][:2])}",
            conversation_id=state["conversation_id"],
            order_id=state.get("active_order_id"),
            db_path=db_path,
        )

    # Optional Gemini phrasing polish (STRICTLY verified by evidence-based grounding check!)
    final_text = draft_answer
    if use_llm and steps_used < max_steps and final_status != "abstained_escalated":
        s_llm = time.perf_counter()
        llm_resp = polish_response_with_llm(
            user_message=message,
            draft_answer=draft_answer,
            structured_facts=auth_facts,
        )
        total_in_tok += llm_resp.input_tokens
        total_out_tok += llm_resp.output_tokens
        if llm_resp.verified_live_llm:
            llm_ground = retriever.verify_grounding(
                llm_resp.text, resolved_hits,
                require_citations=require_citations,
                authoritative_facts=auth_facts,
            )
            if llm_ground["is_grounded"]:
                final_text = llm_resp.text
                llm_provider_used = llm_resp.provider
                llm_model_used = llm_resp.model
                verified_live_llm = True
            else:
                grounding_failed_flag = True
                fallback_used = True
                llm_fallback_note = (
                    f"Blocked ungrounded Gemini output ({llm_ground['status']}): "
                    f"{'; '.join(llm_ground['issues'][:2])}"
                )
        elif llm_resp.fallback_reason:
            fallback_used = True
            llm_fallback_note = llm_resp.fallback_reason

        if llm_resp.verified_live_llm or llm_fallback_note:
            _step(
                "llm_response_polish",
                {
                    "verified_live_llm": llm_resp.verified_live_llm,
                    "provider": llm_provider_used,
                    "model": llm_model_used,
                    "fallback_note": llm_fallback_note,
                },
                (time.perf_counter() - s_llm) * 1000,
            )

    # Final evidence-based grounding check on exact output returned to user
    grounding = retriever.verify_grounding(
        final_text, resolved_hits,
        require_citations=require_citations,
        authoritative_facts=auth_facts,
    )
    if not grounding["is_grounded"]:
        grounding_failed_flag = True
    total_latency_ms = round((time.perf_counter() - t_start) * 1000, 2)

    telemetry = record_telemetry(
        latency_ms=total_latency_ms,
        provider=llm_provider_used,
        model=llm_model_used,
        input_tokens=total_in_tok,
        output_tokens=total_out_tok,
        conversation_id=state["conversation_id"],
        session_id=session_id,
        event_kind="withdrawal" if intent_res.intent == "REFUND_WITHDRAWAL" else "chat",
        fallback_used=fallback_used,
        grounding_failed=grounding_failed_flag,
        db_path=db_path,
    )

    trace = redact_secrets({
        "trace_id": f"TRC-{uuid.uuid4().hex[:8].upper()}",
        "session_id_suffix": session_id[-6:],
        "original_message": message[:500],
        "final_status": final_status,
        "intent": intent_res.model_dump(),
        "classification_confidence": intent_res.confidence,
        "selected_tools": intent_res.selected_tools,
        "steps_used": steps_used,
        "max_steps": max_steps,
        "total_duration_ms": total_latency_ms,
        "event_kind": "chat",
        "provider": llm_provider_used,
        "model": llm_model_used,
        "verified_live_llm": verified_live_llm,
        "fallback_note": llm_fallback_note,
        "tokens": {
            "input": total_in_tok,
            "output": total_out_tok,
            "total": total_in_tok + total_out_tok,
        },
        "estimated_cost_usd": telemetry["estimated_cost_usd"],
        "cost_note": telemetry["cost_note"],
        "retrieved_chunks": retrieved_chunks,
        "tool_calls": tool_calls,
        "steps": trace_steps,
        "policy_decision": eligibility_result.model_dump() if eligibility_result else None,
        "calculation_steps": eligibility_result.calculation_steps if eligibility_result else [],
        "approval_status": approval_payload["status"] if approval_payload else (withdrawal_result.get("status") if withdrawal_result else None),
        "withdrawal": withdrawal_result,
        "escalation": escalation_record,
        "escalation_reason": escalation_record["category"] if escalation_record else None,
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
        "intent": intent_res.intent,
        "read_only": intent_res.read_only,
        "citations": grounding["valid_citations"],
        "grounding_status": grounding["status"],
        "eligibility": eligibility_result.model_dump() if eligibility_result else None,
        "approval": approval_payload,
        "escalation": escalation_record,
        "injection_warnings": injection_warnings,
        "abstained": abstained,
        "escalated": escalated,
        "provider": llm_provider_used,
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
        "intent": intent_res.intent,
        "read_only": intent_res.read_only,
        "citations": grounding["valid_citations"],
        "grounding_check": grounding,
        "eligibility": eligibility_result.model_dump() if eligibility_result else None,
        "approval": approval_payload,
        "withdrawal": withdrawal_result,
        "escalation": escalation_record,
        "order": order_snapshot,
        "injection_warnings": injection_warnings,
        "abstained": abstained,
        "escalated": escalated,
        "stale_approval_invalidated": stale_invalidated,
        "fallback_used": fallback_used,
        "grounding_failed": grounding_failed_flag,
        "provider": llm_provider_used,
        "verified_live_llm": verified_live_llm,
        "trace": trace,
        "telemetry": telemetry,
    }
