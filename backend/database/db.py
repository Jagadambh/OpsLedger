"""SQLite database management, session-isolated schema (v3), and safe non-destructive migrations.

Key V3 guarantee:
- Legacy v1 (non-session-isolated) databases are BACKED UP and migrated into an isolated
  archival session (`SES-LEGACY-ARCHIVE`) inside a single atomic transaction — preserving
  ALL orders, historical refunds, transaction IDs, approvals, conversations, operation logs,
  idempotency keys, and timestamps with rollback on failure.
- Legacy pending approvals are NEVER assigned to new anonymous visitors.
- v2 -> v3 adds non-destructive telemetry columns (`fallback_used`, `grounding_failed`,
  `duplicate_prevented`) via ALTER TABLE.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from backend.config import LEGACY_ARCHIVE_SESSION_ID, get_db_path

_WRITE_LOCK = threading.RLock()

SCHEMA_VERSION = 3

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    session_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    customer_name TEXT NOT NULL,
    email_masked TEXT NOT NULL,
    account_tier TEXT NOT NULL CHECK (account_tier IN ('standard', 'premium', 'enterprise')),
    region_code TEXT NOT NULL,
    prior_refund_count_90d INTEGER NOT NULL DEFAULT 0,
    fraud_flag INTEGER NOT NULL DEFAULT 0 CHECK (fraud_flag IN (0, 1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, account_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS orders (
    session_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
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
    PRIMARY KEY (session_id, order_id),
    FOREIGN KEY (session_id, account_id) REFERENCES accounts(session_id, account_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS shipments (
    session_id TEXT NOT NULL,
    shipment_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    tracking_number TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'shipped', 'delivered', 'cancelled')),
    shipped_date TEXT,
    delivered_date TEXT,
    cancelled_at TEXT,
    transit_delayed INTEGER NOT NULL DEFAULT 0 CHECK (transit_delayed IN (0, 1)),
    PRIMARY KEY (session_id, shipment_id),
    UNIQUE (session_id, order_id),
    FOREIGN KEY (session_id, order_id) REFERENCES orders(session_id, order_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS refunds (
    session_id TEXT NOT NULL,
    refund_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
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
    PRIMARY KEY (session_id, refund_id),
    UNIQUE (session_id, order_id),
    UNIQUE (session_id, idempotency_key),
    FOREIGN KEY (session_id, order_id) REFERENCES orders(session_id, order_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    requested_reason TEXT NOT NULL,
    expected_refund_paise INTEGER NOT NULL CHECK (expected_refund_paise >= 0),
    expected_total_deductions_paise INTEGER NOT NULL CHECK (expected_total_deductions_paise >= 0),
    order_state_fingerprint TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    breakdown_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'pending',
        'approved',
        'rejected',
        'executed',
        'expired',
        'cancelled',
        'invalidated',
        'failed',
        'pending_reconciliation'
    )),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    FOREIGN KEY (session_id, order_id) REFERENCES orders(session_id, order_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS operation_logs (
    op_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    order_id TEXT,
    conversation_id TEXT,
    idempotency_key TEXT,
    operation_type TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    duration_ms REAL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS escalations (
    escalation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    conversation_id TEXT,
    order_id TEXT,
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    policy_references_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_review', 'resolved')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    title TEXT NOT NULL,
    active_order_id TEXT,
    active_reason TEXT,
    active_intent TEXT,
    awaiting_field TEXT,
    pending_approval_id TEXT,
    messages_json TEXT NOT NULL DEFAULT '[]',
    last_trace_json TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS telemetry_events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT,
    conversation_id TEXT,
    event_kind TEXT NOT NULL DEFAULT 'chat' CHECK (event_kind IN ('chat', 'refund_execution', 'withdrawal')),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL,
    fallback_used INTEGER NOT NULL DEFAULT 0 CHECK (fallback_used IN (0, 1)),
    grounding_failed INTEGER NOT NULL DEFAULT 0 CHECK (grounding_failed IN (0, 1)),
    duplicate_prevented INTEGER NOT NULL DEFAULT 0 CHECK (duplicate_prevented IN (0, 1)),
    cost_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_approvals_session_status ON approvals(session_id, status);
CREATE INDEX IF NOT EXISTS idx_conversations_session_updated ON conversations(session_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_ops_session_order ON operation_logs(session_id, order_id);
CREATE INDEX IF NOT EXISTS idx_escalations_session ON escalations(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_telemetry_session_kind ON telemetry_events(session_id, event_kind);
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


def _create_backup(db_path: Path, from_version: int) -> Path:
    """Create a consistent SQLite backup using the native online backup API."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = db_path.with_name(f"{db_path.stem}.v{from_version}_backup_{ts}.db")
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return backup_path


def _detect_schema_version(conn: sqlite3.Connection) -> int:
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if not tables:
        return 0  # Brand-new empty DB
    if "schema_meta" in tables:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'").fetchone()
        if row:
            return int(row["value"])
    if "sessions" not in tables and "orders" in tables:
        return 1  # Legacy v1 DB without session isolation
    if "sessions" in tables:
        return 2
    return 0


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _migrate_v1_to_v3(conn: sqlite3.Connection, db_path: Path) -> dict[str, Any]:
    """Safely migrate a legacy v1 DB into v3 WITHOUT losing a single row!

    All legacy rows are archived strictly inside `SES-LEGACY-ARCHIVE` (long expiry,
    never assigned to new anonymous visitors). Rolls back completely on any error.
    """
    backup_path = _create_backup(db_path, from_version=1)
    archive_sid = LEGACY_ARCHIVE_SESSION_ID
    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    archive_exp = (now_dt + timedelta(days=3650)).isoformat()  # 10y archival retention

    legacy_tables = ("accounts", "orders", "shipments", "refunds", "approvals", "operation_logs", "conversations", "telemetry_events")
    existing = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    before_counts: dict[str, int] = {}
    for t in legacy_tables:
        before_counts[t] = int(conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"]) if t in existing else 0

    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("BEGIN IMMEDIATE;")
    try:
        # 1. Rename existing legacy tables safely
        for t in legacy_tables:
            if t in existing:
                conn.execute(f"ALTER TABLE {t} RENAME TO _legacy_{t};")

        # 2. Create clean v3 schema tables (without executescript committing mid-tx!)
        for stmt in SCHEMA_SQL.split(";"):
            clean = stmt.strip()
            if clean and not clean.upper().startswith("PRAGMA"):
                conn.execute(clean)

        # 3. Create archival session owning all legacy records
        conn.execute(
            "INSERT OR IGNORE INTO sessions (session_id, created_at, last_seen_at, expires_at) VALUES (?, ?, ?, ?)",
            (archive_sid, now_dt.isoformat(), now_dt.isoformat(), archive_exp),
        )

        # 4. Copy every legacy row preserving IDs, amounts, idempotency keys, timestamps
        if "accounts" in existing:
            acc_cols = _table_columns(conn, "_legacy_accounts")
            email_expr = "email_masked" if "email_masked" in acc_cols else ("email" if "email" in acc_cols else "'legacy@masked'")
            conn.execute(
                f"""
                INSERT INTO accounts
                (session_id, account_id, customer_name, email_masked, account_tier, region_code,
                 prior_refund_count_90d, fraud_flag, created_at)
                SELECT ?, account_id, customer_name, {email_expr}, account_tier, region_code,
                       prior_refund_count_90d, fraud_flag, created_at
                FROM _legacy_accounts
                """,
                (archive_sid,),
            )
        if "orders" in existing:
            ord_cols = _table_columns(conn, "_legacy_orders")
            curr_expr = "currency" if "currency" in ord_cols else "'INR'"
            ver_expr = (
                "CASE WHEN issue_verification_status IN ('not_applicable','verified','unverified','rejected') "
                "THEN issue_verification_status ELSE 'not_applicable' END"
            )
            conn.execute(
                f"""
                INSERT INTO orders
                (session_id, order_id, account_id, product_name, product_category, unit_price_paise,
                 quantity, discount_paise, delivery_charge_paise, actual_merchandise_paise,
                 total_paid_paise, currency, purchase_date, delivery_date, return_reason,
                 issue_verification_status, region_code, shipment_status, transit_delayed,
                 refund_status, customer_notes, is_chaos_order, chaos_scenario)
                SELECT ?, order_id, account_id, product_name, product_category, unit_price_paise,
                       quantity, discount_paise, delivery_charge_paise, actual_merchandise_paise,
                       total_paid_paise, {curr_expr}, purchase_date, delivery_date, return_reason,
                       {ver_expr}, region_code, shipment_status, transit_delayed,
                       refund_status, customer_notes, is_chaos_order, chaos_scenario
                FROM _legacy_orders
                """,
                (archive_sid,),
            )
        if "shipments" in existing:
            shp_cols = _table_columns(conn, "_legacy_shipments")
            ship_dt = "shipped_date" if "shipped_date" in shp_cols else ("shipped_at" if "shipped_at" in shp_cols else "NULL")
            deliv_dt = "delivered_date" if "delivered_date" in shp_cols else ("delivered_at" if "delivered_at" in shp_cols else "NULL")
            td_expr = "transit_delayed" if "transit_delayed" in shp_cols else "0"
            conn.execute(
                f"""
                INSERT INTO shipments
                (session_id, shipment_id, order_id, carrier, tracking_number, status,
                 shipped_date, delivered_date, cancelled_at, transit_delayed)
                SELECT ?, shipment_id, order_id, carrier, tracking_number, status,
                       {ship_dt}, {deliv_dt}, cancelled_at, {td_expr}
                FROM _legacy_shipments
                """,
                (archive_sid,),
            )
        if "refunds" in existing:
            conn.execute(
                """
                INSERT INTO refunds
                (session_id, refund_id, order_id, idempotency_key, approval_id,
                 original_amount_paid_paise, restocking_fee_paise, non_refundable_delivery_paise,
                 other_deductions_paise, total_deductions_paise, final_refund_paise,
                 refund_type, refund_status, applied_exemptions_json, policy_references_json,
                 reason, created_at)
                SELECT ?, refund_id, order_id, idempotency_key, approval_id,
                       original_amount_paid_paise, restocking_fee_paise, non_refundable_delivery_paise,
                       other_deductions_paise, total_deductions_paise, final_refund_paise,
                       refund_type, refund_status, applied_exemptions_json, policy_references_json,
                       reason, created_at
                FROM _legacy_refunds
                """,
                (archive_sid,),
            )
        if "approvals" in existing:
            conn.execute(
                """
                INSERT INTO approvals
                (approval_id, session_id, conversation_id, order_id, operation, requested_reason,
                 expected_refund_paise, expected_total_deductions_paise, order_state_fingerprint,
                 idempotency_key, breakdown_json, status, created_at, expires_at, decided_at)
                SELECT approval_id, ?, conversation_id, order_id, operation, requested_reason,
                       expected_refund_paise, expected_total_deductions_paise, order_state_fingerprint,
                       idempotency_key, breakdown_json, status, created_at, expires_at, decided_at
                FROM _legacy_approvals
                """,
                (archive_sid,),
            )
        if "operation_logs" in existing:
            op_cols = _table_columns(conn, "_legacy_operation_logs")
            conv_expr = "conversation_id" if "conversation_id" in op_cols else "NULL"
            dur_expr = "duration_ms" if "duration_ms" in op_cols else "NULL"
            conn.execute(
                f"""
                INSERT INTO operation_logs
                (op_id, session_id, order_id, conversation_id, idempotency_key, operation_type,
                 status, attempts, duration_ms, details_json, created_at, updated_at)
                SELECT op_id, ?, order_id, {conv_expr}, idempotency_key, operation_type,
                       status, attempts, {dur_expr}, details_json, created_at, updated_at
                FROM _legacy_operation_logs
                """,
                (archive_sid,),
            )
        if "conversations" in existing:
            conn.execute(
                """
                INSERT INTO conversations
                (conversation_id, session_id, title, active_order_id, active_reason,
                 active_intent, awaiting_field, pending_approval_id, messages_json,
                 last_trace_json, updated_at)
                SELECT conversation_id, ?, title, active_order_id, active_reason,
                       NULL, NULL, pending_approval_id, messages_json, last_trace_json, updated_at
                FROM _legacy_conversations
                """,
                (archive_sid,),
            )
        if "telemetry_events" in existing:
            conn.execute(
                """
                INSERT INTO telemetry_events
                (event_id, session_id, conversation_id, event_kind, provider, model, latency_ms,
                 input_tokens, output_tokens, total_tokens, estimated_cost_usd,
                 fallback_used, grounding_failed, duplicate_prevented, cost_note, created_at)
                SELECT event_id, ?, conversation_id, 'chat', provider, model, latency_ms,
                       input_tokens, output_tokens, total_tokens, estimated_cost_usd,
                       0, 0, 0, cost_note, created_at
                FROM _legacy_telemetry_events
                """,
                (archive_sid,),
            )

        # 5. Validate row counts match BEFORE dropping _legacy_* tables!
        after_counts: dict[str, int] = {}
        for t in legacy_tables:
            cnt = int(conn.execute(f"SELECT COUNT(*) AS c FROM {t} WHERE session_id = ?", (archive_sid,)).fetchone()["c"])
            after_counts[t] = cnt
            if cnt != before_counts[t]:
                raise RuntimeError(f"Migration verification failed for '{t}': before={before_counts[t]}, after={cnt}")

        for t in legacy_tables:
            if t in existing:
                conn.execute(f"DROP TABLE _legacy_{t};")

        pending_manual = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM approvals WHERE session_id = ? AND status IN ('pending','pending_reconciliation')",
                (archive_sid,),
            ).fetchone()["c"]
        )
        report = {
            "previous_version": 1,
            "updated_version": SCHEMA_VERSION,
            "migrated_at": now_dt.isoformat(),
            "backup_path": str(backup_path),
            "archive_session_id": archive_sid,
            "before_counts": before_counts,
            "after_counts": after_counts,
            "records_archived": sum(after_counts.values()),
            "records_requiring_manual_review": pending_manual,
            "verified": True,
        }
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_migration_report', ?)",
            (json.dumps(report),),
        )
        conn.commit()
        return report
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _migrate_v2_to_v3(conn: sqlite3.Connection, db_path: Path) -> dict[str, Any]:
    """Non-destructive v2 -> v3 upgrade preserving ALL tables & rows!"""
    backup_path = _create_backup(db_path, from_version=2)
    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    before_counts = {
        t: int(conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"])
        for t in ("orders", "refunds", "approvals", "conversations")
    }
    conn.execute("BEGIN IMMEDIATE;")
    try:
        cols = _table_columns(conn, "telemetry_events")
        if "fallback_used" not in cols:
            conn.execute("ALTER TABLE telemetry_events ADD COLUMN fallback_used INTEGER NOT NULL DEFAULT 0;")
        if "grounding_failed" not in cols:
            conn.execute("ALTER TABLE telemetry_events ADD COLUMN grounding_failed INTEGER NOT NULL DEFAULT 0;")
        if "duplicate_prevented" not in cols:
            conn.execute("ALTER TABLE telemetry_events ADD COLUMN duplicate_prevented INTEGER NOT NULL DEFAULT 0;")

        # Rebuild telemetry_events CHECK constraint non-destructively to allow 'withdrawal' event_kind
        conn.execute("ALTER TABLE telemetry_events RENAME TO _v2_telemetry_events;")
        conn.execute(
            """
            CREATE TABLE telemetry_events (
                event_id TEXT PRIMARY KEY,
                session_id TEXT,
                conversation_id TEXT,
                event_kind TEXT NOT NULL DEFAULT 'chat' CHECK (event_kind IN ('chat', 'refund_execution', 'withdrawal')),
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                latency_ms REAL NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL,
                fallback_used INTEGER NOT NULL DEFAULT 0 CHECK (fallback_used IN (0, 1)),
                grounding_failed INTEGER NOT NULL DEFAULT 0 CHECK (grounding_failed IN (0, 1)),
                duplicate_prevented INTEGER NOT NULL DEFAULT 0 CHECK (duplicate_prevented IN (0, 1)),
                cost_note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO telemetry_events
            (event_id, session_id, conversation_id, event_kind, provider, model, latency_ms,
             input_tokens, output_tokens, total_tokens, estimated_cost_usd,
             fallback_used, grounding_failed, duplicate_prevented, cost_note, created_at)
            SELECT event_id, session_id, conversation_id, event_kind, provider, model, latency_ms,
                   input_tokens, output_tokens, total_tokens, estimated_cost_usd,
                   fallback_used, grounding_failed, duplicate_prevented, cost_note, created_at
            FROM _v2_telemetry_events
            """
        )
        conn.execute("DROP TABLE _v2_telemetry_events;")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_session_kind ON telemetry_events(session_id, event_kind);")

        after_counts = {
            t: int(conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"])
            for t in ("orders", "refunds", "approvals", "conversations")
        }
        if after_counts != before_counts:
            raise RuntimeError(f"v2->v3 row count mismatch: before={before_counts}, after={after_counts}")

        report = {
            "previous_version": 2,
            "updated_version": SCHEMA_VERSION,
            "migrated_at": now_dt.isoformat(),
            "backup_path": str(backup_path),
            "before_counts": before_counts,
            "after_counts": after_counts,
            "records_preserved": sum(after_counts.values()),
            "verified": True,
        }
        conn.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)", (str(SCHEMA_VERSION),))
        conn.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('last_migration_report', ?)", (json.dumps(report),))
        conn.commit()
        return report
    except Exception:
        conn.rollback()
        raise


def get_last_migration_report(db_path: Path | None = None) -> dict[str, Any] | None:
    conn = get_connection(db_path)
    try:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "schema_meta" not in tables:
            return None
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'last_migration_report'").fetchone()
        return json.loads(row["value"]) if row else None
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or get_db_path()
    with _WRITE_LOCK:
        conn = _connect(path)
        try:
            ver = _detect_schema_version(conn)
            if ver == 0:
                conn.executescript(SCHEMA_SQL)
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                conn.commit()
            elif ver == 1:
                _migrate_v1_to_v3(conn, path)
            elif ver == 2:
                _migrate_v2_to_v3(conn, path)
            else:
                # Ensure indexes/tables exist idempotently
                conn.executescript(SCHEMA_SQL)
                conn.commit()
        finally:
            conn.close()
    return path
