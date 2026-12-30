"""Central configuration for OpsLedger V3.

All environment-driven settings live here. No secrets are hardcoded.
Business policy constants live here too so they stay synchronized with
the operational policy documents under backend/policies/documents/.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Paths
POLICIES_DIR = Path(__file__).resolve().parent / "policies" / "documents"
DEFAULT_DB_PATH = BASE_DIR / "data" / "opsledger.db"


def get_db_path() -> Path:
    raw = os.getenv("OPSL_DB_PATH", "").strip()
    if raw:
        return Path(raw)
    return DEFAULT_DB_PATH


def get_reference_date() -> date:
    """Return fixed test date if OPSL_REFERENCE_DATE is set, else today."""
    raw = os.getenv("OPSL_REFERENCE_DATE", "").strip()
    if raw:
        return date.fromisoformat(raw)
    return date.today()


# LLM Configuration (gemini-2.0-flash is retired; default to active gemini-3.5-flash-lite)
def get_gemini_api_key() -> str:
    return os.getenv("GEMINI_API_KEY", "").strip()


def get_gemini_model() -> str:
    return os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()


def get_llm_provider() -> str:
    return os.getenv("LLM_PROVIDER", "auto").strip().lower()


GEMINI_API_KEY = get_gemini_api_key()
GEMINI_MODEL = get_gemini_model()
LLM_PROVIDER = get_llm_provider()
GEMINI_TIMEOUT_SECONDS = float(os.getenv("GEMINI_TIMEOUT_SECONDS", "12.0"))
GEMINI_MAX_RETRIES = int(os.getenv("GEMINI_MAX_RETRIES", "2"))

# Configurable pricing estimate (USD per 1M tokens) — official Gemini 3.5 Flash-Lite global endpoint pricing
GEMINI_INPUT_PRICE_PER_1M = float(os.getenv("GEMINI_INPUT_PRICE_PER_1M", "0.30"))
GEMINI_OUTPUT_PRICE_PER_1M = float(os.getenv("GEMINI_OUTPUT_PRICE_PER_1M", "2.50"))

# Server, Session & Security
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if o.strip()
]
RATE_LIMIT_REQUESTS_PER_MIN = int(os.getenv("RATE_LIMIT_REQUESTS_PER_MIN", "60"))
MAX_AGENT_STEPS = int(os.getenv("MAX_AGENT_STEPS", "8"))
APPROVAL_TTL_SECONDS = int(os.getenv("APPROVAL_TTL_SECONDS", "900"))
SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "opsledger_session").strip()
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "86400"))  # 24 hours
DEFAULT_SESSION_ID = "SES-DEFAULT-LOCAL"
LEGACY_ARCHIVE_SESSION_ID = "SES-LEGACY-ARCHIVE"
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()

# Chaos Mode
CHAOS_ORDER_503 = "ORD-CHAOS-503"
CHAOS_ORDER_PARTIAL = "ORD-CHAOS-PARTIAL"
CHAOS_MAX_RETRIES = int(os.getenv("CHAOS_MAX_RETRIES", "3"))
CHAOS_BASE_BACKOFF_SECONDS = float(os.getenv("CHAOS_BASE_BACKOFF_SECONDS", "0.25"))

# Policy-backed deterministic rule constants (mirror POL-ADD-10 / POL-TIR-07 / POL-REG-06 / POL-WAR-05)
POLICY_RULES_VERSION = "2026-09-01.v3"
STANDARD_RETURN_WINDOW_DAYS = 30
PREMIUM_RETURN_WINDOW_DAYS = 30
ENTERPRISE_RETURN_WINDOW_DAYS = 45
NO_RESTOCK_WINDOW_DAYS = 14
LATE_RESTOCK_FEE_PCT = 10  # POL-ADD-10 §1.2 (replaces 15% from POL-RST-09 §1.1)
REGIONAL_TRANSIT_DELAY_GRACE_DAYS = 7  # POL-REG-06 §1.2
REGIONAL_GRACE_CODES = frozenset({"IN-NE", "IN-JK"})
SUPPORTED_REGIONS = frozenset({"IN-DL", "IN-MH", "IN-KA", "IN-TN", "IN-WB", "IN-GJ", "IN-TS", "IN-NE", "IN-JK"})
ELECTRONICS_WARRANTY_DAYS = 90  # POL-WAR-05 §1.1
FRAUD_VELOCITY_THRESHOLD = 3  # POL-FRD-04 §1.2

# Policy precedence weights (higher wins on conflict)
POLICY_PRECEDENCE = {
    "POL-ADD-10": 100,  # Dated Addendum (2026-09-01)
    "POL-FRD-04": 80,   # Fraud Escalation
    "POL-WAR-05": 70,   # Warranty
    "POL-REG-06": 70,   # Regional Exceptions
    "POL-TIR-07": 70,   # Account Tier Rules
    "POL-RST-09": 60,   # Restocking Fee Policy (partially superseded by POL-ADD-10)
    "POL-CAN-08": 60,   # Order Cancellation Policy
    "POL-REF-01": 50,   # General Refund Policy
    "POL-RET-02": 50,   # General Return Policy
    "POL-SHP-03": 50,   # Shipping and SLA Policy
}

# Permitted tool allowlist (LLM may only propose tools in this set)
PERMITTED_TOOLS = frozenset({"order_lookup", "eligibility_engine", "policy_retrieval"})
