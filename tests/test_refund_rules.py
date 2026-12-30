"""Comprehensive backend unit tests for deterministic refund calculations & boundaries.

Covers all 7 assignment example scenarios plus all 19 mandatory edge-case checks.
Uses isolated temporary SQLite databases with fixed reference date 2026-12-30.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from backend.database.db import write_transaction
from backend.database.seed import seed_db
from backend.tools.eligibility_engine import evaluate_eligibility
from backend.tools.schemas import EligibilityInput, paise_to_inr_str, pct_of_paise

REF = date(2026, 12, 30)


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_refunds.db"
    seed_db(db_path=db_path, reference_date=REF)
    return db_path


def test_scenario_1_full_refund_defective(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1001"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.refund_type == "full"
    assert res.restocking_fee_paise == 0
    assert res.non_refundable_delivery_paise == 0
    assert res.total_deductions_paise == 0
    assert res.final_refund_paise == 200000
    assert res.formatted_amounts["final_refund"] == "₹2,000"


def test_scenario_2_partial_refund_restocking_10pct(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1002"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.refund_type == "partial"
    assert res.days_since_delivery == 18
    assert res.restocking_fee_pct == 10
    assert res.restocking_fee_paise == 20000
    assert res.non_refundable_delivery_paise == 0
    assert res.final_refund_paise == 180000


def test_scenario_3_delivery_charge_deduction(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1003"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.refund_type == "partial"
    assert res.restocking_fee_paise == 0
    assert res.non_refundable_delivery_paise == 10000
    assert res.total_paid_paise == 210000
    assert res.final_refund_paise == 200000


def test_scenario_4_multiple_deductions(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1004"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.refund_type == "partial"
    assert res.restocking_fee_paise == 20000
    assert res.non_refundable_delivery_paise == 10000
    assert res.total_deductions_paise == 30000
    assert res.final_refund_paise == 180000


def test_scenario_5_enterprise_customer_exemption(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1005"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.account_tier == "enterprise"
    assert res.refund_type == "full"
    assert res.restocking_fee_paise == 0
    assert res.final_refund_paise == 200000
    assert any(e.code == "enterprise_tier_restocking_waiver" for e in res.applied_exemptions)


def test_scenario_6_expired_return_window(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1006"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "ineligible"
    assert res.refund_type == "ineligible"
    assert res.days_since_delivery == 40
    assert res.final_refund_paise == 0
    assert res.requires_human_approval is False


def test_scenario_7_duplicate_refund_rejected(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1007"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "ineligible"
    assert res.refund_type == "ineligible"
    assert res.final_refund_paise == 0
    assert res.required_next_action == "already_refunded_no_action"


def test_damaged_product_exemption_refunds_delivery(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1008"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.refund_type == "full"
    assert res.restocking_fee_paise == 0
    assert res.non_refundable_delivery_paise == 0
    assert res.final_refund_paise == 192000


def test_wrong_item_exemption_refunds_delivery(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1009"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "eligible"
    assert res.refund_type == "full"
    assert res.restocking_fee_paise == 0
    assert res.non_refundable_delivery_paise == 0
    assert res.final_refund_paise == 315000


def test_exact_14_day_restocking_boundary(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1010"), db_path=seeded_db, reference_date=REF)
    assert res.days_since_delivery == 14
    assert res.restocking_fee_pct == 0
    assert res.restocking_fee_paise == 0
    assert res.final_refund_paise == 199900


def test_exact_15_day_boundary_with_discount(seeded_db: Path):
    # Unit 1200, discount 200 -> actual merch 1000. 10% fee = 100. Delivery = 50. Total paid = 1050. Final = 900.
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1011"), db_path=seeded_db, reference_date=REF)
    assert res.days_since_delivery == 15
    assert res.actual_merchandise_paid_paise == 100000
    assert res.restocking_fee_paise == 10000
    assert res.non_refundable_delivery_paise == 5000
    assert res.total_deductions_paise == 15000
    assert res.final_refund_paise == 90000


def test_exact_return_window_boundaries(seeded_db: Path):
    std_30 = evaluate_eligibility(EligibilityInput(order_id="ORD-1012"), db_path=seeded_db, reference_date=REF)
    std_31 = evaluate_eligibility(EligibilityInput(order_id="ORD-1013"), db_path=seeded_db, reference_date=REF)
    ent_45 = evaluate_eligibility(EligibilityInput(order_id="ORD-1014"), db_path=seeded_db, reference_date=REF)
    ent_46 = evaluate_eligibility(EligibilityInput(order_id="ORD-1015"), db_path=seeded_db, reference_date=REF)
    assert std_30.eligibility_status == "eligible" and std_30.final_refund_paise == 810000
    assert std_31.eligibility_status == "ineligible" and std_31.final_refund_paise == 0
    assert ent_45.eligibility_status == "eligible" and ent_45.final_refund_paise == 1200000
    assert ent_46.eligibility_status == "ineligible" and ent_46.final_refund_paise == 0


def test_multi_quantity_discounted_refund(seeded_db: Path):
    # 3 * 500 = 1500, discount 150 -> merch 1350, 10% = 135, del 80 -> ded 215, paid 1430 -> final 1215
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1025"), db_path=seeded_db, reference_date=REF)
    assert res.original_product_price_paise == 150000
    assert res.actual_merchandise_paid_paise == 135000
    assert res.restocking_fee_paise == 13500
    assert res.non_refundable_delivery_paise == 8000
    assert res.final_refund_paise == 121500


def test_decimal_precision_no_float_drift():
    # ₹1,999.95 * 10% = ₹199.995 -> ROUND_HALF_UP = ₹200.00 (20000 paise)
    assert pct_of_paise(199995, 10) == 20000
    assert paise_to_inr_str(199950) == "₹1,999.50"
    assert paise_to_inr_str(180000) == "₹1,800"


def test_never_negative_and_never_exceed_paid_and_no_double_deduction(seeded_db: Path):
    # Force an extreme small-item case in isolated DB
    with write_transaction(seeded_db) as conn:
        conn.execute(
            "UPDATE orders SET discount_paise = 200000, actual_merchandise_paise = 0, delivery_charge_paise = 10000, total_paid_paise = 10000 WHERE order_id = 'ORD-1004'"
        )
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1004"), db_path=seeded_db, reference_date=REF)
    assert 0 <= res.final_refund_paise <= res.total_paid_paise
    assert len([d for d in res.deductions if d.code == "non_refundable_delivery"]) <= 1
    assert len([d for d in res.deductions if d.code == "restocking_fee_10pct"]) == 0


def test_unverified_defect_claim_escalates_not_trusted(seeded_db: Path):
    res = evaluate_eligibility(
        EligibilityInput(order_id="ORD-1019", requested_reason="defective"),
        db_path=seeded_db,
        reference_date=REF,
    )
    assert res.eligibility_status == "escalate_review"
    assert res.final_refund_paise == 0
    assert "POL-FRD-04 §2.2" in res.policy_references


def test_warranty_escalation_past_return_window(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1020"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "escalate_warranty"
    assert res.required_next_action == "escalate_warranty_desk"
    assert "POL-WAR-05 §1.1" in res.policy_references


def test_fraud_hold_overrides_eligibility(seeded_db: Path):
    res = evaluate_eligibility(EligibilityInput(order_id="ORD-1023"), db_path=seeded_db, reference_date=REF)
    assert res.eligibility_status == "escalate_review"
    assert "POL-FRD-04 §1.2" in res.policy_references


def test_regional_exception_only_with_transit_delay(seeded_db: Path):
    ne_delayed = evaluate_eligibility(EligibilityInput(order_id="ORD-1017"), db_path=seeded_db, reference_date=REF)
    jk_ondue = evaluate_eligibility(EligibilityInput(order_id="ORD-1018"), db_path=seeded_db, reference_date=REF)
    assert ne_delayed.eligibility_status == "eligible" and ne_delayed.return_window_days == 37
    assert jk_ondue.eligibility_status == "ineligible" and jk_ondue.return_window_days == 30
