"""Strict Pydantic v2 schemas for OpsLedger's 3 backend tools and money helpers.

All monetary values are transported as exact integer paise AND formatted INR strings
derived via Decimal (never float) so the frontend and LLM never do refund math.
"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ORDER_ID_RE = re.compile(r"^ORD-[A-Z0-9-]{3,24}$")

ReturnReason = Literal[
    "none",
    "changed_mind",
    "defective",
    "damaged",
    "wrong_item",
    "cancel_before_ship",
]
AccountTier = Literal["standard", "premium", "enterprise"]
ShipmentStatus = Literal["processing", "shipped", "delivered", "cancelled"]
RefundStatus = Literal["none", "pending_review", "partially_refunded", "refunded"]
VerificationStatus = Literal["not_applicable", "verified", "unverified", "rejected"]
EligibilityStatus = Literal["eligible", "ineligible", "escalate_review", "escalate_warranty"]
RefundType = Literal["full", "partial", "ineligible"]


def paise_to_inr_str(paise: int) -> str:
    """Format integer paise as exact INR string using Decimal, e.g. 180000 -> '₹1,800' or 199950 -> '₹1,999.50'."""
    amount = (Decimal(paise) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount == amount.to_integral_value():
        return f"₹{int(amount):,}"
    return f"₹{amount:,.2f}"


def pct_of_paise(amount_paise: int, pct: int) -> int:
    """Exact Decimal ROUND_HALF_UP calculation of pct% of integer paise."""
    if amount_paise < 0 or pct < 0:
        raise ValueError("Monetary values and percentages cannot be negative.")
    result = (Decimal(amount_paise) * Decimal(pct) / Decimal(100)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(result)


def validate_order_id_format(value: str) -> str:
    cleaned = value.strip().upper()
    if not ORDER_ID_RE.match(cleaned):
        raise ValueError(f"Invalid order ID format: '{value}'. Expected pattern ORD-XXXX.")
    return cleaned


# --- Tool 1: Order Lookup ---

class OrderLookupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., min_length=5, max_length=32, description="Order ID such as ORD-1001")

    @field_validator("order_id")
    @classmethod
    def check_order_id(cls, v: str) -> str:
        return validate_order_id_format(v)


class ExistingRefundRecord(BaseModel):
    refund_id: str
    idempotency_key: str
    original_amount_paid_paise: int
    total_deductions_paise: int
    final_refund_paise: int
    refund_type: str
    refund_status: str
    reason: str
    created_at: str


class OrderDetails(BaseModel):
    order_id: str
    account_id: str
    customer_name: str
    account_tier: AccountTier
    prior_refund_count_90d: int
    fraud_flag: bool
    product_name: str
    product_category: str
    unit_price_paise: int
    quantity: int
    discount_paise: int
    delivery_charge_paise: int
    actual_merchandise_paise: int
    total_paid_paise: int
    currency: str
    purchase_date: str
    delivery_date: str | None
    return_reason: str
    issue_verification_status: VerificationStatus
    region_code: str
    shipment_status: ShipmentStatus
    transit_delayed: bool
    refund_status: RefundStatus
    customer_notes_untrusted: str  # Explicitly labeled untrusted
    is_chaos_order: bool
    chaos_scenario: str | None
    tracking_number: str | None
    carrier: str | None
    existing_refund: ExistingRefundRecord | None = None


class OrderLookupOutput(BaseModel):
    found: bool
    order: OrderDetails | None = None
    error: str | None = None


# --- Tool 2: Eligibility Engine ---

class EligibilityInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., min_length=5, max_length=32)
    requested_reason: ReturnReason | None = Field(
        default=None,
        description="Optional reason stated by user. Server validates against DB verification status.",
    )
    requested_operation: Literal["refund", "cancel_and_refund"] = "refund"

    @field_validator("order_id")
    @classmethod
    def check_order_id(cls, v: str) -> str:
        return validate_order_id_format(v)


class DeductionLine(BaseModel):
    code: str
    label: str
    amount_paise: int
    amount_formatted: str
    reason: str
    citation: str


class ExemptionLine(BaseModel):
    code: str
    label: str
    reason: str
    citation: str


class EligibilityOutput(BaseModel):
    order_id: str
    product_name: str
    account_tier: AccountTier
    region_code: str
    requested_operation: str
    requested_reason: str
    effective_reason: str
    days_since_delivery: int | None
    return_window_days: int
    eligibility_status: EligibilityStatus
    refund_type: RefundType

    # Exact monetary breakdown in integer paise
    original_product_price_paise: int
    discount_applied_paise: int
    actual_merchandise_paid_paise: int
    original_delivery_charge_paise: int
    total_paid_paise: int
    restocking_fee_pct: int
    restocking_fee_paise: int
    non_refundable_delivery_paise: int
    other_deductions_paise: int
    total_deductions_paise: int
    final_refund_paise: int

    # Pre-formatted strings (exact Decimal -> INR)
    formatted_amounts: dict[str, str]

    deductions: list[DeductionLine]
    applied_exemptions: list[ExemptionLine]
    decision_reason: str
    policy_references: list[str]
    calculation_steps: list[str]
    required_next_action: Literal[
        "request_human_approval",
        "escalate_human_review",
        "escalate_warranty_desk",
        "reject_no_action",
        "already_refunded_no_action",
    ]
    order_state_fingerprint: str
    requires_human_approval: bool
    policy_rules_version: str


# --- Tool 3: Refund Executor ---

class RefundExecutorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., min_length=5, max_length=32)
    approval_id: str = Field(..., min_length=5, max_length=64)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    expected_refund_paise: int = Field(..., ge=0)
    chaos_mode: bool = False
    simulate_retry_recovery: bool = True

    @field_validator("order_id")
    @classmethod
    def check_order_id(cls, v: str) -> str:
        return validate_order_id_format(v)


class RefundExecutorOutput(BaseModel):
    status: Literal[
        "completed",
        "already_processed",
        "rejected",
        "partial_failure_escalated",
        "failed_escalated",
    ]
    order_id: str
    refund_id: str | None = None
    idempotency_key: str
    approval_id: str
    original_amount_paid_paise: int = 0
    total_deductions_paise: int = 0
    final_refund_paise: int = 0
    final_refund_formatted: str = "₹0"
    refund_type: str | None = None
    shipment_status_after: str | None = None
    attempts: int = 1
    retry_log: list[dict[str, Any]] = Field(default_factory=list)
    message: str
    policy_references: list[str] = Field(default_factory=list)
    escalation_required: bool = False
    idempotent_replay: bool = False
