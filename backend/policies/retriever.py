"""Pure-Python TF-IDF Policy Retriever with Conflict Precedence & Grounding Check.

Zero heavy ML dependencies (runs cleanly in <50MB RAM). Retrieves relevant numbered
sections with similarity scores, marks superseded rules, orders conflicts by explicit
precedence + effective_date, and verifies cited doc IDs/numbers against evidence.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Sequence

from backend.policies.loader import PolicyChunk, PolicyDocument, load_policy_documents

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_BRACKET_RE = re.compile(r"\[[^\]]*POL-[A-Z]{3}-\d{2}[^\]]*\]")
_CITATION_RE = re.compile(r"(POL-[A-Z]{3}-\d{2})\s*§\s*(\d+(?:\.\d+)*)")

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from", "has",
    "have", "i", "if", "in", "is", "it", "its", "my", "no", "not", "of", "on", "or",
    "our", "so", "that", "the", "their", "them", "then", "there", "these", "this",
    "to", "was", "were", "what", "when", "where", "which", "who", "will", "with",
    "can", "could", "would", "should", "do", "does", "did", "me", "we", "you", "your",
    "order", "please", "about", "get", "want", "need", "tell",
})


def _tokenize(text: str) -> List[str]:
    lowered = text.lower()
    raw_tokens = _TOKEN_RE.findall(lowered)
    tokens: List[str] = []
    for tok in raw_tokens:
        if tok in _STOPWORDS or len(tok) < 2:
            continue
        # Light stemming for common policy terms
        stem = tok
        for suffix in ("ing", "ed", "es", "s"):
            if len(stem) > len(suffix) + 3 and stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        tokens.append(stem)
    return tokens


@dataclass(frozen=True)
class RetrievalHit:
    chunk: PolicyChunk
    score: float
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
            "is_superseded": self.is_superseded,
            "superseded_by": list(self.superseded_by),
            "excerpt": self.chunk.content[:320] + ("..." if len(self.chunk.content) > 320 else ""),
        }


class PolicyRetriever:
    def __init__(self, documents: Sequence[PolicyDocument] | None = None) -> None:
        self.documents: List[PolicyDocument] = list(documents or load_policy_documents())
        self.chunks: List[PolicyChunk] = []
        self._chunk_by_citation: Dict[str, PolicyChunk] = {}
        self._superseded_map: Dict[str, List[str]] = {}

        for doc in self.documents:
            for chunk in doc.sections:
                self.chunks.append(chunk)
                self._chunk_by_citation[chunk.citation] = chunk
            for target_cit in doc.supersedes:
                self._superseded_map.setdefault(target_cit.strip(), []).append(doc.doc_id)

        # Build TF-IDF index
        self._doc_tfs: List[Dict[str, float]] = []
        self._doc_norms: List[float] = []
        df: Counter[str] = Counter()
        raw_counts: List[Counter[str]] = []

        for chunk in self.chunks:
            weighted_text = f"{chunk.title} {chunk.section_title} {chunk.section_title} {chunk.doc_id} {chunk.content}"
            counts = Counter(_tokenize(weighted_text))
            raw_counts.append(counts)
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
                w = (1.0 + math.log(c)) * self._idf.get(term, 1.0)
                # Slight smoothing with length normalization
                w = w / math.sqrt(total)
                tf_idf[term] = w
                norm_sq += w * w
            self._doc_tfs.append(tf_idf)
            self._doc_norms.append(math.sqrt(norm_sq) or 1.0)

    def retrieve(self, query: str, top_k: int = 5, min_score: float = 0.06) -> List[RetrievalHit]:
        """Return top_k policy chunks ordered by relevance with conflict precedence awareness."""
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []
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
            if score < min_score:
                continue
            superseding_docs = tuple(self._superseded_map.get(chunk.citation, []))
            hits.append(
                RetrievalHit(
                    chunk=chunk,
                    score=score,
                    is_superseded=bool(superseding_docs),
                    superseded_by=superseding_docs,
                )
            )

        # Sort primarily by cosine similarity, tie-break by precedence & effective_date
        hits.sort(
            key=lambda h: (h.score, h.chunk.precedence, h.chunk.effective_date),
            reverse=True,
        )
        return hits[:top_k]

    def resolve_conflicts(self, hits: Sequence[RetrievalHit]) -> List[RetrievalHit]:
        """Return hits sorted with highest-precedence authoritative rules first."""
        return sorted(
            hits,
            key=lambda h: (not h.is_superseded, h.chunk.precedence, h.chunk.effective_date, h.score),
            reverse=True,
        )

    def get_chunk(self, citation: str) -> PolicyChunk | None:
        return self._chunk_by_citation.get(citation.strip())

    def verify_grounding(self, response_text: str, retrieved_hits: Sequence[RetrievalHit] | None = None) -> dict[str, object]:
        """Lightweight grounding verifier checking every inline citation exists in KB.

        Handles both single citations ([POL-ADD-10 §1.2]) and comma-grouped citations
        ([POL-SHP-03 §3.1, POL-ADD-10 §2.1]). Blocks fabricated document IDs or sections.
        """
        cited: list[tuple[str, str]] = []
        for bracket in _BRACKET_RE.findall(response_text):
            cited.extend(_CITATION_RE.findall(bracket))
        valid: List[str] = []
        invalid: List[str] = []
        for doc_id, sec in cited:
            cit = f"{doc_id} §{sec}"
            if cit in self._chunk_by_citation:
                valid.append(cit)
            else:
                invalid.append(cit)
        return {
            "is_grounded": len(invalid) == 0,
            "cited_count": len(cited),
            "valid_citations": sorted(set(valid)),
            "invalid_citations": sorted(set(invalid)),
        }


_SINGLETON: PolicyRetriever | None = None


def get_retriever() -> PolicyRetriever:
    global _SINGLETON
    if _SINGLETON is None:
        _SINGLETON = PolicyRetriever()
    return _SINGLETON
