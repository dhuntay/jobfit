"""Phase 3A review drafts backed by the verified master resume."""
from __future__ import annotations

from datetime import datetime, timezone
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit, urlunsplit
import uuid

from .discovery import plain_text
from .eligibility import find_review_flags
from .qualification import SIGNALS, _hits, index_profile_evidence, load_profile, rank_job


class TailoringError(ValueError):
    pass


from .employer_exclusions import employer_excluded

def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _document():
    try:
        from docx import Document
    except ImportError as exc:
        raise TailoringError("python-docx not installed; run: .\\.venv\\Scripts\\python.exe -m pip install python-docx==1.2.0") from exc
    return Document


def load_bank(path: Path, master: Path, profile_path: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    bank = json.loads(path.read_text(encoding="utf-8-sig"))
    if bank.get("schema") != 1:
        raise TailoringError("Unsupported resume source bank schema")
    if not master.is_file() or _sha256(master) != bank.get("master_sha256"):
        raise TailoringError("Master DOCX missing or different from approved resume bank source; review the bank before proceeding")
    evidence = load_profile(profile_path)
    categories = {row["id"]: row["category"] for row in evidence}
    Document = _document()
    paragraphs = [p.text.strip() for p in Document(master).paragraphs]
    header = paragraphs[0] if paragraphs else ""
    candidate = bank.get("candidate", {})
    if not all(str(candidate.get(k, "")).strip() and str(candidate[k]).strip() in header
               for k in ("name", "email", "phone")):
        raise TailoringError("Resume bank identity does not match master DOCX")
    seen_bullets = set()
    for role in bank.get("jobs", []):
        if not all(role.get(key) for key in ("employer", "title", "dates", "bullets")):
            raise TailoringError("Resume source bank has incomplete employment facts")
        for item in role["bullets"]:
            if item["id"] in seen_bullets:
                raise TailoringError("Duplicate resume achievement ID")
            seen_bullets.add(item["id"])
            if not item.get("text") or not item.get("keys") or not item.get("source_paragraphs"):
                raise TailoringError("Resume achievement missing text, source or skills")
            if not item.get("evidence_ids") or not all(categories.get(i) == "professional" for i in item["evidence_ids"]):
                raise TailoringError(f"Professional bullet has missing/nonprofessional evidence: {item['id']}")
            if not all(isinstance(i, int) and 0 <= i < len(paragraphs) and paragraphs[i]
                       for i in item["source_paragraphs"]):
                raise TailoringError(f"Missing original resume paragraph reference: {item['id']}")
    for skill in bank.get("skills", []):
        if not all(categories.get(i) == "professional" for i in skill.get("evidence_ids", [])):
            raise TailoringError(f"Skill lacks professional evidence: {skill.get('name')}")
    for project in bank.get("personal_projects", []):
        if not all(categories.get(i) in ("home_lab", "ai_projects") for i in project.get("evidence_ids", [])):
            raise TailoringError("A personal project has unsupported/professional evidence")
    return bank, evidence


def _url_key(value: str) -> str:
    part = urlsplit(value)
    if part.scheme not in ("http", "https") or not part.netloc:
        raise TailoringError("Provide a valid http(s) job URL")
    return urlunsplit((part.scheme.lower(), part.netloc.lower(), part.path.rstrip("/"), "", ""))


def read_job(db_path: Path, *, job_id: int | None = None, url: str | None = None) -> dict[str, Any]:
    if (job_id is None) == (url is None):
        raise TailoringError("Choose exactly one of --job-id or --url")
    if job_id is not None and job_id < 1:
        raise TailoringError("Job ID must be positive")
    if not db_path.is_file():
        raise FileNotFoundError(f"Saved discoveries database missing: {db_path}")
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        if job_id is not None:
            row = db.execute("SELECT id, company, title, location, url, status, score, description "
                             "FROM discoveries WHERE id = ?", (job_id,)).fetchone()
        else:
            key = _url_key(str(url))
            # Parameterized read; allow URL fragments/tracking to differ in supplied link.
            rows = db.execute("SELECT id, company, title, location, url, status, score, description "
                              "FROM discoveries WHERE status IN ('shortlist', 'review_location')").fetchall()
            row = next((r for r in rows if _url_key(r["url"]) == key), None)
    finally:
        db.close()
    if row is None:
        raise TailoringError("Job not found in the local discoveries database")
    result = dict(row)
    # A saved posting may be untrusted data; only valid web posting links can be used.
    _url_key(result["url"])
    if employer_excluded(result["company"]):
        raise TailoringError("Employer is excluded from applications")
    if result["status"] != "shortlist":
        raise TailoringError("Only verified-location shortlist jobs may be drafted; review the posting location first")
    return result


CATEGORIES = {
    "sre": r"\b(sre|site reliability)\b",
    "ai-infrastructure": r"\b(ai|ml|mlops|machine learning)\b",
    "openshift-platform": r"\b(openshift|platform engineer(?:ing)?)\b",
}

def _keep_with_next(paragraphs, bank):
    prefixes = tuple(bank.get("tailoring", {}).get("keep_with_next_prefixes", []))
    return [index for index, paragraph in enumerate(paragraphs)
            if prefixes and paragraph.text.startswith(prefixes)]


def _plan_changes(category, paragraphs, verified_hits, bank):
    moves = []
    for section, anchor, anchor_prefix, candidates in bank.get("tailoring", {}).get("moves", {}).get(category, []):
        sources = []
        signals = set()
        for index, prefix, keys in candidates:
            overlap = verified_hits.intersection(keys)
            if overlap:
                if (not 0 <= index < len(paragraphs) or not 0 <= anchor < len(paragraphs)
                        or not paragraphs[index].text.startswith(prefix)
                        or not paragraphs[anchor].text.startswith(anchor_prefix)):
                    raise TailoringError("Tailoring anchors changed in the verified master")
                sources.append(index)
                signals.update(overlap)
        if sources:
            labels = ", ".join(signal.label for signal in SIGNALS if signal.key in signals)
            moves.append({"section": section, "sources": sources, "anchor": anchor,
                          "reason": f"Promote existing content matching documented posting signals — {labels}."})
    return moves


def _copy_edits(paragraphs, bank):
    edits = []
    for index, run, before, after, reason in bank.get("tailoring", {}).get("copy_edits", []):
        if not 0 <= index < len(paragraphs) or not 0 <= run < len(paragraphs[index].runs):
            raise TailoringError("Copy-edit anchor is outside the master document")
        text = paragraphs[index].runs[run].text
        if text.count(before) != 1:
            raise TailoringError(f"Copy-edit anchor changed in master paragraph {index + 1}")
        edits.append({"paragraph": index, "run": run, "before": before, "after": after, "reason": reason,
                      "run_before": text, "run_after": text.replace(before, after, 1)})
    return edits


def _expected_order(count, moves):
    order = list(range(count))
    for move in moves:
        for source in move["sources"]:
            order.remove(source)
            order.insert(order.index(move["anchor"]), source)
    return order


def build_draft(job: dict[str, Any], bank: dict[str, Any], evidence: list[dict[str, str]],
                master: Path, *, category: str | None = None) -> dict[str, Any]:
    source = _verified_master(master, bank["master_sha256"])
    paragraphs = source.paragraphs
    hits = _hits(f"{job['title']} {plain_text(job['description'])}")
    evidence_index = index_profile_evidence(evidence)
    verified_hits = {key for key in hits if evidence_index.get(key, {}).get("professional")}
    category = category or next((name for name, pattern in CATEGORIES.items()
                                 if re.search(pattern, job["title"], re.I)), "general")
    if category not in {*CATEGORIES, "general"}:
        raise TailoringError(f"Unknown tailoring category: {category}")
    moves = _plan_changes(category, paragraphs, verified_hits, bank)
    edits = _copy_edits(paragraphs, bank)
    keep_with_next = _keep_with_next(paragraphs, bank)
    ranking = rank_job(job, evidence_index)
    return {
        "schema": 4, "status": "DRAFT_REVIEW_REQUIRED", "mode": "master_document_preservation",
        "job": {key: job[key] for key in ("id", "title", "company", "location", "url", "status")},
        "candidate": bank["candidate"], "master_sha256": bank["master_sha256"],
        "category": category, "moves": moves, "text_edits": edits, "factual_questions": bank.get("tailoring", {}).get("factual_questions", {}), "keep_with_next": keep_with_next, "employment_count": len(bank["jobs"]),
        "job_signals": [s.label for s in SIGNALS if s.key in hits],
        "mentioned_unverified": ranking["mentioned_but_not_documented"],
        "eligibility_flags": [{"category": flag.category, "excerpt": flag.excerpt}
                              for flag in find_review_flags(job["description"], title=job["title"])],
        "seniority_review": ranking["seniority_review"],
    }


def _verified_master(master: Path, expected_sha: str):
    from io import BytesIO

    content = master.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_sha:
        raise TailoringError("Master DOCX changed since bank verification")
    return _document()(BytesIO(content))


def _wording_retention(source, draft) -> float:
    def words(document):
        return Counter(token for paragraph in document.paragraphs
                       for token in re.findall(r"\S+", paragraph.text))

    original = words(source)
    return sum((original & words(draft)).values()) / sum(original.values())


def _employment(document, order):
    paragraphs = document.paragraphs
    start = next(i for i, p in enumerate(paragraphs) if p.text.strip() == "Professional Experience")
    end = next(i for i, p in enumerate(paragraphs) if p.text.strip() == "Education")
    return [paragraphs[i]._p.xml for i in order if start < i < end and paragraphs[i].text.strip()]


def render_docx(draft: dict[str, Any], output: Path, master: Path) -> None:
    from .resume_document import prepare_document

    document = _verified_master(master, draft["master_sha256"])
    prepare_document(document, draft["moves"], draft["text_edits"], draft["keep_with_next"])
    document.save(output)


def to_review_markdown(draft: dict[str, Any], profile_sha: str, before: list[str], after: list[str]) -> str:
    job = draft["job"]
    lines = ["# JobFit resume draft for review", "",
             f"**Target** — {job['title']} at {job['company']}",
             f"**Tailoring category** — {draft['category']}",
             f"**Saved posting** — {job['url']}",
             f"**Master SHA-256** — {draft['master_sha256']}",
             f"**Profile SHA-256** — {profile_sha}", "",
             "## Preservation and edits", "",
             f"- Original wording retained by token count — {draft['wording_retention']:.2%}.",
             f"- Preserved all {draft['employment_count']} roles, titles, dates, and responsibilities.",
             "- Added semantic heading levels and preserved the original images and formatting."]

    order = _expected_order(len(before), draft["moves"])
    final_positions = {original: current for current, original in enumerate(order)}
    for change in draft["moves"]:
        indices = sorted([*change["sources"], change["anchor"]])
        lines.extend(("", f"### {change['section']}", "", change["reason"], "",
                      "Paragraph numbers are one-based. Only moved paragraphs and their insertion anchor are shown.",
                      "", "**Before**", ""))
        lines.extend(f"- Paragraph {i + 1} — {before[i].strip()}" for i in indices)
        lines.extend(("", "**After**", ""))
        for position in sorted(final_positions[i] for i in indices):
            lines.append(f"- Paragraph {position + 1} — {after[position].strip()}")
    lines.extend(("", "### Wording corrections", ""))
    reasons = {}
    for edit in draft["text_edits"]:
        reasons.setdefault(edit["paragraph"], []).append(edit["reason"])
    for index, explanations in reasons.items():
        position = final_positions[index]
        lines.extend((f"**Master paragraph {index + 1} → draft paragraph {position + 1}**", "",
                      "- Before — " + before[index].strip().replace("\n", " "),
                      "- After — " + after[position].strip().replace("\n", " "),
                      "- Why — " + " ".join(explanations), ""))
    for index in draft["keep_with_next"]:
        lines.extend(("", "### Pagination", "",
                      f"- Before — Paragraph {index + 1}, the employer and dates, could end a page by itself.",
                      "- After — Enabled Word’s Keep with next setting so the employer and dates stay with the job title."))
    for group, checks in draft["checks"].items():
        lines += ["", f"## {group.upper() if group == 'ats' else group.title()} checks", ""]
        lines.extend(f"- {'Pass' if passed else 'Review'} — {name.replace('_', ' ')}"
                     for name, passed in checks.items())
    lines += ["", "## Factual questions for confirmation", ""]
    lines.extend(f"- **{topic}** — {question}" for topic, question in draft["factual_questions"].items())
    lines += ["", "## Manual review", "",
              "- Verify the saved posting and any eligibility details before use.",
              "- Review pagination in Word and run its Accessibility Checker before use."]
    if draft["mentioned_unverified"]:
        lines.append("- Posting mentions without professional evidence — "
                     + ", ".join(draft["mentioned_unverified"]) + ".")
    for flag in draft["eligibility_flags"]:
        excerpt = " ".join(flag["excerpt"].split())
        lines.append(f"- Eligibility — {flag['category']} — {excerpt}")
    if draft["seniority_review"]:
        lines.append("- Confirm seniority expectations against the documented experience.")
    return "\n".join(lines) + "\n"


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:42] or "job"


def write_draft(draft: dict[str, Any], output_root: Path, master: Path, profile: Path) -> Path:
    from .resume_document import apply_copy_edits, document_markdown, inspect_document

    job = draft["job"]
    stem = f"{_slug(job['company'])}-{_slug(job['title'])}-{job['id']}"
    ident = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    folder = output_root / f"{stem}-{ident}"
    source = _verified_master(master, draft["master_sha256"])
    output_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".staging-", dir=output_root) as staging:
        bundle = Path(staging) / "draft"
        bundle.mkdir()
        docx = bundle / "resume.docx"
        render_docx(draft, docx, master)
        output = _document()(docx)
        retention = _wording_retention(source, output)
        if retention < 0.90:
            raise TailoringError(f"Draft kept {retention:.2%} of original wording, below the 90% minimum")
        before = [p.text for p in source.paragraphs]
        after = [p.text for p in output.paragraphs]
        order = _expected_order(len(before), draft["moves"])
        expected = before.copy()
        for edit in draft["text_edits"]:
            index = edit["paragraph"]
            expected[index] = expected[index].replace(edit["before"], edit["after"], 1)
        if after != [expected[i] for i in order]:
            raise TailoringError("Saved draft differs from the planned source wording and order")
        apply_copy_edits(source.paragraphs, draft["text_edits"])
        for index in draft["keep_with_next"]:
            source.paragraphs[index].paragraph_format.keep_with_next = True
        if _employment(source, order) != _employment(output, range(len(after))):
            raise TailoringError("Draft changed formatted employment content")
        checks = inspect_document(output, draft["candidate"])
        audited = dict(draft, wording_retention=retention, checks=checks)
        (bundle / "resume.md").write_text(document_markdown(output), encoding="utf-8")
        (bundle / "review.md").write_text(to_review_markdown(audited, _sha256(profile), before, after), encoding="utf-8")
        (bundle / "provenance.json").write_text(
            json.dumps(audited, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        bundle.rename(folder)
    return folder
