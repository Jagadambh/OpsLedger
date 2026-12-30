"""Tool 1: Session-Isolated Order Lookup.

Fetches order, account, shipment, and existing refund details from SQLite strictly
scoped to the caller's `session_id` using parameterized queries.
"""

from __future__ import annotations

from pathlib import Path

from backend.config import DEFAULT_SESSION_ID
from backend.database.db import get_connection
from backend.tools.schemas import (
    ExistingRefundRecord,
    OrderDetails,
    OrderLookupInput,
    OrderLookupOutput,
)


def lookup_order(
    inp: OrderLookupInput,
    db_path: Path | None = None,
    session_id: str = DEFAULT_SESSION_ID,
) -> OrderLookupOutput:
    """Look up a single order by validated order_id within `session_id`."""
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT
                o.*,
                a.customer_name,
                a.account_tier,
                a.prior_refund_count_90d,
                a.fraud_flag,
                s.tracking_number,
                s.carrier
            FROM orders o
            JOIN accounts a
              ON a.session_id = o.session_id AND a.account_id = o.account_id
            LEFT JOIN shipments s
              ON s.session_id = o.session_id AND s.order_id = o.order_id
            WHERE o.session_id = ? AND o.order_id = ?
            """,
            (session_id, inp.order_id),
        ).fetchone()

        if row is None:
            return OrderLookupOutput(
                found=False,
                order=None,
                error=f"Order '{inp.order_id}' was not found in the OpsLedger database.",
            )

        r_row = conn.execute(
            """
            SELECT refund_id, idempotency_key, original_amount_paid_paise,
                   total_deductions_paise, final_refund_paise, refund_type,
                   refund_status, reason, created_at
            FROM refunds
            WHERE session_id = ? AND order_id = ?
            """,
            (session_id, inp.order_id),
        ).fetchone()

        existing_refund = (
            ExistingRefundRecord(
                refund_id=r_row["refund_id"],
                idempotency_key=r_row["idempotency_key"],
                original_amount_paid_paise=int(r_row["original_amount_paid_paise"]),
                total_deductions_paise=int(r_row["total_deductions_paise"]),
                final_refund_paise=int(r_row["final_refund_paise"]),
                refund_type=r_row["refund_type"],
                refund_status=r_row["refund_status"],
                reason=r_row["reason"],
                created_at=r_row["created_at"],
            )
            if r_row is not None
            else None
        )

        details = OrderDetails(
            order_id=row["order_id"],
            account_id=row["account_id"],
            customer_name=row["customer_name"],
            account_tier=row["account_tier"],
            prior_refund_count_90d=int(row["prior_refund_count_90d"]),
            fraud_flag=bool(row["fraud_flag"]),
            product_name=row["product_name"],
            product_category=row["product_category"],
            unit_price_paise=int(row["unit_price_paise"]),
            quantity=int(row["quantity"]),
            discount_paise=int(row["discount_paise"]),
            delivery_charge_paise=int(row["delivery_charge_paise"]),
            actual_merchandise_paise=int(row["actual_merchandise_paise"]),
            total_paid_paise=int(row["total_paid_paise"]),
            currency=row["currency"],
            purchase_date=row["purchase_date"],
            delivery_date=row["delivery_date"],
            return_reason=row["return_reason"],
            issue_verification_status=row["issue_verification_status"],
            region_code=row["region_code"],
            shipment_status=row["shipment_status"],
            transit_delayed=bool(row["transit_delayed"]),
            refund_status=row["refund_status"],
            customer_notes_untrusted=row["customer_notes"] or "",
            is_chaos_order=bool(row["is_chaos_order"]),
            chaos_scenario=row["chaos_scenario"],
            tracking_number=row["tracking_number"],
            carrier=row["carrier"],
            existing_refund=existing_refund,
        )
        return OrderLookupOutput(found=True, order=details)
    finally:
        conn.close()
