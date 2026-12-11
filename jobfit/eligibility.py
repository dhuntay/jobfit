"""Conservative, read-only screening flags for saved discovery postings.

This module NEVER decides whether a candidate is eligible, and NEVER submits jobs.
It highlights explicit requirements for candidate review, without an LLM.
"""
from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
import re
import sqlite3


@dataclass(frozen=True)
class ReviewFlag:
    category: str
    label: str
    excerpt: str


# Intentional high-precision patterns. Missing a flag does not establish eligibility.
_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("citizenship", "Citizenship requirement — verify", (
        r"\bmust\s+be\s+(?:a\s+)?(?:u\.?s\.?|united states)\s+citizen\b",
        r"\b(?:u\.?s\.?|united states)\s+citizenship\s+(?:is\s+)?required\b",
        r"\b(?:u\.?s\.?|united states)\s+citizens?\s+only\b",
        r"\brequires?\s+(?:a\s+)?(?:u\.?s\.?|united states)\s+citizenship\b",
        # Real-world wording: citizenship is stated as a condition, followed by why.
        r"\b(?:u\.?s\.?|united states)\s+citizenship\s+(?:due\s+to|because\s+of)\b",
        r"\b(?:u\.?s\.?|united states)\s+citizenship\s+(?:is\s+)?(?:mandatory|necessary|a\s+(?:job\s+)?requirement)\b",
        r"\b(?:applicants?|candidates?)\s+(?:must\s+be|are\s+required\s+to\s+be)\s+(?:a\s+)?(?:u\.?s\.?|united states)\s+citizens?\b",
    )),
    ("clearance", "Security clearance requirement — verify", (
        r"\b(?:active|current|valid)\s+(?:[\w /-]{0,24})?\s*(?:security\s+)?clearance\s+(?:required|is\s+required)\b",
        r"\b(?:secret|top secret|ts/sci)\s+(?:security\s+)?clearance\s+(?:required|is\s+required)\b",
        r"\bmust\s+(?:have|hold|obtain|maintain)\s+(?:an?\s+)?(?:active\s+|current\s+)?(?:security\s+|secret\s+|top secret\s+)?clearance\b",
        r"\bsecurity\s+clearance\s+(?:is\s+)?required\b",
    )),
    ("sponsorship", "Employer sponsorship limitation — verify", (
        r"\b(?:will\s+not|cannot|can\s+not|unable\s+to)\s+(?:provide\s+|offer\s+)?(?:visa\s+|work\s+)?sponsor(?:ship)?\b",
        r"\b(?:no|without)\s+(?:visa\s+|work\s+)?sponsorship\b",
        r"\bvisa\s+sponsorship\s+(?:is\s+)?not\s+available\b",
        r"\bwork\s+authorization\s+without\s+(?:current\s+or\s+future\s+)?sponsorship\b",
    )),
    ("certification", "Required certification — verify status", (
        r"\b(?:active|current|valid)\s+(?:cka|ckad|rhce|rhcsa|cissp)\s+(?:certification\s+)?required\b",
        r"\b(?:cka|ckad|rhce|rhcsa|cissp)\s+(?:certification\s+)?(?:is\s+)?required\b",
        r"\b(?:must\s+have|requires?)\s+(?:an?\s+)?(?:active\s+|current\s+)?(?:cka|ckad|rhce|rhcsa|cissp)\b",
    )),
    ("location_restriction", "Location-specific eligibility — verify", (
        r"\b(?:must\s+reside|must\s+live|must\s+be\s+based)\s+in\s+[^.;]{3,90}",
        r"\b(?:remote\s+work\s+)?(?:not\s+available|ineligible)\s+in\s+[^.;]{3,90}",
        r"\b(?:eligible|approved)\s+states\s*:\s*[^.;]{3,90}",
    )),
)

# Do not turn negated statements into positive requirements.
_NEGATIONS = (
    re.compile(r"\b(?:not|isn['’]?t)\s+required\b", re.IGNORECASE),
    re.compile(r"\bno\s+(?:security\s+)?clearance\s+required\b", re.IGNORECASE),
    re.compile(r"\bcitizenship\s+not\s+required\b", re.IGNORECASE),
)


class _JobTextExtractor(HTMLParser):
    """Extract visible text from HTML descriptions without extra dependencies."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.suppressed = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.suppressed += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.suppressed:
            self.suppressed -= 1

    def handle_data(self, data: str) -> None:
        if not self.suppressed:
            self.parts.append(data)


from .employer_exclusions import employer_excluded

def _normalize_description(description: str, title: str) -> str:
    parser = _JobTextExtractor()
    parser.feed(description)
    parser.close()
    # Joining text nodes with spaces prevents HTML boundaries from hiding matches.
    return re.sub(r"\s+", " ", f"{title}. {' '.join(parser.parts)}").strip()[:20000]


def _excerpt(text: str, match: re.Match[str], span: int = 100) -> str:
    a = max(0, match.start() - span)
    b = min(len(text), match.end() + span)
    snippet = re.sub(r"\s+", " ", text[a:b]).strip()
    return ("…" if a else "") + snippet + ("…" if b < len(text) else "")


def find_review_flags(description: str, *, title: str = "") -> list[ReviewFlag]:
    """Highlight potential constraints; absence of flags is NOT an eligibility decision."""
    text = _normalize_description(description, title)
    flags: list[ReviewFlag] = []
    for category, label, patterns in _RULES:
        for pattern in patterns:
            m = re.search(pattern, text, re.IGNORECASE)
            if m is None:
                continue
            context = text[max(0, m.start() - 40):min(len(text), m.end() + 25)]
            # Apply negation guard only to requirement categories; sponsorship
            # prohibitions inherently contain negation and are intentional flags.
            if category in {"citizenship", "clearance", "certification"} and any(n.search(context) for n in _NEGATIONS):
                continue
            flags.append(ReviewFlag(category, label, _excerpt(text, m)))
            break  # One representative excerpt per category
    return flags


def load_saved_shortlist(db_path: Path, limit: int = 100) -> list[dict]:
    """Read existing Phase 2A database without modifying it. Close handle for Windows."""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Discovery database not found: {path}")
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1..1000")
    # pathlib.as_uri handles spaces and Windows drive letters; read-only DB.
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.create_function("employer_excluded", 1, employer_excluded, deterministic=True)
    try:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT id, company, title, location, url, status, score, description "
            "FROM discoveries WHERE status IN ('shortlist','review_location') AND NOT employer_excluded(company) "
            "ORDER BY score DESC, id ASC LIMIT ?", (limit,))]
    finally:
        db.close()


def assess_saved_shortlist(db_path: Path, limit: int = 100) -> list[tuple[dict, list[ReviewFlag]]]:
    return [(row, find_review_flags(row["description"], title=row["title"]))
            for row in load_saved_shortlist(db_path, limit)]
