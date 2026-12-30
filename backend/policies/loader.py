"""Policy document parser.

Reads all Markdown policy files under backend/policies/documents/ and splits them
into structured PolicyDocument and PolicyChunk objects with numbered section IDs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from backend.config import POLICIES_DIR, POLICY_PRECEDENCE


@dataclass(frozen=True)
class PolicyChunk:
    chunk_id: str          # e.g. "POL-ADD-10 §1.2"
    doc_id: str            # e.g. "POL-ADD-10"
    title: str             # e.g. "Dated Policy Addendum (2026-09-01)"
    version: str
    effective_date: str
    category: str
    precedence: int
    section_number: str    # e.g. "1.2"
    section_title: str     # e.g. "Active Restocking Fee Schedule"
    content: str
    supersedes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def citation(self) -> str:
        return f"{self.doc_id} §{self.section_number}"


@dataclass(frozen=True)
class PolicyDocument:
    doc_id: str
    title: str
    version: str
    effective_date: str
    category: str
    precedence: int
    supersedes: tuple[str, ...]
    sections: tuple[PolicyChunk, ...]
    raw_path: str


_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)
_SECTION_RE = re.compile(r"^##\s+(\d+(?:\.\d+)*)\s+(.+?)\s*$", re.MULTILINE)


def _parse_frontmatter(raw: str) -> dict[str, object]:
    meta: dict[str, object] = {"supersedes": []}
    current_list_key: str | None = None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and current_list_key:
            val = stripped[2:].strip().strip('"').strip("'")
            lst = meta.setdefault(current_list_key, [])
            if isinstance(lst, list):
                lst.append(val)
            continue
        current_list_key = None
        if ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val == "[]":
                meta[key] = []
            elif val == "":
                meta[key] = []
                current_list_key = key
            else:
                cleaned = val.strip('"').strip("'")
                if key == "precedence":
                    meta[key] = int(cleaned)
                else:
                    meta[key] = cleaned
    return meta


def load_policy_documents(policies_dir: Path | None = None) -> List[PolicyDocument]:
    directory = policies_dir or POLICIES_DIR
    docs: List[PolicyDocument] = []
    for md_path in sorted(directory.glob("*.md")):
        text = md_path.read_text(encoding="utf-8")
        m = _FRONTMATTER_RE.match(text)
        if not m:
            raise ValueError(f"Policy file missing YAML frontmatter: {md_path}")
        meta = _parse_frontmatter(m.group(1))
        body = m.group(2)

        doc_id = str(meta["doc_id"])
        title = str(meta["title"])
        version = str(meta["version"])
        effective_date = str(meta["effective_date"])
        category = str(meta.get("category", "general"))
        precedence = int(meta.get("precedence", POLICY_PRECEDENCE.get(doc_id, 50)))
        supersedes = tuple(str(x) for x in meta.get("supersedes", []))  # type: ignore[arg-type]

        matches = list(_SECTION_RE.finditer(body))
        chunks: List[PolicyChunk] = []
        for idx, sm in enumerate(matches):
            sec_num = sm.group(1).strip()
            sec_title = sm.group(2).strip()
            start = sm.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
            content = body[start:end].strip()
            chunks.append(
                PolicyChunk(
                    chunk_id=f"{doc_id} §{sec_num}",
                    doc_id=doc_id,
                    title=title,
                    version=version,
                    effective_date=effective_date,
                    category=category,
                    precedence=precedence,
                    section_number=sec_num,
                    section_title=sec_title,
                    content=content,
                    supersedes=supersedes,
                )
            )
        docs.append(
            PolicyDocument(
                doc_id=doc_id,
                title=title,
                version=version,
                effective_date=effective_date,
                category=category,
                precedence=precedence,
                supersedes=supersedes,
                sections=tuple(chunks),
                raw_path=str(md_path),
            )
        )
    return docs
