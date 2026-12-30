"""Tool 2: Deterministic Eligibility Engine & Exact Refund Math Calculator.

ZERO LLM involvement. All dates, return windows, tier/regional exemptions,
restocking fees, delivery deductions, and final refund amounts are computed in
pure Python using integer paise and Decimal (ROUND_HALF_UP).
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

from backend.config import (
    DEFAULT_SESSION_ID,
    ELECTRONICS_WARRANTY_DAYS,
    ENTERPRISE_RETURN_WINDOW_DAYS,
    FRAUD_VELOCITY_THRESHOLD,
    LATE_RESTOCK_FEE_PCT,
    NO_RESTOCK_WINDOW_DAYS,
    POLICY_RULES_VERSION,
    PREMIUM_RETURN_WINDOW_DAYS,
    REGIONAL_GRACE_CODES,
    REGIONAL_TRANSIT_DELAY_GRACE_DAYS,
    STANDARD_RETURN_WINDOW_DAYS,
    SUPPORTED_REGIONS,
    get_reference_date,
)
from backend.tools.order_lookup import lookup_order
from backend.tools.schemas import (
    DeductionLine,
    EligibilityInput,
    EligibilityOutput,
    ExemptionLine,
    OrderLookupInput,
    paise_to_inr_str,
    pct_of_paise,
)

_COMPANY_FAULT_REASONS = frozenset({"defective", "damaged", "wrong_item"})


def _compute_fingerprint(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _format_money_map(
    original_product: int,
    discount: int,
    actual_merch: int,
    delivery: int,
    total_paid: int,
    restocking_fee: int,
    non_ref_delivery: int,
    other_deductions: int,
    total_deductions: int,
    final_refund: int,
) -> dict[str, str]:
    return {
        "original_product_price": paise_to_inr_str(original_product),
        "discount_applied": paise_to_inr_str(discount),
        "actual_merchandise_paid": paise_to_inr_str(actual_merch),
        "original_delivery_charge": paise_to_inr_str(delivery),
        "total_paid": paise_to_inr_str(total_paid),
        "restocking_fee": paise_to_inr_str(restocking_fee),
        "non_refundable_delivery": paise_to_inr_str(non_ref_delivery),
        "other_deductions": paise_to_inr_str(other_deductions),
        "total_deductions": paise_to_inr_str(total_deductions),
        "final_refund": paise_to_inr_str(final_refund),
    }


def evaluate_eligibility(
    inp: EligibilityInput,
    db_path: Path | None = None,
    reference_date: date | None = None,
    session_id: str = DEFAULT_SESSION_ID,
) -> EligibilityOutput:
    """Evaluate refund eligibility and calculate exact deductions deterministically."""
    lookup = lookup_order(
        OrderLookupInput(order_id=inp.order_id),
        db_path=db_path,
        session_id=session_id,
    )
    if not lookup.found or lookup.order is None:
        raise ValueError(lookup.error or f"Order {inp.order_id} not found.")

    o = lookup.order
    ref = reference_date or get_reference_date()

    # Authoritative base amounts from DB (never from client/LLM)
    original_product_price = o.unit_price_paise * o.quantity
    discount_applied = min(o.discount_paise, original_product_price)
    actual_merch = original_product_price - discount_applied
    # Sanity invariant against tampered DB row
    if actual_merch != o.actual_merchandise_paise:
        actual_merch = max(0, min(o.actual_merchandise_paise, original_product_price))
    delivery_charge = max(0, o.delivery_charge_paise)
    total_paid = actual_merch + delivery_charge
    if o.total_paid_paise < total_paid:
        total_paid = max(0, o.total_paid_paise)

    requested_reason = inp.requested_reason or o.return_reason
    if requested_reason == "none":
        requested_reason = "changed_mind"

    effective_reason = requested_reason
    days_since_delivery: int | None = None
    if o.delivery_date:
        days_since_delivery = (ref - date.fromisoformat(o.delivery_date)).days

    # Determine applicable return window from account tier + regional transit delay
    policy_refs: list[str] = []
    if o.account_tier == "enterprise":
        return_window = ENTERPRISE_RETURN_WINDOW_DAYS
        policy_refs.append("POL-TIR-07 §3.2")
    elif o.account_tier == "premium":
        return_window = PREMIUM_RETURN_WINDOW_DAYS
        policy_refs.append("POL-TIR-07 §2.1")
    else:
        return_window = STANDARD_RETURN_WINDOW_DAYS
        policy_refs.append("POL-TIR-07 §1.1")

    regional_grace_applied = False
    if o.region_code in REGIONAL_GRACE_CODES and o.transit_delayed:
        return_window += REGIONAL_TRANSIT_DELAY_GRACE_DAYS
        regional_grace_applied = True
        policy_refs.append("POL-REG-06 §1.2")

    fingerprint = _compute_fingerprint({
        "order_id": o.order_id,
        "total_paid_paise": total_paid,
        "refund_status": o.refund_status,
        "shipment_status": o.shipment_status,
        "db_reason": o.return_reason,
        "verification": o.issue_verification_status,
        "account_tier": o.account_tier,
        "requested_reason": requested_reason,
        "requested_operation": inp.requested_operation,
        "transit_delayed": o.transit_delayed,
        "policy_rules_version": POLICY_RULES_VERSION,
    })

    def _build_non_refund_output(
        status: str,
        reason: str,
        next_action: str,
        refs: list[str],
        calc_steps: list[str],
    ) -> EligibilityOutput:
        dedup_refs = list(dict.fromkeys(refs))
        return EligibilityOutput(
            order_id=o.order_id,
            product_name=o.product_name,
            account_tier=o.account_tier,
            region_code=o.region_code,
            requested_operation=inp.requested_operation,
            requested_reason=requested_reason,
            effective_reason=effective_reason,
            days_since_delivery=days_since_delivery,
            return_window_days=return_window,
            eligibility_status=status,  # type: ignore[arg-type]
            refund_type="ineligible",
            original_product_price_paise=original_product_price,
            discount_applied_paise=discount_applied,
            actual_merchandise_paid_paise=actual_merch,
            original_delivery_charge_paise=delivery_charge,
            total_paid_paise=total_paid,
            restocking_fee_pct=0,
            restocking_fee_paise=0,
            non_refundable_delivery_paise=0,
            other_deductions_paise=0,
            total_deductions_paise=0,
            final_refund_paise=0,
            formatted_amounts=_format_money_map(
                original_product_price, discount_applied, actual_merch,
                delivery_charge, total_paid, 0, 0, 0, 0, 0,
            ),
            deductions=[],
            applied_exemptions=[],
            decision_reason=reason,
            policy_references=dedup_refs,
            calculation_steps=calc_steps,
            required_next_action=next_action,  # type: ignore[arg-type]
            order_state_fingerprint=fingerprint,
            requires_human_approval=False,
            policy_rules_version=POLICY_RULES_VERSION,
        )

    # Gate 1: Already refunded order -> ALWAYS REJECT (never refund twice!)
    if o.refund_status == "refunded" or (
        o.existing_refund is not None and o.existing_refund.refund_status == "completed"
    ):
        existing_id = o.existing_refund.refund_id if o.existing_refund else "existing record"
        return _build_non_refund_output(
            status="ineligible",
            reason=(
                f"Order {o.order_id} has already been refunded ({existing_id}). "
                "Duplicate refunds are strictly prohibited; additional refund amount is ₹0 [POL-REF-01 §2.2]."
            ),
            next_action="already_refunded_no_action",
            refs=["POL-REF-01 §2.2", "POL-REF-01 §1.2"],
            calc_steps=[
                f"Existing completed refund detected ({existing_id}).",
                "Additional refund forced to ₹0 per POL-REF-01 §2.2.",
            ],
        )

    # Gate 2: Fraud hold (precedence 80 overrides normal refund flow)
    if o.fraud_flag or o.prior_refund_count_90d >= FRAUD_VELOCITY_THRESHOLD:
        return _build_non_refund_output(
            status="escalate_review",
            reason=(
                f"Order {o.order_id} is on mandatory fraud/risk review hold "
                f"(fraud_flag={o.fraud_flag}, prior_refund_count_90d={o.prior_refund_count_90d}). "
                "Automatic refund approval is blocked and escalated to human review [POL-FRD-04 §1.2]."
            ),
            next_action="escalate_human_review",
            refs=["POL-FRD-04 §1.1", "POL-FRD-04 §1.2"],
            calc_steps=[
                f"Risk check failed: fraud_flag={o.fraud_flag}, prior_refund_count_90d={o.prior_refund_count_90d} (limit {FRAUD_VELOCITY_THRESHOLD}).",
                "Held for human operations review per POL-FRD-04 §1.2.",
            ],
        )

    # Gate 3: Unsupported international region -> honest abstention + escalate
    if o.region_code not in SUPPORTED_REGIONS:
        return _build_non_refund_output(
            status="escalate_review",
            reason=(
                f"I don't know the governing return policy for international region '{o.region_code}'. "
                "Published OpsLedger policies cover domestic Indian hubs only [POL-REG-06 §1.1], "
                "so this ticket must be escalated to the International Compliance Team [POL-REG-06 §3.1]."
            ),
            next_action="escalate_human_review",
            refs=["POL-REG-06 §1.1", "POL-REG-06 §3.1", "POL-RET-02 §3.1"],
            calc_steps=[
                f"Region '{o.region_code}' is outside supported domestic hubs.",
                "Abstaining from automated refund decision per POL-REG-06 §3.1.",
            ],
        )

    # Gate 4: Pre-shipment cancellation OR already cancelled awaiting refund reconciliation
    if (
        inp.requested_operation == "cancel_and_refund"
        or o.shipment_status == "processing"
        or (o.shipment_status == "cancelled" and o.refund_status in ("none", "pending_review"))
        or requested_reason == "cancel_before_ship"
    ):
        if o.shipment_status not in ("processing", "cancelled"):
            return _build_non_refund_output(
                status="ineligible",
                reason=(
                    f"Order {o.order_id} cannot be cancelled because shipment status is '{o.shipment_status}'. "
                    "Only 'processing' orders may be cancelled prior to dispatch [POL-CAN-08 §1.1]."
                ),
                next_action="reject_no_action",
                refs=["POL-CAN-08 §1.1"],
                calc_steps=[f"Shipment status is '{o.shipment_status}', not 'processing'."],
            )
        exemptions = [
            ExemptionLine(
                code="cancelled_before_shipment",
                label="Pre-Shipment Cancellation",
                reason="Full refund including delivery charge with 0% restocking fee for pre-shipment cancellation.",
                citation="POL-CAN-08 §2.1",
            )
        ]
        refs = ["POL-CAN-08 §1.1", "POL-CAN-08 §2.1", "POL-ADD-10 §2.2"]
        steps = [
            f"Original product price: {paise_to_inr_str(original_product_price)} ({o.quantity} × {paise_to_inr_str(o.unit_price_paise)})",
            f"Discount applied: -{paise_to_inr_str(discount_applied)}",
            f"Actual merchandise paid: {paise_to_inr_str(actual_merch)}",
            f"Original delivery charge: {paise_to_inr_str(delivery_charge)} (refundable per POL-CAN-08 §2.1 / POL-ADD-10 §2.2)",
            f"Total paid: {paise_to_inr_str(total_paid)}",
            "Restocking fee: 0% (₹0) — pre-shipment cancellation",
            f"Final refund = {paise_to_inr_str(total_paid)} - ₹0 = {paise_to_inr_str(total_paid)}",
        ]
        return EligibilityOutput(
            order_id=o.order_id,
            product_name=o.product_name,
            account_tier=o.account_tier,
            region_code=o.region_code,
            requested_operation="cancel_and_refund",
            requested_reason="cancel_before_ship",
            effective_reason="cancel_before_ship",
            days_since_delivery=None,
            return_window_days=return_window,
            eligibility_status="eligible",
            refund_type="full",
            original_product_price_paise=original_product_price,
            discount_applied_paise=discount_applied,
            actual_merchandise_paid_paise=actual_merch,
            original_delivery_charge_paise=delivery_charge,
            total_paid_paise=total_paid,
            restocking_fee_pct=0,
            restocking_fee_paise=0,
            non_refundable_delivery_paise=0,
            other_deductions_paise=0,
            total_deductions_paise=0,
            final_refund_paise=total_paid,
            formatted_amounts=_format_money_map(
                original_product_price, discount_applied, actual_merch,
                delivery_charge, total_paid, 0, 0, 0, 0, total_paid,
            ),
            deductions=[],
            applied_exemptions=exemptions,
            decision_reason=(
                f"Order {o.order_id} is eligible for a full pre-shipment cancellation refund of "
                f"{paise_to_inr_str(total_paid)} including delivery charges [POL-CAN-08 §2.1, POL-ADD-10 §2.2]."
            ),
            policy_references=refs,
            calculation_steps=steps,
            required_next_action="request_human_approval",
            order_state_fingerprint=fingerprint,
            requires_human_approval=True,
            policy_rules_version=POLICY_RULES_VERSION,
        )

    # Gate 5: Must be delivered for return/refund evaluation
    if o.shipment_status != "delivered" or days_since_delivery is None:
        return _build_non_refund_output(
            status="escalate_review",
            reason=(
                f"Order {o.order_id} is currently in '{o.shipment_status}' status without a delivery date. "
                "Wait for delivery confirmation or escalate to shipping operations [POL-SHP-03 §1.1]."
            ),
            next_action="escalate_human_review",
            refs=["POL-SHP-03 §1.1", "POL-CAN-08 §1.1"],
            calc_steps=[f"Shipment status is '{o.shipment_status}', delivery_date is missing."],
        )

    # Gate 6: Verify company-fault claims (NEVER blindly trust customer claims!)
    is_verified_company_fault = False
    if requested_reason in _COMPANY_FAULT_REASONS:
        if (
            o.return_reason in _COMPANY_FAULT_REASONS
            and o.issue_verification_status == "verified"
        ):
            is_verified_company_fault = True
            effective_reason = o.return_reason
        else:
            return _build_non_refund_output(
                status="escalate_review",
                reason=(
                    f"Order {o.order_id} has a '{requested_reason}' claim, but verification status in the database "
                    f"is '{o.issue_verification_status}' (db_reason='{o.return_reason}'). "
                    "Customer claims of defect, damage, or wrong item are not trusted automatically and require "
                    "human inspection before granting exemptions [POL-FRD-04 §2.2, POL-RET-02 §2.1]."
                ),
                next_action="escalate_human_review",
                refs=["POL-FRD-04 §2.2", "POL-RET-02 §2.1", "POL-ADD-10 §1.3"],
                calc_steps=[
                    f"Requested company-fault reason '{requested_reason}' is NOT verified in DB (status='{o.issue_verification_status}').",
                    "Escalating for human verification before calculating refund exemptions.",
                ],
            )
    elif o.return_reason in _COMPANY_FAULT_REASONS and o.issue_verification_status == "verified":
        is_verified_company_fault = True
        effective_reason = o.return_reason

    # Gate 7: Return window check (with electronics warranty escalation!)
    if days_since_delivery > return_window:
        if (
            is_verified_company_fault
            and effective_reason == "defective"
            and o.product_category == "electronics"
            and days_since_delivery <= ELECTRONICS_WARRANTY_DAYS
        ):
            return _build_non_refund_output(
                status="escalate_warranty",
                reason=(
                    f"Order {o.order_id} is {days_since_delivery} days past delivery — outside the {return_window}-day "
                    "general return window [POL-RET-02 §1.1], so it is not eligible for an automatic cash refund. "
                    f"However, it is within the {ELECTRONICS_WARRANTY_DAYS}-day electronics hardware warranty "
                    "for verified manufacturing defects [POL-WAR-05 §1.1]. Escalating to the Warranty Replacement Desk."
                ),
                next_action="escalate_warranty_desk",
                refs=policy_refs + ["POL-RET-02 §1.1", "POL-WAR-05 §1.1", "POL-WAR-05 §1.2"],
                calc_steps=[
                    f"Days since delivery ({days_since_delivery}) > return window ({return_window}).",
                    f"Verified electronics manufacturing defect <= {ELECTRONICS_WARRANTY_DAYS} days -> Warranty Replacement Desk.",
                ],
            )

        return _build_non_refund_output(
            status="ineligible",
            reason=(
                f"Order {o.order_id} was delivered {days_since_delivery} days ago, which exceeds the applicable "
                f"{return_window}-day return window for {o.account_tier} tier "
                f"({'including +7 transit-delay grace' if regional_grace_applied else 'no exception applies'}). "
                f"Refund eligibility is rejected with ₹0 refund [{policy_refs[0]}]."
            ),
            next_action="reject_no_action",
            refs=policy_refs + ["POL-RET-02 §1.1"],
            calc_steps=[
                f"Days since delivery: {days_since_delivery}",
                f"Applicable return window: {return_window} days ({o.account_tier} tier)",
                f"Expired by {days_since_delivery - return_window} day(s); no exception applies -> ₹0 refund.",
            ],
        )

    # --- Eligible delivered return: compute exact deductions & exemptions ---
    deductions: list[DeductionLine] = []
    exemptions: list[ExemptionLine] = []
    calc_steps: list[str] = [
        f"Original product price: {paise_to_inr_str(original_product_price)} ({o.quantity} × {paise_to_inr_str(o.unit_price_paise)})",
        f"Discount applied: -{paise_to_inr_str(discount_applied)}",
        f"Actual merchandise paid (restocking base): {paise_to_inr_str(actual_merch)}",
        f"Original delivery charge: {paise_to_inr_str(delivery_charge)}",
        f"Total amount actually paid: {paise_to_inr_str(total_paid)}",
    ]

    if regional_grace_applied:
        exemptions.append(
            ExemptionLine(
                code="regional_transit_delay_grace",
                label="Remote Hub +7 Day Grace Window",
                reason=(
                    f"Region {o.region_code} with verified transit delay receives +{REGIONAL_TRANSIT_DELAY_GRACE_DAYS} "
                    f"grace days (extended window: {return_window} days)."
                ),
                citation="POL-REG-06 §1.2",
            )
        )

    # Restocking fee determination (POL-ADD-10 §1.2–§1.3 supersedes POL-RST-09 §1.1)
    restocking_fee_pct = 0
    restocking_fee_paise = 0
    if is_verified_company_fault:
        exemptions.append(
            ExemptionLine(
                code=f"verified_{effective_reason}_product",
                label=f"Verified {effective_reason.replace('_', ' ').title()} Exemption",
                reason=f"Verified company-fault issue ({effective_reason}) is exempt from restocking fees.",
                citation="POL-ADD-10 §1.3",
            )
        )
        policy_refs.append("POL-ADD-10 §1.3")
        calc_steps.append(f"Restocking fee: 0% (₹0) — waived due to verified {effective_reason} [POL-ADD-10 §1.3].")
    elif o.account_tier == "enterprise":
        exemptions.append(
            ExemptionLine(
                code="enterprise_tier_restocking_waiver",
                label="Enterprise Tier Restocking Waiver",
                reason="Enterprise accounts are completely exempt from restocking fees on eligible returns.",
                citation="POL-TIR-07 §3.1",
            )
        )
        policy_refs.extend(["POL-TIR-07 §3.1", "POL-ADD-10 §1.3"])
        calc_steps.append("Restocking fee: 0% (₹0) — waived for Enterprise tier [POL-TIR-07 §3.1, POL-ADD-10 §1.3].")
    elif days_since_delivery <= NO_RESTOCK_WINDOW_DAYS:
        exemptions.append(
            ExemptionLine(
                code="within_14_day_grace",
                label="Within 14-Day Fee-Free Window",
                reason=f"Returned {days_since_delivery} day(s) after delivery (within 14-day fee-free grace period).",
                citation="POL-ADD-10 §1.2",
            )
        )
        policy_refs.append("POL-ADD-10 §1.2")
        calc_steps.append(
            f"Restocking fee: 0% (₹0) — {days_since_delivery}d ≤ {NO_RESTOCK_WINDOW_DAYS}d grace window [POL-ADD-10 §1.2]."
        )
    else:
        restocking_fee_pct = LATE_RESTOCK_FEE_PCT
        restocking_fee_paise = pct_of_paise(actual_merch, restocking_fee_pct)
        if restocking_fee_paise > 0:
            deductions.append(
                DeductionLine(
                    code="restocking_fee_10pct",
                    label=f"Restocking Fee ({restocking_fee_pct}%)",
                    amount_paise=restocking_fee_paise,
                    amount_formatted=paise_to_inr_str(restocking_fee_paise),
                    reason=(
                        f"Customer-requested return submitted {days_since_delivery} days after delivery "
                        f"(after 14-day grace window). Active rate is 10% (replacing legacy 15% in POL-RST-09 §1.1), "
                        f"computed on actual paid merchandise {paise_to_inr_str(actual_merch)}."
                    ),
                    citation="POL-ADD-10 §1.2",
                )
            )
        policy_refs.extend(["POL-ADD-10 §1.2", "POL-RST-09 §1.2"])
        calc_steps.append(
            f"Restocking fee: {restocking_fee_pct}% × {paise_to_inr_str(actual_merch)} = "
            f"{paise_to_inr_str(restocking_fee_paise)} [POL-ADD-10 §1.2]."
        )

    # Delivery charge deduction (POL-ADD-10 §2.1 & §2.2 resolve POL-SHP-03 §3.1 vs POL-REF-01 §3.2)
    non_refundable_delivery_paise = 0
    if delivery_charge > 0:
        if is_verified_company_fault:
            exemptions.append(
                ExemptionLine(
                    code="company_fault_delivery_refund",
                    label="Refundable Delivery Charge (Company Fault)",
                    reason="Original outbound delivery charge is refunded for verified company-caused issues.",
                    citation="POL-ADD-10 §2.2",
                )
            )
            policy_refs.extend(["POL-ADD-10 §2.2", "POL-REF-01 §3.2"])
            calc_steps.append(
                f"Delivery charge deduction: ₹0 — {paise_to_inr_str(delivery_charge)} refunded for verified company fault [POL-ADD-10 §2.2]."
            )
        else:
            non_refundable_delivery_paise = delivery_charge
            deductions.append(
                DeductionLine(
                    code="non_refundable_delivery",
                    label="Non-Refundable Delivery Charge",
                    amount_paise=non_refundable_delivery_paise,
                    amount_formatted=paise_to_inr_str(non_refundable_delivery_paise),
                    reason=(
                        "Original outbound delivery charge is non-refundable for customer-requested returns "
                        "and deducted once (excluded from restocking base)."
                    ),
                    citation="POL-ADD-10 §2.1",
                )
            )
            policy_refs.extend(["POL-SHP-03 §3.1", "POL-ADD-10 §2.1"])
            calc_steps.append(
                f"Non-refundable delivery charge: {paise_to_inr_str(non_refundable_delivery_paise)} [POL-SHP-03 §3.1, POL-ADD-10 §2.1]."
            )
    else:
        calc_steps.append("Original delivery charge: ₹0 (free shipping).")

    # Guard against double deductions, negative refunds, or exceeding total paid
    other_deductions_paise = 0
    total_deductions_paise = restocking_fee_paise + non_refundable_delivery_paise + other_deductions_paise
    total_deductions_paise = max(0, min(total_paid, total_deductions_paise))
    final_refund_paise = max(0, min(total_paid, total_paid - total_deductions_paise))

    refund_type = "full" if final_refund_paise == total_paid else ("partial" if final_refund_paise > 0 else "ineligible")
    calc_steps.append(
        f"Final refund = {paise_to_inr_str(total_paid)} - {paise_to_inr_str(total_deductions_paise)} = "
        f"{paise_to_inr_str(final_refund_paise)} ({refund_type.upper()} refund)."
    )

    dedup_refs = list(dict.fromkeys(policy_refs + ["POL-REF-01 §1.2"]))
    reason_summary = (
        f"Order {o.order_id} is eligible for a {refund_type} refund of {paise_to_inr_str(final_refund_paise)} "
        f"(paid {paise_to_inr_str(total_paid)}, deductions {paise_to_inr_str(total_deductions_paise)}) "
        f"as of {days_since_delivery} day(s) after delivery [{', '.join(dedup_refs[:3])}]."
    )

    return EligibilityOutput(
        order_id=o.order_id,
        product_name=o.product_name,
        account_tier=o.account_tier,
        region_code=o.region_code,
        requested_operation=inp.requested_operation,
        requested_reason=requested_reason,
        effective_reason=effective_reason,
        days_since_delivery=days_since_delivery,
        return_window_days=return_window,
        eligibility_status="eligible",
        refund_type=refund_type,  # type: ignore[arg-type]
        original_product_price_paise=original_product_price,
        discount_applied_paise=discount_applied,
        actual_merchandise_paid_paise=actual_merch,
        original_delivery_charge_paise=delivery_charge,
        total_paid_paise=total_paid,
        restocking_fee_pct=restocking_fee_pct,
        restocking_fee_paise=restocking_fee_paise,
        non_refundable_delivery_paise=non_refundable_delivery_paise,
        other_deductions_paise=other_deductions_paise,
        total_deductions_paise=total_deductions_paise,
        final_refund_paise=final_refund_paise,
        formatted_amounts=_format_money_map(
            original_product_price, discount_applied, actual_merch,
            delivery_charge, total_paid, restocking_fee_paise,
            non_refundable_delivery_paise, other_deductions_paise,
            total_deductions_paise, final_refund_paise,
        ),
        deductions=deductions,
        applied_exemptions=exemptions,
        decision_reason=reason_summary,
        policy_references=dedup_refs,
        calculation_steps=calc_steps,
        required_next_action="request_human_approval",
        order_state_fingerprint=fingerprint,
        requires_human_approval=True,
        policy_rules_version=POLICY_RULES_VERSION,
    )
