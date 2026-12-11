"""Conservative, explicitly disclosed corrections for two high-risk qualification claims.

This module is intentionally narrow. It never upgrades a qualification to
'supported'. Other inconsistent results still fail the normal validator.
"""

import re

from .schemas import Assessment, Profile


def apply_known_boundaries(assessment: Assessment, profile: Profile) -> Assessment:
    """Downgrade narrow, unsupported claims before saving an Ollama assessment.

    It is unsafe to treat generic Kubernetes evidence as NVIDIA GPU Operator
    expertise or a CKA listing as proof the credential remains active. Every
    adjustment is included in the human-readable summary, not hidden.
    """
    updated = assessment.model_copy(deep=True)
    notes: list[str] = []
    for index, item in enumerate(updated.requirements, 1):
        quote = item.posting_quote.casefold()
        if "nvidia gpu operator" in quote:
            direct = [e.id for e in profile.evidence
                      if e.category == "professional"
                      and "nvidia gpu operator" in e.claim.casefold()
                      and ("production" in e.claim.casefold()
                           or "enterprise" in e.claim.casefold())]
            if not direct and (item.status != "gap" or item.evidence_ids):
                item.status = "gap"
                item.evidence_ids = []
                item.rationale = (
                    "Conservative evidence check: the profile does not document "
                    "production NVIDIA GPU Operator responsibility."
                )
                item.follow_up = "Confirm and document that experience if applicable."
                notes.append(f"requirement {index}: production GPU Operator evidence absent")
        if (re.search(r"\b(active|current|valid)\b", quote)
                and re.search(r"\bcka\b|certified kubernetes administrator", quote)):
            dated = [e for e in profile.evidence
                     if e.category == "credentials"
                     and ("cka" in e.claim.casefold()
                          or "certified kubernetes administrator" in e.claim.casefold())
                     and re.search(r"\b(?:expires|valid until|expiration date|renewed on)\s+\w+", e.claim.casefold())
                     and "no cka expiration date" not in e.claim.casefold()]
            if not dated and item.status != "verify":
                matches = [e.id for e in profile.evidence
                           if e.category == "credentials"
                           and ("cka" in e.claim.casefold()
                                or "certified kubernetes administrator" in e.claim.casefold())]
                item.status = "verify"
                item.evidence_ids = matches[:1]
                item.rationale = (
                    "Conservative evidence check: the CKA is listed, "
                    "but its active status is not documented."
                )
                item.follow_up = "Verify current CKA status and expiration date."
                notes.append(f"requirement {index}: CKA currency unverified")
    if notes:
        summary = ("Job requirements evaluated against sourced evidence. "
                   "Safety checks adjusted " + "; ".join(notes) + ". "
                   "See each requirement for evidence and follow-ups.")
        updated.summary = summary
    return updated
