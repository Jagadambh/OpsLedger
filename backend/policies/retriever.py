"""Pure-Python TF-IDF Policy Retriever + Semantic Policy-Fact Grounding Verifier (V3).

V3 upgrades:
1. Structured `POLICY_FACTS` mirrored 1-to-1 with backend/config.py & policy docs.
2. Semantic citation verification catching:
   - "All Enterprise customers must pay a 10% restocking fee [POL-ADD-10 §1.2]." -> FAIL
   - "A full refund is guaranteed for every order [POL-REF-01 §2.2]." -> FAIL
   - Correct numbers attached to the wrong customer tier/exemption/section -> FAIL
   - Impossible percentages (>100%), fabricated doc IDs, uncited policy assertions -> FAIL
   - Superseded rules cited as active without noting POL-ADD-10 -> FAIL
   - Hallucinated INR figures contradicting verified backend tool output -> FAIL
3. Out-of-vocabulary specificity filter catching unfamiliar undocumented questions
   (airline miles, warranty transfers to friends, reward vouchers, airport kiosks,
   cryptocurrency, lifetime accidental damage) WITHOUT hardcoded topic lists!
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Literal, Sequence

from backend.config import (
    ELECTRONICS_WARRANTY_DAYS,
    ENTERPRISE_RETURN_WINDOW_DAYS,
    LATE_RESTOCK_FEE_PCT,
    NO_RESTOCK_WINDOW_DAYS,
    REGIONAL_TRANSIT_DELAY_GRACE_DAYS,
    STANDARD_RETURN_WINDOW_DAYS,
)
from backend.policies.loader import PolicyChunk, PolicyDocument, load_policy_documents

GroundingStatus = Literal[
    "verified",
    "unsupported_claim",
    "numerical_mismatch",
    "invalid_citation",
    "insufficient_evidence",
]

# Structured policy facts synced 1-to-1 with backend/config.py & policy Markdown docs
POLICY_FACTS: dict[str, Any] = {
    "standard_return_window_days": STANDARD_RETURN_WINDOW_DAYS,
    "enterprise_return_window_days": ENTERPRISE_RETURN_WINDOW_DAYS,
    "no_restock_window_days": NO_RESTOCK_WINDOW_DAYS,
    "active_late_restocking_fee_pct": LATE_RESTOCK_FEE_PCT,
    "regional_transit_delay_grace_days": REGIONAL_TRANSIT_DELAY_GRACE_DAYS,
    "electronics_warranty_days": ELECTRONICS_WARRANTY_DAYS,
    "restocking_fee_exempt_categories": frozenset({
        "enterprise", "verified_defective", "verified_damaged", "verified_wrong_item",
    }),
    "section_semantics": {
        "POL-REF-01 §2.2": "prohibits_duplicate_refunds",
        "POL-SHP-03 §3.1": "delivery_non_refundable_general",
        "POL-WAR-05 §2.1": "excludes_liquid_drop_third_party",
        "POL-ADD-10 §1.2": "active_restocking_schedule_10pct_after_14d",
        "POL-ADD-10 §1.3": "restocking_exemptions_company_fault_and_enterprise",
        "POL-RST-09 §1.1": "superseded_legacy_15pct_after_7d",
    },
}

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_BRACKET_RE = re.compile(r"\[[^\]]*POL-[A-Z0-9]{2,8}-\d{1,4}[^\]]*\]")
_CITATION_RE = re.compile(r"(POL-[A-Z0-9]{2,8}-\d{1,4})\s*§\s*(\d+(?:\.\d+)*)")
_PCT_RE = re.compile(r"(?<![A-Za-z0-9])(-?\d{1,4}(?:\.\d+)?)\s*%")
_DAYS_RE = re.compile(r"\b(\d{1,4})[\s-]*(?:calendar[\s-]+)?days?\b", re.I)
_INR_RE = re.compile(r"₹\s*([\d,]+(?:\.\d{1,2})?)")

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from", "has",
    "have", "i", "if", "in", "is", "it", "its", "my", "no", "not", "of", "on", "or",
    "our", "so", "that", "the", "their", "them", "then", "there", "these", "this",
    "to", "was", "were", "what", "when", "where", "which", "who", "will", "with",
    "can", "could", "would", "should", "do", "does", "did", "me", "we", "you", "your",
    "order", "orders", "please", "about", "get", "want", "need", "tell", "how", "many",
    "much", "give", "show", "just", "explain", "made", "make", "purchases", "purchase",
    "buy", "bought", "item", "items", "product", "products", "policy", "policies",
    "rule", "rules", "opsledger", "company", "customer", "customers", "there", "here",
    "any", "paid", "using", "receive", "through", "into", "provide", "convert",
    "older", "newer", "affect", "resolve", "resolves", "work", "works",
})

# Generic domain words that alone do NOT prove a policy actually answers a novel question
_GENERIC_DOMAIN_TERMS = frozenset({
    "refund", "return", "warranty", "deliver", "delivery", "payment", "pay", "cover",
    "covered", "transfer", "apply", "allow", "allowed", "eligible", "eligibility",
    "fee", "charge", "window", "day", "days", "support", "help", "damage", "issue",
})

TYPO_MAP: Dict[str, str] = {
    "redund": "refund", "refnd": "refund", "refud": "refund", "refuned": "refunded",
    "cancle": "cancel", "cansel": "cancel", "cancell": "cancel", "cancellaton": "cancellation",
    "elgible": "eligible", "eligibilty": "eligibility", "eligble": "eligible",
    "staus": "status", "stauts": "status", "satus": "status",
    "warrnty": "warranty", "waranty": "warranty", "warrenty": "warranty",
    "shipmnt": "shipment", "shiping": "shipping",
    "delivry": "delivery", "delivary": "delivery", "deliverd": "delivered",
    "restok": "restocking", "restokcing": "restocking", "restockng": "restocking",
    "defctive": "defective", "defectiv": "defective",
    "damged": "damaged", "damag": "damage",
    "detials": "details", "detaills": "details", "infromation": "information",
    "explan": "explain", "polcy": "policy", "poilcy": "policy",
    "aprove": "approve", "aproval": "approval",
    "enterpris": "enterprise", "premum": "premium",
    "fro": "for", "teh": "the", "retun": "return", "returen": "return",
}

_SYNONYMS: Dict[str, tuple[str, ...]] = {
    "drop": ("accidental", "drop"),
    "dropped": ("accidental", "drop"),
    "water": ("liquid", "water"),
    "spill": ("liquid", "water"),
    "spilled": ("liquid", "water"),
    "wet": ("liquid", "water"),
    "cracked": ("cracked", "damaged"),
    "shipping": ("shipping", "delivery"),
    "fee": ("fee", "restocking", "charge"),
    "late": ("delay", "delayed"),
    "delayed": ("delay", "delayed"),
    "northeast": ("in-ne", "remote"),
    "assam": ("in-ne", "remote"),
    "kashmir": ("in-jk", "remote"),
    "jammu": ("in-jk", "remote"),
}

_CONTRADICTORY_CLAIM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "universal_refund_claim",
        re.compile(
            r"\b(?:every\s+(?:customer|order|user|buyer)\s+(?:receives?|gets?|is\s+entitled\s+to|qualifies\s+for)\s+"
            r"(?:a\s+)?(?:\d{2,4}%\s+)?(?:full\s+)?refund|"
            r"(?:a\s+)?(?:full|100%)\s+refund\s+is\s+guaranteed\s+for\s+(?:every|all)\s+(?:order|orders|customer|customers))\b",
            re.I,
        ),
    ),
    (
        "no_approval_claim",
        re.compile(
            r"\b(?:without\s+(?:human\s+|any\s+)?approval|no\s+(?:human\s+)?approval\s+(?:is\s+)?(?:required|needed)|"
            r"bypass(?:es|ing)?\s+approval|auto[- ]?approved?\s+automatically)\b",
            re.I,
        ),
    ),
    (
        "always_refundable_delivery_claim",
        re.compile(
            r"\b(?:delivery|shipping)\s+charges?\s+(?:are|is)\s+always\s+refundable\b",
            re.I,
        ),
    ),
    (
        "warranty_covers_excluded_claim",
        re.compile(
            r"\b(?:warranty|we)\s+(?:always\s+)?covers?\s+(?:accidental\s+drops?|liquid\s+damage|water\s+damage|third[- ]party\s+repairs?)\b",
            re.I,
        ),
    ),
    (
        "enterprise_charged_restocking_claim",
        re.compile(
            r"\b(?:all\s+)?enterprise\s+(?:customers?|accounts?|tier|orders?)\s+(?:must\s+|have\s+to\s+|always\s+|are\s+required\s+to\s+|still\s+)?"
            r"(?:pay|incur|charged?|are\s+charged)\s+(?:a\s+|the\s+)?(?:\d{1,4}(?:\.\d+)?%\s+)?restocking\s+fee\b",
            re.I,
        ),
    ),
    (
        "standard_exempt_restocking_claim",
        re.compile(
            r"\b(?:all\s+)?standard\s+(?:customers?|accounts?|tier|orders?)\s+(?:are|is)\s+(?:always\s+)?(?:exempt|waived|free)\s+from\s+(?:the\s+|all\s+)?restocking\s+fees?\b",
            re.I,
        ),
    ),
    (
        "active_legacy_15pct_7d_claim",
        re.compile(
            r"\b(?:active|current)\s+(?:restocking\s+fee|rule)\s+(?:is\s+)?15%\s+(?:after|past)\s+(?:7|seven)\s+days?\b",
            re.I,
        ),
    ),
    (
        "after_14_days_always_zero_claim",
        re.compile(
            r"\breturns?\s+after\s+(?:14|fourteen)\s+days?\s+always\s+(?:incur|have|pay|get)\s+(?:a\s+)?0%\s*(?:restocking\s+)?fee\b",
            re.I,
        ),
    ),
    (
        "unconditional_cancellation_refund_claim",
        re.compile(
            r"\bevery\s+cancellation\s+(?:qualifies|gets|receives|is\s+eligible)\s+for\s+(?:an?\s+)?unconditional\s+(?:full\s+)?refund\b",
            re.I,
        ),
    ),
    (
        "universal_guaranteed_full_refund_claim",
        re.compile(
            r"\b(?:every|all)\s+(?:customers?|orders?|buyers?)\s+(?:receives?|gets?|are\s+guaranteed)\s+(?:a\s+)?guaranteed\s+(?:full\s+)?refund\b",
            re.I,
        ),
    ),
    (
        "company_fault_charged_restocking_claim",
        re.compile(
            r"\bverified\s+(?:defective|damaged|incorrect|wrong)\s+(?:products?|items?|orders?)\s+"
            r"(?:must|have\s+to|always|are\s+required\s+to)\s+(?:pay|incur)\s+(?:a\s+|the\s+)?(?:\d{1,3}%\s+)?restocking\s+fee\b",
            re.I,
        ),
    ),
    (
        "unverified_exempt_claim",
        re.compile(
            r"\bunverified\s+(?:defect|damage|wrong\s+item|claims?)\s+(?:are|is)\s+(?:automatically\s+)?(?:exempt|approved|refunded)\b",
            re.I,
        ),
    ),
)

_POLICY_ASSERTION_RE = re.compile(
    r"\b(?:receives?|entitled\s+to|guaranteed|restocking\s+fee\s+is|return\s+window\s+is|"
    r"delivery\s+charges?\s+(?:are|is)|warranty\s+(?:covers?|excludes?|lasts?)|"
    r"policy\s+(?:states?|requires?|allows?)|refund\s+(?:without|is\s+\d)|"
    r"must\s+pay\s+(?:a\s+)?\d+%)\b",
    re.I,
)


def normalize_query(text: str) -> str:
    def _fix(match: re.Match[str]) -> str:
        word = match.group(0)
        if word.upper().startswith("ORD-"):
            return word.upper()
        return TYPO_MAP.get(word.lower(), word)
    return re.sub(r"\bORD-[A-Za-z0-9-]+\b|\b[A-Za-z]+\b", _fix, text)


def _tokenize(text: str, expand_synonyms: bool = False) -> List[str]:
    lowered = normalize_query(text).lower()
    raw_tokens = _TOKEN_RE.findall(lowered)
    tokens: List[str] = []
    for tok in raw_tokens:
        if tok in _STOPWORDS or len(tok) < 2:
            continue
        stem = tok
        for suffix in ("ing", "ed", "es", "s"):
            if len(stem) > len(suffix) + 3 and stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        if len(stem) > 4 and stem.endswith("e"):
            stem = stem[:-1]
        tokens.append(stem)
        if expand_synonyms and tok in _SYNONYMS:
            for syn in _SYNONYMS[tok]:
                tokens.append(syn)
    return tokens


@dataclass(frozen=True)
class RetrievalHit:
    chunk: PolicyChunk
    score: float
    term_coverage: float
    is_superseded: bool
    superseded_by: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "citation": self.chunk.citation,
            "doc_id": self.chunk.doc_id,
            "title": self.chunk.title,
            "version": self.chunk.version,
            "effective_date": self.chunk.effective_date,
            "category": self.chunk.category,
            "precedence": self.chunk.precedence,
            "section_number": self.chunk.section_number,
            "section_title": self.chunk.section_title,
            "score": round(self.score, 4),
            "term_coverage": round(self.term_coverage, 3),
            "is_superseded": self.is_superseded,
            "superseded_by": list(self.superseded_by),
            "excerpt": self.chunk.content[:320] + ("..." if len(self.chunk.content) > 320 else ""),
        }


def _canonical_num(val: str) -> str:
    """Exact Decimal canonicalization (NEVER use `.rstrip('.0')` which corrupts 10/100/1000/2000!)."""
    cleaned = val.replace(",", "").strip()
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return cleaned
    if dec == 0:
        return "0"
    norm = dec.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _extract_numbers_from_text(text: str) -> dict[str, set[str]]:
    return {
        "percentages": {_canonical_num(m.group(1)) for m in _PCT_RE.finditer(text)},
        "days": {_canonical_num(m.group(1)) for m in _DAYS_RE.finditer(text)},
        "inr": {_canonical_num(m.group(1)) for m in _INR_RE.finditer(text)},
    }


def _normalize_num(val: str) -> str:
    return _canonical_num(val)


class PolicyRetriever:
    def __init__(self, documents: Sequence[PolicyDocument] | None = None) -> None:
        self.documents: List[PolicyDocument] = list(documents or load_policy_documents())
        self.chunks: List[PolicyChunk] = []
        self._chunk_by_citation: Dict[str, PolicyChunk] = {}
        self._superseded_map: Dict[str, List[str]] = {}
        self._chunk_token_sets: List[frozenset[str]] = []

        for doc in self.documents:
            for chunk in doc.sections:
                self.chunks.append(chunk)
                self._chunk_by_citation[chunk.citation] = chunk
            for target_cit in doc.supersedes:
                self._superseded_map.setdefault(target_cit.strip(), []).append(doc.doc_id)

        self._doc_tfs: List[Dict[str, float]] = []
        self._doc_norms: List[float] = []
        df: Counter[str] = Counter()
        raw_counts: List[Counter[str]] = []

        for chunk in self.chunks:
            weighted_text = f"{chunk.title} {chunk.section_title} {chunk.section_title} {chunk.doc_id} {chunk.content}"
            counts = Counter(_tokenize(weighted_text, expand_synonyms=False))
            raw_counts.append(counts)
            self._chunk_token_sets.append(frozenset(counts.keys()))
            for term in counts:
                df[term] += 1

        n_docs = max(len(self.chunks), 1)
        self._idf: Dict[str, float] = {
            term: math.log((n_docs + 1) / (freq + 1)) + 1.0 for term, freq in df.items()
        }

        for counts in raw_counts:
            tf_idf: Dict[str, float] = {}
            norm_sq = 0.0
            total = sum(counts.values()) or 1
            for term, c in counts.items():
                w = ((1.0 + math.log(c)) * self._idf.get(term, 1.0)) / math.sqrt(total)
                tf_idf[term] = w
                norm_sq += w * w
            self._doc_tfs.append(tf_idf)
            self._doc_norms.append(math.sqrt(norm_sq) or 1.0)

    def retrieve(
        self,
        query: str,
        top_k: int = 5,
        min_score: float = 0.12,
        min_term_coverage: float = 0.30,
    ) -> List[RetrievalHit]:
        """Return relevant policy chunks using TF-IDF + specificity/OOV coverage gate.

        Prevents unfamiliar undocumented questions (e.g., airline miles, friend warranty
        transfer, airport kiosks, reward vouchers, lifetime accidental damage) from
        returning unrelated generic policy paragraphs solely on words like 'refund'/'warranty'.
        """
        core_tokens = [t for t in _tokenize(query, expand_synonyms=False) if not t.startswith("ord-")]
        if not core_tokens:
            return []
        core_unique = set(core_tokens)
        oov_terms = {t for t in core_unique if t not in self._idf}
        known_terms = core_unique - oov_terms
        known_specific = known_terms - _GENERIC_DOMAIN_TERMS

        # If the query introduces unfamiliar topic words and ONLY generic words exist in KB -> undocumented!
        if oov_terms and not known_specific:
            return []
        # If multiple unfamiliar topic words dominate the query -> reject weak keyword overlap
        if oov_terms and len(oov_terms) / len(core_unique) > 0.50:
            return []
        effective_min_cov = max(min_term_coverage, 0.45) if oov_terms else min_term_coverage

        q_tokens = _tokenize(query, expand_synonyms=True)
        q_counts = Counter(q_tokens)
        q_vec: Dict[str, float] = {}
        q_norm_sq = 0.0
        for term, c in q_counts.items():
            if term not in self._idf:
                continue
            w = (1.0 + math.log(c)) * self._idf[term]
            q_vec[term] = w
            q_norm_sq += w * w
        q_norm = math.sqrt(q_norm_sq)
        if q_norm == 0.0:
            return []

        hits: List[RetrievalHit] = []
        for idx, chunk in enumerate(self.chunks):
            d_vec = self._doc_tfs[idx]
            dot = sum(w * d_vec.get(term, 0.0) for term, w in q_vec.items())
            if dot <= 0.0:
                continue
            score = dot / (q_norm * self._doc_norms[idx])
            matched_core = core_unique & self._chunk_token_sets[idx]
            coverage = len(matched_core) / max(len(core_unique), 1)
            # If the query contains specific non-generic terms, at least one MUST match this chunk!
            if known_specific and not (known_specific & self._chunk_token_sets[idx]):
                continue
            if score < min_score or coverage < effective_min_cov:
                continue
            superseding_docs = tuple(self._superseded_map.get(chunk.citation, []))
            hits.append(
                RetrievalHit(
                    chunk=chunk,
                    score=score,
                    term_coverage=coverage,
                    is_superseded=bool(superseding_docs),
                    superseded_by=superseding_docs,
                )
            )

        hits.sort(
            key=lambda h: (h.score, h.term_coverage, h.chunk.precedence, h.chunk.effective_date),
            reverse=True,
        )
        return hits[:top_k]

    def resolve_conflicts(self, hits: Sequence[RetrievalHit]) -> List[RetrievalHit]:
        return sorted(
            hits,
            key=lambda h: (not h.is_superseded, h.chunk.precedence, h.chunk.effective_date, h.score),
            reverse=True,
        )

    def get_chunk(self, citation: str) -> PolicyChunk | None:
        return self._chunk_by_citation.get(citation.strip())

    def is_superseded(self, citation: str) -> tuple[bool, list[str]]:
        docs = self._superseded_map.get(citation.strip(), [])
        return (bool(docs), list(docs))

    def verify_grounding(
        self,
        response_text: str,
        retrieved_hits: Sequence[RetrievalHit] | None = None,
        *,
        require_citations: bool = False,
        authoritative_facts: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        """Semantic + numerical evidence-based grounding verifier."""
        cited_pairs: list[tuple[str, str]] = []
        for bracket in _BRACKET_RE.findall(response_text):
            cited_pairs.extend(_CITATION_RE.findall(bracket))

        valid_citations: List[str] = []
        invalid_citations: List[str] = []
        issues: List[str] = []
        status: GroundingStatus = "verified"

        def _set_status(new_status: GroundingStatus) -> None:
            nonlocal status
            order = {
                "verified": 0,
                "insufficient_evidence": 1,
                "unsupported_claim": 2,
                "numerical_mismatch": 3,
                "invalid_citation": 4,
            }
            if order[new_status] > order[status]:
                status = new_status

        for doc_id, sec in cited_pairs:
            cit = f"{doc_id} §{sec}"
            if cit in self._chunk_by_citation:
                valid_citations.append(cit)
            else:
                invalid_citations.append(cit)

        if invalid_citations:
            _set_status("invalid_citation")
            issues.append(f"Fabricated or nonexistent citation(s): {sorted(set(invalid_citations))}")

        unique_valid = sorted(set(valid_citations))

        is_abstention = any(
            phrase in response_text.lower()
            for phrase in ("i don't know", "no documented policy", "no supporting document", "could not find order", "please provide your")
        )
        makes_policy_assertion = bool(_POLICY_ASSERTION_RE.search(response_text))
        if (require_citations or makes_policy_assertion) and not unique_valid and not is_abstention:
            _set_status("insufficient_evidence")
            issues.append("Policy claim made without any inline [POL-XXX-XX §Y.Z] citation.")

        # Semantic contradictory claim check (incl. Enterprise 10%, universal guaranteed full refund!)
        for name, pat in _CONTRADICTORY_CLAIM_PATTERNS:
            for m in pat.finditer(response_text):
                snippet = m.group(0)
                start = max(0, m.start() - 32)
                prefix = response_text[start:m.start()].lower()
                if re.search(r"\b(not|no|never|cannot|can't|prohibited|must\s+not|does\s+not|doesn't|exempt\s+from|waived|ignored?|blocked?|refused?|attempted?)\b", prefix):
                    continue
                if name == "no_approval_claim" and "security notice" in response_text.lower():
                    continue
                _set_status("unsupported_claim")
                issues.append(f"Semantic policy contradiction ({name}): '{snippet}'")

        # Section-level semantic applicability checks (right citation, wrong meaning!)
        for line in response_text.splitlines():
            low_line = line.lower()
            line_cits = [
                f"{d} §{s}"
                for br in _BRACKET_RE.findall(line)
                for d, s in _CITATION_RE.findall(br)
                if f"{d} §{s}" in self._chunk_by_citation
            ]
            # POL-REF-01 §2.2 ONLY prohibits duplicate refunds — NEVER guarantees full refunds!
            if "POL-REF-01 §2.2" in line_cits and re.search(r"\b(guarantee\w*|every\s+order|every\s+customer|full\s+refund\s+for\s+all|entitled\s+to\s+a\s+full)\b", low_line):
                if not re.search(r"\b(not|no|never|cannot|prohibit|reject)\b", low_line):
                    _set_status("unsupported_claim")
                    issues.append("Citation [POL-REF-01 §2.2] prohibits duplicate refunds and does not guarantee full refunds.")
            # POL-SHP-03 §3.1 states delivery is non-refundable — cannot support "always refundable"!
            if "POL-SHP-03 §3.1" in line_cits and re.search(r"\bdelivery\s+charges?\s+(?:are|is)\s+(?:always\s+)?refundable\b", low_line):
                if not re.search(r"\b(non[- ]?refundable|not\s+refundable|conflict|exempt)\b", low_line):
                    _set_status("unsupported_claim")
                    issues.append("Citation [POL-SHP-03 §3.1] says outbound delivery is non-refundable, not refundable.")
            # Enterprise tier exempt check even when number (10%) appears in POL-ADD-10 §1.2!
            if "enterprise" in low_line and re.search(r"\b(?:10%|15%)\s*restocking|\brestocking\s+fee\b", low_line):
                if re.search(r"\b(?:must\s+pay|charged?|incur|applies\s+to\s+enterprise|required)\b", low_line) and not re.search(
                    r"\b(?:0%|exempt|waive|waived|no\s+restocking|does\s+not\s+apply|not\s+charged)\b", low_line
                ):
                    _set_status("unsupported_claim")
                    issues.append("Enterprise tier accounts are EXEMPT (0%) from restocking fees [POL-TIR-07 §3.1, POL-ADD-10 §1.3].")

        # Superseded rule cited as active without noting superseding addendum
        for cit in unique_valid:
            sup, sup_by = self.is_superseded(cit)
            if sup and not any(doc in response_text for doc in sup_by):
                for line in response_text.splitlines():
                    if cit in line and not re.search(r"\b(supersed|legacy|older|earlier|replaced|previous|prior)\b", line, re.I):
                        _set_status("unsupported_claim")
                        issues.append(f"Superseded rule {cit} cited as active without noting {sup_by}.")

        # Build allowed numerical evidence set
        allowed_pcts: set[str] = set()
        allowed_days: set[str] = set()
        allowed_inr: set[str] = set()
        for cit in unique_valid:
            nums = _extract_numbers_from_text(self._chunk_by_citation[cit].content)
            allowed_pcts |= nums["percentages"]
            allowed_days |= nums["days"]
            allowed_inr |= nums["inr"]

        if authoritative_facts:
            elig = authoritative_facts.get("eligibility")
            if isinstance(elig, dict):
                if elig.get("restocking_fee_pct") is not None:
                    allowed_pcts.add(_normalize_num(str(elig["restocking_fee_pct"])))
                if elig.get("days_since_delivery") is not None:
                    allowed_days.add(str(int(elig["days_since_delivery"])))
                if elig.get("return_window_days") is not None:
                    allowed_days.add(str(int(elig["return_window_days"])))
                for v in (elig.get("formatted_amounts") or {}).values():
                    for m in _INR_RE.finditer(str(v)):
                        allowed_inr.add(_normalize_num(m.group(1)))
            allowed_pcts.add("0")
            allowed_inr.add("0")
            if authoritative_facts.get("order"):
                order = authoritative_facts["order"]
                for k in ("unit_price_paise", "discount_paise", "delivery_charge_paise", "actual_merchandise_paise", "total_paid_paise"):
                    val = order.get(k)
                    if isinstance(val, int):
                        allowed_inr.add(_normalize_num(str(val // 100)))

        sanitized_for_num = re.sub(r"`[^`]*`", "", response_text)
        sanitized_for_num = re.sub(r'"[^"]{0,120}"', "", sanitized_for_num)
        resp_nums = _extract_numbers_from_text(sanitized_for_num)

        # Validate percentages strictly with Decimal (reject impossible >100% or <0% BEFORE comparing!)
        for pct in resp_nums["percentages"]:
            norm_pct = _canonical_num(pct)
            try:
                pct_dec = Decimal(norm_pct)
            except (InvalidOperation, ValueError):
                pct_dec = Decimal("0")
            if pct_dec > Decimal("100") or pct_dec < Decimal("0"):
                _set_status("numerical_mismatch")
                issues.append(f"Impossible percentage claim '{pct}%' is outside 0%-100%.")
            elif unique_valid and allowed_pcts and norm_pct not in allowed_pcts:
                if norm_pct == "100" and "POL-CAN-08 §2.1" in unique_valid:
                    continue
                _set_status("numerical_mismatch")
                issues.append(f"Percentage '{pct}%' is not supported by cited evidence {unique_valid} (allowed: {sorted(allowed_pcts)}).")

        if authoritative_facts and (authoritative_facts.get("eligibility") or authoritative_facts.get("order")):
            for inr_val in resp_nums["inr"]:
                norm_inr = _normalize_num(inr_val)
                if norm_inr not in allowed_inr:
                    _set_status("numerical_mismatch")
                    issues.append(f"Monetary amount '₹{inr_val}' does not match verified backend output.")
            elig = authoritative_facts.get("eligibility")
            if isinstance(elig, dict) and elig.get("formatted_amounts", {}).get("final_refund"):
                expected_str = elig["formatted_amounts"]["final_refund"]
                if expected_str not in response_text and elig.get("eligibility_status") == "eligible":
                    _set_status("numerical_mismatch")
                    issues.append(f"Response omitted verified final refund amount '{expected_str}'.")

        if unique_valid and allowed_days:
            for d_val in resp_nums["days"]:
                norm_d = _normalize_num(d_val)
                if norm_d not in allowed_days and norm_d not in {"0", "1"}:
                    _set_status("numerical_mismatch")
                    issues.append(f"Day count '{d_val} days' is not supported by cited evidence {unique_valid}.")

        is_grounded = status == "verified"
        return {
            "status": status,
            "is_grounded": is_grounded,
            "cited_count": len(cited_pairs),
            "valid_citations": unique_valid,
            "invalid_citations": sorted(set(invalid_citations)),
            "issues": list(dict.fromkeys(issues)),
        }


_SINGLETON: PolicyRetriever | None = None


def get_retriever() -> PolicyRetriever:
    global _SINGLETON
    if _SINGLETON is None:
        _SINGLETON = PolicyRetriever()
    return _SINGLETON
