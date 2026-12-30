"""SQLite database management, schema definition, and atomic transaction helpers.

All monetary values are stored as INTEGER paise (1 INR = 100 paise) to prevent
floating-point precision errors. All queries use parameterized placeholders.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from backend.config import get_db_path

# Process-level lock for serializing SQLite write transactions cleanly across threads
_WRITE_LOCK = threading.RLock()

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    email_masked TEXT NOT NULL,
    account_tier TEXT NOT NULL CHECK (account_tier IN ('standard', 'premium', 'enterprise')),
    region_code TEXT NOT NULL,
    prior_refund_count_90d INTEGER NOT NULL DEFAULT 0,
    fraud_flag INTEGER NOT NULL DEFAULT 0 CHECK (fraud_flag IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    product_name TEXT NOT NULL,
    product_category TEXT NOT NULL,
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise >= 0),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    discount_paise INTEGER NOT NULL DEFAULT 0 CHECK (discount_paise >= 0),
    delivery_charge_paise INTEGER NOT NULL DEFAULT 0 CHECK (delivery_charge_paise >= 0),
    actual_merchandise_paise INTEGER NOT NULL CHECK (actual_merchandise_paise >= 0),
    total_paid_paise INTEGER NOT NULL CHECK (total_paid_paise >= 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    purchase_date TEXT NOT NULL,
    delivery_date TEXT,
    return_reason TEXT NOT NULL DEFAULT 'none',
    issue_verification_status TEXT NOT NULL DEFAULT 'not_applicable'
        CHECK (issue_verification_status IN ('not_applicable', 'verified', 'unverified', 'rejected')),
    region_code TEXT NOT NULL,
    shipment_status TEXT NOT NULL
        CHECK (shipment_status IN ('processing', 'shipped', 'delivered', 'cancelled')),
    transit_delayed INTEGER NOT NULL DEFAULT 0 CHECK (transit_delayed IN (0, 1)),
    refund_status TEXT NOT NULL DEFAULT 'none'
        CHECK (refund_status IN ('none', 'pending_review', 'partially_refunded', 'refunded')),
    customer_notes TEXT NOT NULL DEFAULT '',
    is_chaos_order INTEGER NOT NULL DEFAULT 0 CHECK (is_chaos_order IN (0, 1)),
    chaos_scenario TEXT,
    FOREIGN KEY (account_id) REFERENCES accounts(account_id)
);

CREATE TABLE IF NOT EXISTS shipments (
    shipment_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE,
    carrier TEXT NOT NULL,
    tracking_number TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'shipped', 'delivered', 'cancelled')),
    shipped_date TEXT,
    delivered_date TEXT,
    cancelled_at TEXT,
    transit_delayed INTEGER NOT NULL DEFAULT 0 CHECK (transit_delayed IN (0, 1)),
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE,  -- DB-level guarantee: an order can NEVER be refunded twice!
    idempotency_key TEXT NOT NULL UNIQUE,
    approval_id TEXT,
    original_amount_paid_paise INTEGER NOT NULL CHECK (original_amount_paid_paise >= 0),
    restocking_fee_paise INTEGER NOT NULL DEFAULT 0 CHECK (restocking_fee_paise >= 0),
    non_refundable_delivery_paise INTEGER NOT NULL DEFAULT 0 CHECK (non_refundable_delivery_paise >= 0),
    other_deductions_paise INTEGER NOT NULL DEFAULT 0 CHECK (other_deductions_paise >= 0),
    total_deductions_paise INTEGER NOT NULL CHECK (total_deductions_paise >= 0),
    final_refund_paise INTEGER NOT NULL CHECK (final_refund_paise >= 0 AND final_refund_paise <= original_amount_paid_paise),
    refund_type TEXT NOT NULL CHECK (refund_type IN ('full', 'partial')),
    refund_status TEXT NOT NULL CHECK (refund_status IN ('completed', 'pending_reconciliation', 'failed', 'escalated')),
    applied_exemptions_json TEXT NOT NULL DEFAULT '[]',
    policy_references_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    requested_reason TEXT NOT NULL,
    expected_refund_paise INTEGER NOT NULL CHECK (expected_refund_paise >= 0),
    expected_total_deductions_paise INTEGER NOT NULL CHECK (expected_total_deductions_paise >= 0),
    order_state_fingerprint TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    breakdown_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'executed', 'invalidated', 'expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE TABLE IF NOT EXISTS operation_logs (
    op_id TEXT PRIMARY KEY,
    order_id TEXT,
    conversation_id TEXT,
    idempotency_key TEXT,
    operation_type TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    active_order_id TEXT,
    active_reason TEXT,
    pending_approval_id TEXT,
    messages_json TEXT NOT NULL DEFAULT '[]',
    last_trace_json TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telemetry_events (
    event_id TEXT PRIMARY KEY,
    conversation_id TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL,
    cost_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    return _connect(db_path or get_db_path())


@contextmanager
def write_transaction(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Atomic IMMEDIATE write transaction serialized with a process lock."""
    path = db_path or get_db_path()
    with _WRITE_LOCK:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or get_db_path()
    with _WRITE_LOCK:
        conn = _connect(path)
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()
    return path
