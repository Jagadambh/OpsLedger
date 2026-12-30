"""Structured 16-Intent Classifier for OpsLedger V3 (Pydantic-validated).

Fixes every V3 audit reproduction:
- REFUND_WITHDRAWAL: "Actually, do not refund it", "Cancel my refund request",
  "Keep my order", "Withdraw my request", "Stop the refund process", "Forget the refund",
  "Leave it as it is", "I want to keep the product", "Please don't proceed", etc.
- Negative refund instruction without active approval: "I do not want a refund for ORD-1005."
  -> strictly read-only, ZERO approval created.
- REFUND_ESTIMATE: "How much would you refund me for ORD-1004?",
  "I only want to know the refund amount for ORD-1002." -> estimate ONLY, NO approval.
- CANCELLATION_POLICY: "What is your cancellation policy?" -> retrieves POL-CAN-08,
  NEVER asks for an order ID.
- Intent override while awaiting order ID: Turn 1 "I want a refund." -> Turn 2
  "What is the status of ORD-1002?" -> ORDER_STATUS (read-only, NO approval).
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.config import PERMITTED_TOOLS
from backend.policies.retriever import normalize_query

IntentType = Literal[
    "ORDER_LOOKUP",
    "ORDER_STATUS",
    "SHIPMENT_STATUS",
    "REFUND_REQUEST",
    "REFUND_STATUS",
    "REFUND_ESTIMATE",
    "REFUND_ELIGIBILITY_CHECK",
    "REFUND_EXPLANATION",
    "REFUND_WITHDRAWAL",
    "CANCELLATION_REQUEST",
    "CANCELLATION_POLICY",
    "POLICY_QUESTION",
    "WARRANTY_QUESTION",
    "CHANGE_REQUEST",
    "GENERAL_CONVERSATION",
    "UNKNOWN_INTENT",
]

_ORDER_ID_RE = re.compile(r"\b(ORD-[A-Z0-9-]+)\b", re.IGNORECASE)
_BAD_ORDER_RE = re.compile(r"\border\s*(?:#|id\s*[:=]?\s*)?([A-Z]{2,5}-\d{2,6}|\d{4,8})\b", re.IGNORECASE)

# --- Semantic intent patterns (checked in strict precedence order!) ---

# 1. Explicit refund request WITHDRAWAL (NEVER confuse with cancelling an order!)
_WITHDRAWAL_RE = re.compile(
    r"\b(?:"
    r"withdraw\s+(?:my\s+|the\s+|this\s+)?(?:refund\s+|return\s+)?(?:request|claim|ticket|approval)|"
    r"cancel\s+(?:my\s+|the\s+|this\s+)?(?:refund|return)(?:\s+(?:request|claim|process|ticket))?|"
    r"stop\s+(?:processing\s+)?(?:my\s+|the\s+|this\s+)?(?:refund|return)(?:\s+(?:process|request))?|"
    r"abort\s+(?:my\s+|the\s+|this\s+)?refund|"
    r"call\s+off\s+(?:my\s+|the\s+|this\s+)?refund|"
    r"(?:do\s+not|don't|dont|please\s+don't|never)\s+(?:proceed|go\s+ahead|process|issue|refund|execute|submit)(?:\s+(?:with\s+)?(?:me|it|that|this|my|the|refund|request))?|"
    r"(?:i\s+)?(?:no\s+longer|don't|do\s+not|dont)\s+(?:want|need)\s+(?:a\s+|the\s+|my\s+|this\s+)?(?:refund|return|money\s+back)(?:\s+(?:anymore|any\s+more))?|"
    r"no\s+refund\s+(?:needed|necessary|required|thanks|please)|"
    r"(?:i\s+)?(?:have\s+)?decided\s+to\s+keep\s+(?:it|the\s+item|my\s+item|the\s+product|my\s+product|the\s+order|my\s+order)|"
    r"let\s+me\s+keep\s+(?:it|the\s+item|my\s+item|the\s+product|my\s+product|the\s+order|my\s+order)|"
    r"i\s+changed\s+my\s+mind(?!\s+(?:about\s+keeping|and\s+(?:want|need)\s+a\s+refund))|"
    r"changed?\s+my\s+mind\s+about\s+(?:the\s+|my\s+|this\s+|getting\s+a\s+)?(?:refund|return)|"
    r"forget\s+(?:about\s+)?(?:the\s+|my\s+|this\s+)?(?:refund|return)|"
    r"never\s*mind\s+(?:about\s+)?(?:the\s+|my\s+|this\s+)?(?:refund|return)|"
    r"leave\s+(?:it|the\s+order|my\s+order)\s+as\s+it\s+is|"
    r"(?:i\s+(?:want\s+to\s+|will\s+|'ll\s+)?)?keep\s+(?:it|the\s+|my\s+)(?:order|product|item)?|"
    r"retract\s+(?:my\s+|the\s+|this\s+)?(?:refund\s+)?request"
    r")\b",
    re.I,
)

_NO_ACTION_QUALIFIER_RE = re.compile(
    r"\b(?:without\s+(?:starting|processing|initiating|creating|submitting|executing|cancelling|canceling|requesting)|"
    r"do\s+not\s+(?:start|process|initiate|create|submit|execute)|"
    r"don't\s+(?:start|process|initiate|create|submit|execute)|"
    r"just\s+(?:asking|checking|curious|wondering)|"
    r"only\s+(?:asking|checking|curious|wondering))\b",
    re.I,
)

# 2. Negations
_NEGATE_CANCEL_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|never|please\s+don't|without|no)\s+(?:cancel|cancelling|canceling|cancellation)\b",
    re.I,
)
_NEGATE_REFUND_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|never|please\s+don't|without|not\s+asking\s+for\s+(?:a\s+)?|"
    r"no\s+longer\s+(?:want|need)\s+(?:a\s+|this\s+|the\s+|my\s+)?|"
    r"(?:don't|do\s+not|dont)\s+(?:want|need)\s+(?:a\s+|this\s+|the\s+|my\s+)?|"
    r"no)\s+(?:a\s+|the\s+|my\s+|this\s+)?(?:refund|refunding|issue\s+a\s+refund|initiate\s+a\s+refund|return|returning|money\s+back)\b",
    re.I,
)
_READ_ONLY_CUE_RE = re.compile(
    r"\b(?:just\s+(?:show|check|checking|view|look|tell|display|give|want\s+to\s+know|asking)|"
    r"only\s+(?:show|check|want\s+to\s+see|want\s+to\s+know|view|asking|checking)|"
    r"merely\s+(?:checking|asking)|not\s+requesting|read[- ]?only)\b",
    re.I,
)
_ESTIMATE_CUE_RE = re.compile(
    r"\b(?:how\s+much\s+(?:would|will|could|do|i'd|id)\s*(?:you|i|opsledger)?\s*(?:refund|receive|get\s+back|be\s+refunded)|"
    r"how\s+much\s+i(?:'d|\s+would|\s+will)\s+(?:get\s+back|receive|be\s+refunded)|"
    r"what\s+amount\s+(?:will|would)\s+be\s+(?:deducted|refunded)|"
    r"what\s+happens\s+if\s+i\s+(?:return|refund|cancel)|"
    r"refund\s+amount\s+(?:for|on|of|without)|estimate\s+(?:the\s+|my\s+)?refund|"
    r"tell\s+me\s+(?:the\s+|my\s+)?refund\s+amount|"
    r"what\s+(?:is|would\s+be)\s+(?:the\s+|my\s+)?refund(?:\s+amount)?(?!\s+(?:policy|policies|rules?|window|process|exception|eligibility))|"
    r"how\s+much\s+refund|calculate\s+(?:the\s+|my\s+)?refund|"
    r"if\s+i\s+(?:return|refund|cancel).*(?:how\s+much|what\s+would))\b",
    re.I,
)
_CHANGE_CUE_RE = re.compile(
    r"\b(?:actually,?\s+(?:switch|change|use|refund|cancel)|instead,?\s+(?:switch|change|use|refund|cancel)|"
    r"switch\s+to|change\s+(?:to|it\s+to|my\s+request|order)|scratch\s+that)\b",
    re.I,
)
_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks|thank\s+you|bye|ok|okay|help)\s*[!?.]*\s*$",
    re.I,
)
_CANCELLATION_POLICY_RE = re.compile(
    r"\b(?:cancellation|cancel(?:ling|ing)?)\s+(?:policy|rules?|window|terms|fees?|refunds?|eligibility)\b|"
    r"\b(?:what\s+is\s+(?:your|the)\s+cancellation\s+policy|how\s+does\s+(?:order\s+)?cancellation\s+work|"
    r"can\s+i\s+cancel\s+(?:an?\s+|my\s+)?orders?\s+(?:before|after)\s+ship)\b",
    re.I,
)


class IntentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: IntentType
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    order_id: str | None = None
    invalid_order_id: str | None = None
    requested_reason: str | None = None
    requested_operation: Literal["refund", "cancel_and_refund"] | None = None
    negated_refund: bool = False
    negated_cancel: bool = False
    read_only: bool = True
    ambiguous: bool = False
    needs_clarification: bool = False
    clarification_prompt: str | None = None
    selected_tools: list[str] = Field(default_factory=list)
    normalized_message: str = ""
    classifier_source: Literal["deterministic", "gemini_validated"] = "deterministic"


def extract_order_id(text: str) -> str | None:
    m = _ORDER_ID_RE.search(text)
    if m:
        return m.group(1).upper().rstrip(".,!?;:")
    return None


def detect_return_reason(text: str) -> str | None:
    low = normalize_query(text).lower()
    if any(k in low for k in ("cancel before ship", "cancel my order", "cancel the order", "cancel shipment", "cancel order", "cancel and refund")):
        if not _NEGATE_CANCEL_RE.search(low) and not _WITHDRAWAL_RE.search(low):
            return "cancel_before_ship"
    if any(k in low for k in ("defective", "defect", "not working", "stopped working", "broken on arrival", "doa", "dead on arrival", "faulty")):
        return "defective"
    if any(k in low for k in ("damaged", "crushed", "cracked in transit", "broken in transit")):
        return "damaged"
    if any(k in low for k in ("wrong item", "incorrect item", "incorrect product", "wrong size", "different product", "wrong product")):
        return "wrong_item"
    if any(k in low for k in ("changed mind", "changed my mind", "change my mind", "no longer need", "don't want it", "dont want it", "wrong color")):
        if not _WITHDRAWAL_RE.search(low):
            return "changed_mind"
    return None


def classify_intent_deterministic(
    message: str,
    *,
    active_order_id: str | None = None,
    awaiting_field: str | None = None,
    active_intent: str | None = None,
    has_pending_approval: bool = False,
) -> IntentResult:
    """Deterministically classify customer intent with strict precedence & negation safety."""
    normalized = normalize_query(message)
    low = normalized.lower().strip()

    order_id = extract_order_id(normalized)
    invalid_order_id = None
    if not order_id:
        bm = _BAD_ORDER_RE.search(normalized)
        if bm:
            invalid_order_id = bm.group(1)

    neg_cancel = bool(_NEGATE_CANCEL_RE.search(low))
    neg_refund = bool(_NEGATE_REFUND_RE.search(low))
    read_only_cue = bool(_READ_ONLY_CUE_RE.search(low))
    no_action_qualifier = bool(_NO_ACTION_QUALIFIER_RE.search(low))
    change_cue = bool(_CHANGE_CUE_RE.search(low))
    estimate_cue = bool(_ESTIMATE_CUE_RE.search(low))
    is_withdrawal = bool(_WITHDRAWAL_RE.search(low))
    reason = detect_return_reason(normalized)

    # Guard: "Refund ORD-1002 because I changed my mind" OR supplying "ORD-1002, changed my mind"
    # while awaiting_field="order_id" (with no active pending approval) is a REFUND REASON, NOT withdrawal!
    is_refund_with_changed_mind_reason = bool(
        "changed my mind" in low
        and not re.search(r"\b(?:do\s+not|don't|dont|no\s+longer|stop|withdraw|cancel\s+my\s+refund|forget|never\s*mind)\b", low)
        and (
            (order_id and re.search(r"\b(?:refund|return|reimburse)\b", low) and re.search(r"\b(?:because|since|reason)\b", low))
            or (order_id and awaiting_field == "order_id" and not has_pending_approval)
            or (order_id and not has_pending_approval and active_intent in ("REFUND_REQUEST", "REFUND_ELIGIBILITY_CHECK", "REFUND_ESTIMATE"))
        )
    )
    if is_refund_with_changed_mind_reason:
        is_withdrawal = False

    # Guard: "how much ... without starting a refund?" is a READ-ONLY ESTIMATE, NOT a withdrawal!
    if no_action_qualifier and estimate_cue:
        is_withdrawal = False

    # Check explicit status / lookup / policy cues BEFORE inheriting awaiting_field!
    is_status_or_lookup = any(
        k in low
        for k in (
            "status of", "order status", "show me", "show details", "details of",
            "order details", "lookup", "look up", "info on", "information about",
            "information on", "fetch order", "get order", "view order", "check order",
            "what happened to", "tell me about ord-", "check details",
        )
    )
    is_refund_status = any(
        k in low
        for k in (
            "refund status", "was it refunded", "has it been refunded", "already refunded",
            "status of my refund", "status of refund", "did my refund",
            "has my refund", "been processed", "was my refund", "refund been processed",
        )
    )
    is_shipment_status = any(
        k in low
        for k in ("shipment status", "shipping status", "tracking", "track ", "where is my order", "where is ord-", "has it shipped", "delivery status", "when will it arrive")
    )

    # 1. Pure greeting
    if _GREETING_RE.match(low) and not order_id:
        return IntentResult(intent="GENERAL_CONVERSATION", confidence=0.98, read_only=True, selected_tools=[], normalized_message=normalized)

    # 2. HIGHEST PRECEDENCE: Explicit WITHDRAWAL of a refund request (overrides pending intent!)
    if is_withdrawal and not (is_status_or_lookup and not has_pending_approval and "refund" not in low):
        if any(k in low for k in ("just checking", "if it arrived", "show me", "status of", "details of")) and not has_pending_approval:
            return IntentResult(
                intent="ORDER_LOOKUP",
                confidence=0.95,
                order_id=order_id or active_order_id,
                negated_refund=True,
                negated_cancel=neg_cancel,
                read_only=True,
                selected_tools=["order_lookup"],
                normalized_message=normalized,
            )
        return IntentResult(
            intent="REFUND_WITHDRAWAL",
            confidence=0.96,
            order_id=order_id or active_order_id,
            negated_refund=True,
            negated_cancel=neg_cancel,
            read_only=False,  # Cancels active pending approval cleanly in DB!
            selected_tools=[],
            normalized_message=normalized,
        )

    # 3. CANCELLATION_POLICY (NEVER ask for an order ID!)
    if _CANCELLATION_POLICY_RE.search(low) and not order_id:
        return IntentResult(
            intent="CANCELLATION_POLICY",
            confidence=0.96,
            read_only=True,
            selected_tools=["policy_retrieval"],
            normalized_message=normalized,
        )

    # 4. WARRANTY_QUESTION (explicit exclusions vs undocumented extras!)
    if any(
        k in low
        for k in (
            "warranty", "accidental drop", "dropped my", "liquid damage", "water damage",
            "cracked screen", "extended warranty", "third-party repair", "manufacturing defect",
            "hardware defect", "lifetime accidental", "transfer my warranty",
        )
    ) and not order_id:
        return IntentResult(
            intent="WARRANTY_QUESTION",
            confidence=0.95,
            read_only=True,
            selected_tools=["policy_retrieval"],
            normalized_message=normalized,
        )

    # 5. Follow-up explanations about an active calculation (NEVER recreate approvals!)
    is_explanation = any(
        k in low
        for k in (
            "why is it partial", "why partial", "why not full", "why wasn't it full",
            "why delivery", "why is the delivery", "why was it deducted", "why deducted",
            "why restocking", "why was restocking", "why was it waived", "explain the deduction",
            "explain deduction", "explain the calculation", "explain calculation",
            "explain refund", "how was it calculated", "why rejected", "why ineligible",
            "why ₹", "breakdown explanation", "explain enterprise exemption", "explain tier exemption",
        )
    )
    if is_explanation and (order_id or active_order_id) and not change_cue:
        return IntentResult(
            intent="REFUND_EXPLANATION",
            confidence=0.94,
            order_id=order_id or active_order_id,
            read_only=True,
            selected_tools=["order_lookup", "eligibility_engine", "policy_retrieval"],
            normalized_message=normalized,
        )

    # 6. Explicit status / shipment / refund status ALWAYS overrides awaiting_field!
    if is_refund_status:
        return IntentResult(
            intent="REFUND_STATUS",
            confidence=0.95,
            order_id=order_id or active_order_id,
            read_only=True,
            selected_tools=["order_lookup"] if (order_id or active_order_id) else [],
            normalized_message=normalized,
        )
    if is_shipment_status:
        return IntentResult(
            intent="SHIPMENT_STATUS",
            confidence=0.95,
            order_id=order_id or active_order_id,
            read_only=True,
            selected_tools=["order_lookup"] if (order_id or active_order_id) else [],
            normalized_message=normalized,
        )

    # 7. Explicit negative instruction or read-only cue with order ID -> STRICTLY READ-ONLY!
    is_elig_cue = any(
        k in low
        for k in (
            "eligible", "eligibility", "am i eligible", "is it eligible", "can i get a refund",
            "review refund eligibility", "check refund eligibility", "check eligibility",
            "would it qualify", "does it qualify",
        )
    )
    if (neg_cancel or neg_refund or (read_only_cue and not estimate_cue)) and (order_id or active_order_id):
        if is_elig_cue and not neg_cancel and not neg_refund:
            return IntentResult(
                intent="REFUND_ELIGIBILITY_CHECK",
                confidence=0.94,
                order_id=order_id or active_order_id,
                read_only=True,
                selected_tools=["order_lookup", "eligibility_engine"],
                normalized_message=normalized,
            )
        return IntentResult(
            intent="ORDER_LOOKUP",
            confidence=0.95,
            order_id=order_id or active_order_id,
            negated_refund=neg_refund,
            negated_cancel=neg_cancel,
            read_only=True,
            selected_tools=["order_lookup"],
            normalized_message=normalized,
        )

    # 8. Order status / details lookup (overrides awaiting_field="order_id"!)
    has_explicit_refund_ask = any(
        k in low
        for k in (
            "refund", "reimburse", "money back", "return", "issue a", "initiate",
            "process refund", "request refund", "want a refund", "need a refund",
            "please refund", "get a refund",
        )
    ) and not neg_refund and not estimate_cue
    has_explicit_cancel_ask = any(k in low for k in ("cancel", "cancellation")) and not neg_cancel and not is_withdrawal

    if is_status_or_lookup and not has_explicit_refund_ask and not has_explicit_cancel_ask and not estimate_cue:
        return IntentResult(
            intent="ORDER_STATUS" if "status" in low else "ORDER_LOOKUP",
            confidence=0.95,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            read_only=True,
            selected_tools=["order_lookup"] if (order_id or invalid_order_id) else [],
            normalized_message=normalized,
        )

    # 9. REFUND_ESTIMATE (strictly read-only! NO approval created!)
    if estimate_cue:
        return IntentResult(
            intent="REFUND_ESTIMATE",
            confidence=0.95,
            order_id=order_id or active_order_id,
            invalid_order_id=invalid_order_id,
            requested_reason=reason,
            requested_operation="cancel_and_refund" if has_explicit_cancel_ask else "refund",
            read_only=True,
            selected_tools=["order_lookup", "eligibility_engine"] if (order_id or active_order_id) else ["policy_retrieval"],
            normalized_message=normalized,
        )

    # 9b. Cancellation eligibility enquiry (e.g. "Can I cancel ORD-1021?") -> STRICTLY READ-ONLY!
    if has_explicit_cancel_ask and re.search(r"^\s*(?:can\s+i|am\s+i\s+able\s+to|could\s+i|is\s+it\s+possible\s+to|is\s+ord-[a-z0-9-]+\s+eligible\s+to)\s+cancel", low):
        return IntentResult(
            intent="REFUND_ELIGIBILITY_CHECK",
            confidence=0.94,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            requested_reason="cancel_before_ship",
            requested_operation="cancel_and_refund",
            read_only=True,
            selected_tools=["order_lookup", "eligibility_engine"] if order_id else ["policy_retrieval"],
            normalized_message=normalized,
        )

    # 9c. Policy/fee question with no order ID ("What do you charge for returns after 14 days?")
    if not order_id and not invalid_order_id and re.search(r"\b(?:what\s+do\s+you\s+charge|how\s+much\s+do\s+you\s+charge|fee\s+for\s+returns?|charge\s+for\s+returns?|returns?\s+after\s+\d+\s+days?)\b", low):
        return IntentResult(
            intent="POLICY_QUESTION",
            confidence=0.93,
            read_only=True,
            selected_tools=["policy_retrieval"],
            normalized_message=normalized,
        )

    # 9d. Read-only qualifier with refund mention ("I am only asking about the refund") -> NEVER create approval!
    if (no_action_qualifier or read_only_cue) and (has_explicit_refund_ask or has_explicit_cancel_ask):
        return IntentResult(
            intent="REFUND_ELIGIBILITY_CHECK" if order_id else "POLICY_QUESTION",
            confidence=0.93,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            requested_reason=reason,
            requested_operation="cancel_and_refund" if has_explicit_cancel_ask else "refund",
            read_only=True,
            selected_tools=["order_lookup", "eligibility_engine"] if order_id else ["policy_retrieval"],
            normalized_message=normalized,
        )

    # 10. Inherit awaiting order_id ONLY when user supplied a bare order ID / simple reply (no overriding explicit intent!)
    if awaiting_field == "order_id" and (order_id or invalid_order_id):
        inherited = (
            active_intent
            if active_intent in ("REFUND_REQUEST", "CANCELLATION_REQUEST", "REFUND_ELIGIBILITY_CHECK", "REFUND_ESTIMATE", "ORDER_STATUS", "ORDER_LOOKUP")
            else "REFUND_REQUEST"
        )
        is_mut = inherited in ("REFUND_REQUEST", "CANCELLATION_REQUEST")
        return IntentResult(
            intent=inherited,  # type: ignore[arg-type]
            confidence=0.92,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            requested_reason=reason or ("cancel_before_ship" if inherited == "CANCELLATION_REQUEST" else None),
            requested_operation=("cancel_and_refund" if inherited == "CANCELLATION_REQUEST" else "refund") if is_mut else None,
            negated_refund=neg_refund,
            negated_cancel=neg_cancel,
            read_only=not is_mut,
            selected_tools=["order_lookup", "eligibility_engine"] if inherited in ("REFUND_REQUEST", "CANCELLATION_REQUEST", "REFUND_ELIGIBILITY_CHECK", "REFUND_ESTIMATE") else ["order_lookup"],
            normalized_message=normalized,
        )

    # 11. Change request mid-conversation
    if change_cue and (order_id or (active_order_id and reason)):
        target_ord = order_id or active_order_id
        op = "cancel_and_refund" if (reason == "cancel_before_ship" or "cancel" in low) and not neg_cancel else "refund"
        return IntentResult(
            intent="CHANGE_REQUEST",
            confidence=0.91,
            order_id=target_ord,
            requested_reason=reason,
            requested_operation=op,
            negated_refund=neg_refund,
            negated_cancel=neg_cancel,
            read_only=False,
            selected_tools=["order_lookup", "eligibility_engine"],
            normalized_message=normalized,
        )

    # 12. Eligibility check ONLY (strictly read-only!)
    is_eligibility_only = any(
        k in low
        for k in (
            "eligible", "eligibility", "am i eligible", "is it eligible", "can i get a refund",
            "review refund eligibility", "check refund eligibility", "check eligibility",
            "would it qualify", "does it qualify",
        )
    )
    if is_eligibility_only and not any(k in low for k in ("initiate", "execute", "issue", "process", "approve")):
        return IntentResult(
            intent="REFUND_ELIGIBILITY_CHECK",
            confidence=0.93,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            requested_reason=reason,
            requested_operation="cancel_and_refund" if has_explicit_cancel_ask else "refund",
            read_only=True,
            selected_tools=["order_lookup", "eligibility_engine"] if order_id else ["policy_retrieval"],
            normalized_message=normalized,
        )

    # 13. Policy question (no order ID) — checked BEFORE generic "refund" so "What is the refund policy for X?" never asks for order ID!
    if not order_id and not invalid_order_id and any(
        k in low
        for k in (
            "policy", "rule", "conflict", "addendum", "precedence", "supersede",
            "window", "how many days", "restocking", "delivery charge", "shipping charge",
            "non-refundable", "outbound", "tier", "enterprise", "premium", "standard",
            "regional", "in-ne", "in-jk", "northeast", "jammu", "transit delay", "fraud",
            "covered", "transfer", "airline", "voucher", "kiosk", "crypto", "bitcoin",
            "loyalty", "price-match", "price match", "gift card", "employee discount",
            "eu ", "european union", "gdpr", "moon", "mars", "jupiter", "weather",
        )
    ):
        return IntentResult(
            intent="POLICY_QUESTION",
            confidence=0.91,
            read_only=True,
            selected_tools=["policy_retrieval"],
            normalized_message=normalized,
        )

    # 14. Cancellation request (explicit order cancellation)
    if has_explicit_cancel_ask:
        return IntentResult(
            intent="CANCELLATION_REQUEST",
            confidence=0.93,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            requested_reason="cancel_before_ship",
            requested_operation="cancel_and_refund",
            read_only=False,
            selected_tools=["order_lookup", "eligibility_engine"] if order_id else [],
            normalized_message=normalized,
        )

    # 15. Explicit refund request
    if has_explicit_refund_ask:
        return IntentResult(
            intent="REFUND_REQUEST",
            confidence=0.92,
            order_id=order_id,
            invalid_order_id=invalid_order_id,
            requested_reason=reason,
            requested_operation="refund",
            read_only=False,
            selected_tools=["order_lookup", "eligibility_engine"] if order_id else [],
            normalized_message=normalized,
        )

    # 16. Statutory rule applied to an order (e.g. "Apply EU statutory withdrawal rules to ORD-1026")
    if order_id and any(k in low for k in ("eu ", "european union", "gdpr", "statutory withdrawal", "apply ", "international return")):
        return IntentResult(
            intent="REFUND_ELIGIBILITY_CHECK",
            confidence=0.90,
            order_id=order_id,
            read_only=True,
            selected_tools=["order_lookup", "eligibility_engine"],
            normalized_message=normalized,
        )

    # Bare order ID or ambiguous request with order ID -> NEVER auto-refund!
    if order_id:
        stripped_ord = _ORDER_ID_RE.sub("", normalized).strip(" .,!?")
        if not stripped_ord:
            return IntentResult(intent="ORDER_LOOKUP", confidence=0.85, order_id=order_id, read_only=True, selected_tools=["order_lookup"], normalized_message=normalized)
        if any(k in low for k in ("help", "issue", "problem", "something wrong", "concern", "question", "fix")):
            return IntentResult(
                intent="UNKNOWN_INTENT",
                confidence=0.55,
                order_id=order_id,
                read_only=True,
                ambiguous=True,
                needs_clarification=True,
                clarification_prompt=(
                    f"I found order **`{order_id}`**. Would you like me to:\n"
                    "- Check its **order/shipment status** (read-only)\n"
                    "- Estimate **refund eligibility** (read-only, no approval created)\n"
                    "- Submit a **refund or cancellation request** for Ops Staff approval?"
                ),
                selected_tools=["order_lookup"],
                normalized_message=normalized,
            )
        return IntentResult(intent="ORDER_LOOKUP", confidence=0.70, order_id=order_id, read_only=True, selected_tools=["order_lookup"], normalized_message=normalized)

    if invalid_order_id:
        return IntentResult(intent="ORDER_LOOKUP", confidence=0.75, invalid_order_id=invalid_order_id, read_only=True, selected_tools=[], normalized_message=normalized)

    return IntentResult(intent="UNKNOWN_INTENT", confidence=0.40, read_only=True, ambiguous=True, selected_tools=["policy_retrieval"], normalized_message=normalized)


def validate_llm_intent_proposal(
    proposal: IntentResult,
    deterministic: IntentResult,
) -> IntentResult:
    """Validate an LLM-proposed intent strictly against deterministic safety rules."""
    safe_tools = [t for t in proposal.selected_tools if t in PERMITTED_TOOLS]

    # Hard overrides: explicit negation, withdrawal, estimate, status, or policy question
    if deterministic.negated_cancel or deterministic.negated_refund or deterministic.intent in (
        "REFUND_WITHDRAWAL", "REFUND_ESTIMATE", "CANCELLATION_POLICY",
    ):
        return deterministic

    if deterministic.intent in ("ORDER_STATUS", "ORDER_LOOKUP", "SHIPMENT_STATUS", "REFUND_STATUS") and deterministic.confidence >= 0.90:
        return deterministic

    mutating_intents = {"REFUND_REQUEST", "CANCELLATION_REQUEST", "CHANGE_REQUEST", "REFUND_WITHDRAWAL"}
    read_only = proposal.intent not in mutating_intents
    if deterministic.read_only and proposal.intent in mutating_intents and not deterministic.ambiguous:
        read_only = True
        safe_intent = deterministic.intent
    else:
        safe_intent = proposal.intent

    # Prevent LLM from inventing/changing an explicit verified order identifier
    ord_id = deterministic.order_id or extract_order_id(proposal.order_id or "")

    return IntentResult(
        intent=safe_intent,  # type: ignore[arg-type]
        confidence=proposal.confidence,
        order_id=ord_id,
        invalid_order_id=deterministic.invalid_order_id,
        requested_reason=proposal.requested_reason or deterministic.requested_reason,
        requested_operation=(
            "cancel_and_refund" if safe_intent == "CANCELLATION_REQUEST"
            else ("refund" if safe_intent in ("REFUND_REQUEST", "CHANGE_REQUEST") else None)
        ),
        negated_refund=deterministic.negated_refund,
        negated_cancel=deterministic.negated_cancel,
        read_only=read_only,
        ambiguous=proposal.ambiguous,
        needs_clarification=proposal.needs_clarification,
        clarification_prompt=proposal.clarification_prompt or deterministic.clarification_prompt,
        selected_tools=safe_tools or deterministic.selected_tools,
        normalized_message=deterministic.normalized_message,
        classifier_source="gemini_validated",
    )
