"""Approve pinned fact-checked resumes and reproducible preservation-only derivatives."""
from hashlib import sha256
from pathlib import Path
import re
from zipfile import ZipFile

from .resume_document import inspect_document, prepare_document
from .resume_tailor import CATEGORIES, _document, _keep_with_next, _plan_changes, _wording_retention, load_bank
from .qualification import _hits, index_profile_evidence
from .discovery import plain_text


def family(title):
    return next((name for name, pattern in CATEGORIES.items() if re.search(pattern, title, re.I)), "general")


def sources(job, verified):
    from .application_agent import attachment
    scope = family(job["title"])
    rows = []
    for entry in verified.get("standing_resume_sources", []):
        if scope not in entry.get("families", []):
            continue
        try:
            source = attachment(entry["path"])
        except (OSError, ValueError, KeyError):
            continue
        if (source["sha256"] == entry.get("sha256") and Path(source["path"]).suffix.lower() == ".docx"
                and source["sha256"] not in verified.get("retired_resume_hashes", [])):
            rows.append(source)
    return rows


def has_required_facts(doc, phrases):
    if not isinstance(phrases, list) or not phrases or not all(
        isinstance(phrase, str) and phrase.strip() for phrase in phrases
    ):
        return False
    text = "\n".join(paragraph.text.casefold() for paragraph in doc.paragraphs)
    return all(phrase.casefold() in text for phrase in phrases)


def expected_document(source, job, bank_path, profile_path):
    bank, evidence = load_bank(bank_path, bank_path.with_name("master_resume.docx"), profile_path)
    document = _document()(source)
    hits = _hits(job["title"] + " " + plain_text(job.get("description", "")))
    professional = index_profile_evidence(evidence)
    moves = _plan_changes(family(job["title"]), document.paragraphs,
                          {key for key in hits if professional.get(key, {}).get("professional")}, bank)
    keep = _keep_with_next(document.paragraphs, bank)
    prepare_document(document, moves, [], keep)
    return document, bank["candidate"]


def same_package_parts(source, derived):
    ignored = {"word/document.xml", "docProps/core.xml"}
    with ZipFile(source) as a, ZipFile(derived) as b:
        others = set(a.namelist()) - ignored
        return others == set(b.namelist()) - ignored and all(a.read(name) == b.read(name) for name in others)


def standing_approval(job, verified, chosen, bank_path=Path("profile/resume_bank.json"),
                      profile_path=Path("profile/candidate.json")):
    return bool(approval_source(job, verified, chosen, bank_path, profile_path))


def approval_source(job, verified, chosen, bank_path=Path("profile/resume_bank.json"),
                    profile_path=Path("profile/candidate.json")):
    if chosen["sha256"] in verified.get("retired_resume_hashes", []):
        return None
    for source in sources(job, verified):
        original = Path(source["path"])
        candidate = Path(chosen["path"])
        try:
            bank, _ = load_bank(bank_path, bank_path.with_name("master_resume.docx"), profile_path)
            phrases = bank.get("standing_required_phrases")
            base_doc = _document()(original)
            if not has_required_facts(base_doc, phrases):
                continue
            if source["sha256"] == chosen["sha256"]:
                return source["sha256"]
            altered = _document()(candidate)
            if (not same_package_parts(original, candidate) or not has_required_facts(altered, phrases)
                    or _wording_retention(base_doc, altered) < .90):
                continue
            expected, contact = expected_document(original, job, bank_path, profile_path)
            checks = inspect_document(altered, contact)
            if altered.element.xml == expected.element.xml and all(
                    passed for group in checks.values() for passed in group.values()):
                return source["sha256"]
        except (OSError, ValueError, IndexError, RuntimeError):
            continue
    return None


def write_variant(job, verified, output, *, bank_path=Path("profile/resume_bank.json"),
                  profile_path=Path("profile/candidate.json")):
    """Generate a standing-policy derivative from a pinned source using the existing renderer."""
    from .application_agent import attachment
    candidates = sources(job, verified)
    if not candidates:
        raise ValueError("No pinned corrected DOCX supports this role")
    expected, _ = expected_document(Path(candidates[0]["path"]), job, bank_path, profile_path)
    with Path(output).open("xb") as stream:
        expected.save(stream)
    if not standing_approval(job, verified, attachment(output), bank_path, profile_path):
        raise ValueError("Generated DOCX requires review before use")
    return sha256(Path(output).read_bytes()).hexdigest()
