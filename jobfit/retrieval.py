"""Deterministic, offline evidence shortlist for CPU-bound qualification matching.

No model calls, embeddings, or network requests. Ranking is a recall-oriented
heuristic, not proof of a qualification. Final reports still require validation
and human review.
"""

import math
import re
from collections import Counter

from .schemas import Evidence, Profile

DEFAULT_EVIDENCE_LIMIT = 12
STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "build", "by", "candidate",
    "do", "experience", "for", "from", "have", "hold", "in", "into", "is", "its",
    "job", "on", "of", "or", "our", "own", "platform", "production", "required",
    "role", "skills", "that", "the", "their", "this", "to", "tool", "tools",
    "use", "using", "with", "work", "year", "years", "your",
})

# Domain-specific equivalences are for RETRIEVAL only, never qualification proof.
ALIASES = {
    "k8s": "kubernetes",
    "kube": "kubernetes",
    "aiops": "aiops",
    "ops": "operations",
    "sre": "reliability",
    "metrics": "observability",
    "monitoring": "observability",
    "alerts": "alertmanager",
    "alerting": "alertmanager",
    "rag": "retrieval",
    "runbooks": "runbook",
    "reports": "runbook",
    "certified": "certification",
    "credential": "certification",
    "credentials": "certification",
    "administrator": "administration",
    "administered": "administration",
    "automated": "automation",
    "scripts": "automation",
    "scripting": "automation",
}


def tokenize(value: str) -> set[str]:
    value = value.casefold().replace("ai/ops", "aiops").replace("read-only", "readonly")
    return {
        ALIASES.get(token, token)
        for token in re.findall(r"[a-z][a-z0-9]*", value)
        if token not in STOPWORDS and len(token) > 1
    }


def select_evidence(posting: str, profile: Profile, limit: int = DEFAULT_EVIDENCE_LIMIT,
                    requirements: list[str] | None = None) -> list[Evidence]:
    """Select a bounded, diverse evidence subset, preserving original profile order.

    Use the list of bullet requirements (if provided), with up to 3 picks per
    requirement. Pool the strongest scores globally, without randomly adding
    unsupported records just to fill a quota. A source can be omitted, and
    therefore not cited, if it has no relevant terms; this is a retrieval limit.
    """
    if limit < 1:
        raise ValueError("Evidence limit must be positive.")
    if not profile.evidence:
        return []
    if len(profile.evidence) <= limit:
        return list(profile.evidence)
    queries = requirements or [posting]
    tokens = [tokenize(query) for query in queries]
    documents = [tokenize(item.claim) for item in profile.evidence]
    frequency = Counter(term for words in documents for term in words)
    n = len(documents)
    weights = {term: math.log(1 + n / (1 + count)) for term, count in frequency.items()}

    def relevance(q: set[str], e: set[str]) -> float:
        shared = q & e
        return sum(weights.get(term, 1) for term in shared)

    ranks = [
        sorted(range(n), key=lambda i: (-relevance(query, documents[i]), i))
        for query in tokens
    ]
    selected: set[int] = set()
    # Give each independent criterion a chance to retrieve its most direct sources.
    for q, ranked in zip(tokens, ranks):
        per_query = 0
        for i in ranked:
            if relevance(q, documents[i]) <= 0:
                break
            if i not in selected:
                selected.add(i)
                per_query += 1
            if per_query >= 2 or len(selected) >= limit:
                break
        if len(selected) >= limit:
            break
    # Fill remaining room with evidence useful across the whole posting.
    candidates = sorted(
        range(n),
        key=lambda i: (-sum(relevance(q, documents[i]) for q in tokens), i),
    )
    for i in candidates:
        if len(selected) >= limit:
            break
        if i not in selected and any(relevance(q, documents[i]) > 0 for q in tokens):
            selected.add(i)
    return [record for i, record in enumerate(profile.evidence) if i in selected]
