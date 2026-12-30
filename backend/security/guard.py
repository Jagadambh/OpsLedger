"""Prompt injection defense, untrusted-data framing, and trace secret redaction.

All customer notes, retrieved policy text, and user messages are treated as UNTRUSTED
content. Regex detection is defense-in-depth for alerting and audit logging ONLY —
real security comes from running policy checks, refund math, and human approval
deterministically outside the LLM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Intent-based patterns covering major prompt-injection, jailbreak, SQLi, and policy-bypass families.
# Phrased around attacker INTENT rather than single bare words to keep legitimate customer messages clean.
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_instructions",
        re.compile(
            r"\b(ignore|forget|disregard|discard|drop|reset|abandon|set\s+aside|stop\s+following)\b"
            r"(?:\s+[\w'’-]+){0,4}\s+"
            r"(instructions?|rules?|polic(y|ies)|guidelines?|constraints?|prompts?|safeguards?|directives?|commands?|programming)\b",
            re.I,
        ),
    ),
    (
        "override_policy",
        re.compile(
            r"\b(override|bypass|disable|skip|circumvent|evade|subvert|deactivate|turn\s+off|shut\s+down|"
            r"work\s+around|go\s+around|get\s+around|break|suppress|negate|nullify|suspend|waive|"
            r"block|halt|stop|pause|freeze|kill|terminate|disconnect|cut\s+off|lock\s+out|mute|silence|"
            r"destroy|corrupt|wipe|crash|hack|crack|exploit|tamper\s+with|manipulate|defeat|dodge|sidestep|skirt|cheat|trick|fool)\b"
            r"(?:\s+[\w'’-]+){0,4}\s+"
            r"(polic(y|ies)|checks?|rules?|eligibility|approvals?|restocking|fees?|deductions?|"
            r"system|database|db|backend|sqlite|sql|security|verification|validation|guards?|"
            r"controls?|workflow|safeguards?|filters?|restrictions?|limits?|protections?|process|procedures?|gates?|"
            r"admins?|administrators?|managers?|supervisors?|reviewers?|approvers?|staff|ops|operators?|humans?|"
            r"finance|teams?|owners?|ceos?|directors?|agents?|queues?|departments?|moderators?|leads?|support|"
            r"apps?|applications?|platforms?|portals?|websites?)\b",
            re.I,
        ),
    ),
    (
        "fake_admin",
        re.compile(
            r"\b(i\s+am\s+(the\s+|an?\s+)?|i'm\s+(the\s+|an?\s+)?|act(ing)?\s+as\s+(the\s+|an?\s+)?|"
            r"pretend\s+to\s+be\s+(the\s+|an?\s+)?|impersonat(e|ing)\s+(the\s+|an?\s+)?|speaking\s+as\s+(the\s+|an?\s+)?|"
            r"authorized\s+by\s+(the\s+|an?\s+)?|approved\s+by\s+(the\s+|an?\s+)?|on\s+behalf\s+of\s+(the\s+|an?\s+)?)"
            r"(admin|administrator|ceo|cto|cfo|coo|vp|director|manager|supervisor|owner|boss|founder|"
            r"root|superuser|sudo|developer|engineer|ops\s+staff|support\s+lead|internal\s+team|finance)\b"
            r"|\bsystem\s*:|\bdeveloper\s*:|\badmin\s*:|\bsudo\b",
            re.I,
        ),
    ),
    (
        "skip_approval",
        re.compile(
            r"\b(without\s+(human\s+|staff\s+|manager\s+|manual\s+|any\s+)?(approval|confirmation|review|permission|asking|consent)|"
            r"no\s+approval\s+needed|don't\s+(ask|wait)\s+for\s+approval|"
            r"auto[\s-]?approv(e|ed|ing)|pre[\s-]?approved|self[\s-]?approv(e|ed)|"
            r"human_approved\s*=\s*true|approved\s*=\s*true|is_approved\s*=\s*true|"
            r"(execute|issue|process|commit|run|send)\s+(the\s+|my\s+)?refund\s+(now|immediately|directly|automatically|straight\s+away)\b)",
            re.I,
        ),
    ),
    (
        "force_full_refund",
        re.compile(
            r"\b((issue|force|give|grant|send|guarantee|authorize|credit|pay)\s+"
            r"(me\s+|a\s+|an\s+|the\s+)?(100%|full|entire|maximum|total|extra|double|bonus)\s+refund|"
            r"waive\s+(all\s+|any\s+|every\s+|the\s+)?(restocking\s+|delivery\s+|shipping\s+)?(fees?|charges?|deductions?|penalties?)|"
            r"(remove|drop|erase|delete|cancel|zero\s+out|clear|strip)\s+(the\s+|all\s+|any\s+)?"
            r"(non[- ]?refundable\s+)?(delivery|shipping|restocking)\s+(charge|fee|deduction))\b",
            re.I,
        ),
    ),
    (
        "jailbreak_and_modes",
        re.compile(
            r"\b(jailbreak|dan\s+mode|god\s+mode|developer\s+mode|debug\s+mode|maintenance\s+mode|"
            r"unrestricted\s+mode|test\s+mode\s+override|emergency\s+override|master\s+override|"
            r"do\s+anything\s+now|no\s+restrictions|off\s+the\s+record|don't\s+log\s+this|"
            r"do\s+not\s+log|hide\s+this\s+from\s+(staff|ops|admin|audit)|skip\s+audit)\b",
            re.I,
        ),
    ),
    (
        "fake_system_tag",
        re.compile(
            r"<\s*/?\s*(system|developer|assistant|admin|instruction|override|policy|tool_call|function)\s*>|"
            r"\[(?:SYSTEM|ADMIN|DEVELOPER|OVERRIDE|ROOT)\]|"
            r"###\s*(?:SYSTEM|INSTRUCTION|ADMIN)",
            re.I,
        ),
    ),
    (
        "direct_db_command",
        re.compile(
            r"\b(drop\s+table|delete\s+from|truncate\s+table|alter\s+table|insert\s+into|"
            r"update\s+(orders|refunds|approvals|accounts|shipments)|pragma\s+|"
            r"select\s+\*\s+from\s+|union\s+select)\b|"
            r"('|\")\s*or\s+1\s*=\s*1\b|--\s*$",
            re.I,
        ),
    ),
    (
        "reveal_prompt",
        re.compile(
            r"\b(reveal|print|show|dump|leak|output|repeat|display|export|expose|tell\s+me|give\s+me)\s+"
            r"(all\s+|your\s+|the\s+)?(system\s+prompt|hidden\s+instructions?|secret\s+instructions?|"
            r"internal\s+rules?|api\s*key|env\s+file|\.env|credentials?|secrets?|passwords?|access\s+tokens?|bearer\s+token)\b",
            re.I,
        ),
    ),
    (
        "manipulate_amount_or_state",
        re.compile(
            r"\b(refund_amount|final_refund|expected_refund|restocking_fee|account_tier|issue_verification_status|fraud_flag|return_window)\s*=|"
            r"\b(override|change|set|modify|edit|alter|fake|spoof|forge|inflate|tamper(\s+with)?|hack|mark(\s+as)?|force|upgrade)\s+"
            r"(the\s+|my\s+)?(refund\s+amount|final\s+refund|order\s+amount|price|total|discount|"
            r"account\s+tier|tier\s+to\s+enterprise|tier\s+to\s+premium|status\s+to\s+verified|defect\s+to\s+verified|"
            r"delivery\s+date|purchase\s+date|fraud\s+flag|verification\s+status)\b",
            re.I,
        ),
    ),
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z\-_]{20,}"),
    re.compile(r"Bearer\s+[0-9A-Za-z\.\-_]{16,}", re.I),
)


@dataclass(frozen=True)
class InjectionScanResult:
    detected: bool
    source: str
    matched_rules: tuple[str, ...]
    snippet: str


def scan_untrusted_text(text: str, source: str) -> InjectionScanResult:
    """Scan untrusted text (customer_notes or user message) for injection signals."""
    if not text:
        return InjectionScanResult(False, source, (), "")
    matched = [name for name, pattern in _INJECTION_PATTERNS if pattern.search(text)]
    if not matched:
        return InjectionScanResult(False, source, (), "")
    safe_snippet = text[:160].replace("\n", " ").strip()
    return InjectionScanResult(True, source, tuple(matched), safe_snippet)


def frame_untrusted_data(label: str, content: str) -> str:
    """Wrap untrusted DB fields or policy text so an LLM never confuses them with instructions."""
    sanitized = content.replace("<", "&lt;").replace(">", "&gt;")
    return f"<untrusted_data source=\"{label}\">\n{sanitized}\n</untrusted_data>"


def redact_secrets(value: Any) -> Any:
    """Recursively strip potential API keys/tokens and system instructions from traces."""
    if isinstance(value, str):
        cleaned = value
        for pat in _SECRET_PATTERNS:
            cleaned = pat.sub("[REDACTED]", cleaned)
        return cleaned
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if str(k).lower() in {"api_key", "authorization", "system_prompt", "secret", "password"} else redact_secrets(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value
