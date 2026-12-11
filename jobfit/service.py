from pathlib import Path
import re
from typing import Protocol

from .schemas import Assessment, Profile
from .store import Store

MAX_POSTING_CHARS = 60_000


class Evaluator(Protocol):
    model: str

    def evaluate(self, posting: str, profile: Profile) -> Assessment: ...


def load_profile(path: Path) -> Profile:
    profile = Profile.model_validate_json(path.read_text(encoding="utf-8-sig"))
    identifiers = [item.id for item in profile.evidence]
    if not identifiers or len(set(identifiers)) != len(identifiers):
        raise ValueError("The candidate profile must contain evidence with unique IDs.")
    if any(not (item.id.strip() and item.claim.strip() and item.source.strip())
           for item in profile.evidence):
        raise ValueError("Each profile record needs an ID, claim, and source.")
    if not profile.target_roles or len(set(profile.target_roles)) != len(profile.target_roles):
        raise ValueError("The candidate profile must contain unique target roles.")
    return profile


def read_posting(path: Path) -> str:
    # Windows PowerShell 5.1 redirection can emit UTF-16 with a BOM.
    with path.open("rb") as stream:
        raw = stream.read(MAX_POSTING_CHARS * 4 + 5)
    if len(raw) > MAX_POSTING_CHARS * 4 + 4:
        raise ValueError("Job description exceeds the input size limit.")
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        posting = raw.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError("Save the job description as UTF-8 or BOM-marked UTF-16 text.") from exc
    return normalize_posting(posting)


def normalize_posting(posting: str) -> str:
    posting = posting.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not posting or "\x00" in posting:
        raise ValueError("Provide a non-empty plain-text job description.")
    if len(posting) > MAX_POSTING_CHARS:
        raise ValueError(f"Job description exceeds {MAX_POSTING_CHARS:,} characters.")
    return posting




def expected_bullet_requirements(posting: str) -> list[tuple[str, str]]:
    """Enumerate explicit bullet requirements without consulting an AI model.

    Only applies when the posting has at least two bullet-point criteria;
    narrative job descriptions still use the original flexible mode.
    """
    output: list[tuple[str, str]] = []
    priority = "unspecified"
    for raw in posting.splitlines():
        line = raw.strip()
        header = re.sub(r"[:\s]+$", "", line).lower()
        if header in {"required qualifications", "requirements", "minimum qualifications", "must have", "required skills"}:
            priority = "required"
            continue
        if header in {"preferred qualifications", "preferred skills", "nice to have", "desirable qualifications"}:
            priority = "preferred"
            continue
        found = re.match(r"^[-*•]\s+(.+)$", line)
        if found:
            output.append((" ".join(found.group(1).split()), priority))
    return output if len(output) >= 2 else []


def validate_assessment(assessment: Assessment, posting: str, profile: Profile) -> None:
    if not assessment.requirements:
        raise ValueError("The evaluator found no assessable job requirements.")
    if not assessment.summary.strip():
        raise ValueError("The evaluator returned an empty summary.")
    if assessment.target_role is not None and assessment.target_role not in profile.target_roles:
        raise ValueError("The evaluator selected a role outside the candidate's targets.")
    known_ids = {item.id for item in profile.evidence}
    by_id = {item.id: item for item in profile.evidence}
    bullets = expected_bullet_requirements(posting)
    if bullets and len(assessment.requirements) != len(bullets):
        raise ValueError(
            f"Expected {len(bullets)} independent bullet requirements; "
            f"received {len(assessment.requirements)}. Do not combine bullets."
        )
    normalized_posting = " ".join(posting.split())
    for index, item in enumerate(assessment.requirements, start=1):
        quote = " ".join(item.posting_quote.split())
        if bullets:
            expected_quote, expected_priority = bullets[index - 1]
            if quote != expected_quote:
                raise ValueError(
                    f"Requirement {index} must quote exactly one bullet: {expected_quote}"
                )
            if item.priority != expected_priority:
                raise ValueError(
                    f"Requirement {index} priority must be {expected_priority}."
                )
        if not quote or quote not in normalized_posting:
            raise ValueError(f"Requirement {index} does not quote the supplied posting.")
        evidence_ids = set(item.evidence_ids)
        if not evidence_ids <= known_ids or len(evidence_ids) != len(item.evidence_ids):
            raise ValueError(f"Requirement {index} has unknown or duplicate evidence IDs.")
        if item.status in ("supported", "partial") and not evidence_ids:
            raise ValueError(f"Requirement {index} needs documented evidence.")
        if item.status == "gap" and evidence_ids:
            raise ValueError(f"Requirement {index} cites evidence for a documentation gap.")
        # Examples of high-risk, explicitly named qualifications. These checks are
        # narrow by design: matching IDs alone cannot establish a semantic match.
        lower = quote.casefold()
        if item.status == "supported" and "nvidia gpu operator" in lower:
            cited = " ".join(by_id[eid].claim.casefold() for eid in evidence_ids)
            if "nvidia gpu operator" not in cited:
                raise ValueError(
                    f"Requirement {index} claims NVIDIA GPU Operator expertise "
                    "without an evidence record documenting it."
                )
        if (item.status == "supported" and re.search(r"\b(active|current|valid)\b", lower)
                and re.search(r"\b(cka|certification|credential)\b", lower)):
            cited = " ".join(by_id[eid].claim.casefold() for eid in evidence_ids)
            if (not re.search(r"\b(?:expires|valid until|expiration date|renewed on)\s+\w+", cited)
                    or "no cka expiration date" in cited):
                raise ValueError(
                    f"Requirement {index} asserts an active credential without "
                    "dated validity evidence; mark verify."
                )
        if not item.rationale.strip() or (item.status != "supported" and not item.follow_up.strip()):
            raise ValueError(f"Requirement {index} is missing a rationale or follow-up.")


def evaluate_and_save(
    posting: str, profile: Profile, evaluator: Evaluator, store: Store, rubric_version: str,
) -> int:
    posting = normalize_posting(posting)
    assessment = evaluator.evaluate(posting, profile)
    validate_assessment(assessment, posting, profile)
    return store.save(posting, profile, assessment, evaluator.model, rubric_version)
