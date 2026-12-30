"""Secure anonymous session management for visitor isolation (zero login required).

Each visitor receives a cryptographically random server-generated session token stored
in an HttpOnly cookie. All orders, refunds, approvals, conversations, escalations,
operation logs, and traces are isolated strictly per session on the backend.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Request, Response

from backend.config import (
    APP_ENV,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
)
from backend.database.db import get_connection, write_transaction
from backend.database.seed import seed_session

_SESSION_ID_RE = re.compile(r"^SES-[A-Za-z0-9_-]{12,64}$")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def generate_session_id() -> str:
    return f"SES-{secrets.token_urlsafe(24)}"


def is_valid_session_id(value: str | None) -> bool:
    return bool(value and _SESSION_ID_RE.match(value))


def cleanup_expired_sessions(db_path: Path | None = None) -> int:
    """Remove expired anonymous sessions (cascades cleanly to session-owned rows)."""
    now_iso = _now().isoformat()
    with write_transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso,))
        return cur.rowcount


def ensure_session(session_id: str, db_path: Path | None = None) -> bool:
    """Ensure session exists, is not expired, and has its isolated 31 seeded orders.

    Returns True if a brand-new session was created & seeded, False if existing.
    """
    now_dt = _now()
    now_iso = now_dt.isoformat()
    expires_iso = (now_dt + timedelta(seconds=SESSION_TTL_SECONDS)).isoformat()

    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT expires_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    finally:
        conn.close()

    if row is not None:
        exp = datetime.fromisoformat(row["expires_at"])
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if now_dt <= exp:
            # Slide expiration gently
            with write_transaction(db_path) as wconn:
                wconn.execute(
                    "UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE session_id = ?",
                    (now_iso, expires_iso, session_id),
                )
            return False
        # Expired -> delete old data & re-seed fresh
        with write_transaction(db_path) as wconn:
            wconn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    with write_transaction(db_path) as wconn:
        wconn.execute(
            """
            INSERT OR IGNORE INTO sessions (session_id, created_at, last_seen_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (session_id, now_iso, now_iso, expires_iso),
        )
    seed_session(session_id=session_id, db_path=db_path)
    return True


def _is_secure_cookie(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").lower()
    if proto == "https" or request.url.scheme == "https":
        return True
    return APP_ENV == "production"


def attach_session_cookie(request: Request, response: Response, session_id: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        httponly=True,
        samesite="lax",
        secure=_is_secure_cookie(request),
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )


def resolve_request_session(request: Request, response: Response, db_path: Path | None = None) -> str:
    """Read validated session cookie or mint a brand-new isolated session with cookie."""
    cleanup_expired_sessions(db_path=db_path)
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    if is_valid_session_id(cookie_val):
        sid = str(cookie_val)
        ensure_session(sid, db_path=db_path)
        attach_session_cookie(request, response, sid)
        return sid

    # Mint a fresh server-generated anonymous session (never trust arbitrary client IDs)
    sid = generate_session_id()
    ensure_session(sid, db_path=db_path)
    attach_session_cookie(request, response, sid)
    return sid


def reset_session_data(session_id: str, db_path: Path | None = None) -> int:
    """Safely wipe and re-seed ONLY the specified visitor's isolated demonstration environment."""
    if not is_valid_session_id(session_id):
        raise ValueError("Invalid session ID.")
    now_dt = _now()
    expires_iso = (now_dt + timedelta(seconds=SESSION_TTL_SECONDS)).isoformat()
    with write_transaction(db_path) as conn:
        # Cascade deletes all accounts, orders, shipments, refunds, approvals, ops, escalations, conversations for THIS session only
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM telemetry_events WHERE session_id = ?", (session_id,))
        conn.execute(
            """
            INSERT INTO sessions (session_id, created_at, last_seen_at, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (session_id, now_dt.isoformat(), now_dt.isoformat(), expires_iso),
        )
    return seed_session(session_id=session_id, db_path=db_path)
