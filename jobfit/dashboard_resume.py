"""Prepare review-only documents from the user's current master resume."""
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

from .discovery import plain_text
from .qualification import SIGNALS, _hits
from .resume_tailor import _document, _slug

MASTER_NAME = "master_resume.docx"
EXPERIENCE_HEADINGS = {"experience", "professional experience", "work experience", "employment history",
                       "career history", "work history", "relevant experience"}
OTHER_SECTIONS = {"education", "education and certifications", "certifications", "technical skills", "skills",
                  "projects", "personal projects", "professional development", "additional experience",
                  "volunteer experience", "publications", "awards", "interests", "references"}
BULLET = re.compile(r"^\s*[•●▪◦‣–-]\s+")


@dataclass(frozen=True)
class ResumeReview:
    resume: Path
    message: str
    cover_letter: Path | None = None


def _experience_bullets(document):
    """Yield uninterrupted lists of bullets within professional experience."""
    within_experience = False
    group = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        label = text.casefold().rstrip(":")
        heading = label.split(" | ", 1)[0]
        if heading in EXPERIENCE_HEADINGS:
            within_experience = True
        elif heading in OTHER_SECTIONS or "home lab" in heading or paragraph.style.name == "Heading 1":
            within_experience = False
        bullet = within_experience and text and (
            BULLET.match(text) or paragraph._p.xpath("./w:pPr/w:numPr")
            or paragraph.style.name.startswith("List Bullet"))
        if group and (not bullet or group[-1]._p.getnext() is not paragraph._p):
            yield group
            group = []
        if bullet:
            group.append(paragraph)
    if group:
        yield group


def _save_docx(document, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".docx", delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        document.save(staged)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _editable(paragraph):
    from docx.oxml.ns import qn

    # Keep Word list properties and run formatting intact. Skip paragraphs with mixed
    # formatting, hyperlinks, fields, or graphics.
    runs = paragraph.runs
    return (bool(runs) and all(node.tag in {qn("w:pPr"), qn("w:r")} for node in paragraph._p)
            and all(all(node.tag in {qn("w:rPr"), qn("w:t")} for node in run._r) for run in runs)
            and len({run._r.rPr.xml if run._r.rPr is not None else "" for run in runs}) == 1)


def _ai_review(job, description, document, document_type, master, master_bytes, include_cover_letter):
    from .dashboard_resume_ai import draft_and_review

    work = [paragraph for group in _experience_bullets(document) for paragraph in group]
    candidates = [p for p in document.paragraphs if p.text.strip()]
    for index, paragraph in enumerate(candidates[:-1]):
        if paragraph.text.strip().rstrip(":").casefold() in {"summary", "professional summary", "career summary"}:
            following = candidates[index + 1]
            if len(following.text.split()) >= 14:
                work.insert(0, following)
            break
    if not work:
        if include_cover_letter:
            raise ValueError("JobFit could not identify a professional summary or experience bullets for a cover letter.")
        return ResumeReview(master, "Review the base resume. JobFit could not identify editable experience text.")

    evidence = [{"id": index, "text": BULLET.sub("", p.text.strip()), "editable": _editable(p)}
                for index, p in enumerate(work)]
    edits, letter_body, rejected = draft_and_review(job, description, evidence, include_cover_letter)
    if master.read_bytes() != master_bytes:
        raise ValueError("The master resume changed during review. Run the review again.")
    resume = master
    letter_path = None
    decision = "Use base resume. The review found no substantive improvements."
    if rejected and not edits:
        decision = "Review the base resume. The proposed edits did not pass review."
    if not edits and not any(item["editable"] for item in evidence):
        decision = "Review the base resume. The Word formatting prevented safe in-place edits."
    if edits or letter_body:
        fingerprint = json.dumps([job.key, job.title, job.employer, description, edits],
                                 ensure_ascii=False, sort_keys=True).encode()
        revision = hashlib.sha256(master_bytes + b"\0ai-v1\0" + fingerprint).hexdigest()[:12]
        destination = master.parent / f"{_slug(job.employer)}-{_slug(job.title)}-{revision}"
        if not destination.resolve().is_relative_to(master.parent):
            raise ValueError("Keep job drafts inside the JobFit resume folder.")
        if edits:
            resume = destination / "Tailored Resume.docx"
            if not resume.is_file():
                for change in edits:
                    paragraph = work[change["id"]]
                    prefix = BULLET.match(paragraph.text)
                    paragraph.runs[0].text = (prefix[0] if prefix else "") + change["text"]
                    for run in paragraph.runs[1:]:
                        run.text = ""
                _save_docx(document, resume)
            review = "\n\n".join(
                f"Posting: {change['requirement']}\nBefore: {evidence[change['id']]['text']}\nAfter: {change['text']}"
                for change in edits
            )
            audit = destination / "Resume Changes.txt"
            if not audit.exists():
                with audit.open("x", encoding="utf-8") as stream:
                    stream.write(review + "\n")
            decision = f"Tailored resume ready for your review. {len(edits)} edits passed the review."
        if letter_body:
            letter_digest = hashlib.sha256(letter_body.encode()).hexdigest()[:8]
            letter_path = destination / f"Cover Letter Draft-{letter_digest}.docx"
            if not letter_path.is_file():
                letter = document_type()
                letter.add_paragraph("Dear Hiring Team,")
                letter.add_paragraph(f"I am applying for the {job.title} role at {job.employer}.")
                letter.add_paragraph(letter_body)
                letter.add_paragraph("Thank you for considering my application.")
                letter.add_paragraph("Best regards,")
                name = next((p.text.strip() for p in document.paragraphs if p.text.strip()), "")
                if name and len(name.split()) <= 6 and re.fullmatch(r"[\w .’'-]+", name):
                    letter.add_paragraph(name)
                _save_docx(letter, letter_path)
    if include_cover_letter:
        decision += (" Cover letter draft ready for review." if letter_path else
                     " No cover letter passed the evidence review.")
    return ResumeReview(resume, decision, letter_path)


def prepare_resume(job, folder, *, include_cover_letter=False, use_ai=False):
    folder = Path(folder).resolve()
    master = folder / MASTER_NAME
    if not master.is_file():
        raise ValueError(f"Save your base Word resume here first.\n{master}")
    if not master.resolve().is_relative_to(folder):
        raise ValueError("Keep the master resume inside the JobFit resume folder.")
    description = plain_text(job.description).strip()
    if not description:
        if include_cover_letter:
            raise ValueError("JobFit needs a saved job description to draft a cover letter.")
        return ResumeReview(master, "Use base resume for manual review. This job has no saved description.")

    document_type = _document()
    master_bytes = master.read_bytes()
    try:
        document = document_type(BytesIO(master_bytes))
    except (KeyError, ValueError, BadZipFile) as exc:
        raise ValueError(f"JobFit could not read {MASTER_NAME}. Save it as a Word .docx file.") from exc
    if use_ai:
        return _ai_review(job, description, document, document_type, master, master_bytes, include_cover_letter)

    # Only known signals from the posting count. Match to existing professional bullets.
    target = _hits(description) - {"go", "cka"}
    evidence = ""
    evidence_weight = 0
    promoted = set()
    groups = list(_experience_bullets(document))
    for group in groups:
        matches = [_hits(paragraph.text) & target for paragraph in group]
        for paragraph, signals in zip(group, matches):
            weight = sum(s.weight for s in SIGNALS if s.key in signals)
            if weight > evidence_weight:
                evidence = " ".join(BULLET.sub("", paragraph.text).split())
                evidence_weight = weight
        if len(group) < 3:
            continue
        early = matches[0] | matches[1]
        best = max(range(2, len(group)), key=lambda i: sum(s.weight for s in SIGNALS if s.key in matches[i] - early))
        new = matches[best] - early
        if len(new) >= 2 or any(s.key in new and s.weight >= 7 for s in SIGNALS):
            group[0]._p.addprevious(group[best]._p)
            promoted.update(new)

    posting = "\0".join((job.key, job.title, job.employer, description)).encode()
    revision = hashlib.sha256(master_bytes + b"\0" + posting).hexdigest()[:12]
    destination = folder / f"{_slug(job.employer)}-{_slug(job.title)}-{revision}"
    if not destination.resolve().is_relative_to(folder):
        raise ValueError("Keep job drafts inside the JobFit resume folder.")
    resume = master
    message = "Use base resume. JobFit found no meaningful change to the order of its experience bullets."
    if not groups:
        message = "Review the base resume yourself. JobFit could not identify an editable work experience list."
    elif not evidence:
        message = "Review the base resume yourself. JobFit found no supported posting signals in its experience bullets."
    if promoted:
        resume = destination / "Tailored Resume.docx"
        if not resume.is_file():
            _save_docx(document, resume)
        skills = ", ".join(s.label for s in SIGNALS if s.key in promoted)
        message = f"Tailored resume ready for review. Moved existing bullets up within their roles for {skills}."

    letter_path = None
    if include_cover_letter:
        letter_path = destination / "Cover Letter Draft.docx"
        if not letter_path.is_file():
            letter = document_type()
            letter.add_paragraph("Dear Hiring Team,")
            letter.add_paragraph(f"I am applying for the {job.title} role at {job.employer}.")
            if evidence:
                letter.add_paragraph(f"One example of relevant work from my resume: “{evidence}”")
            letter.add_paragraph("I would welcome the opportunity to discuss how my experience could "
                                 "contribute to your team.")
            letter.add_paragraph("Thank you for considering my application.")
            letter.add_paragraph("Best regards,")
            name = next((p.text.strip() for p in document.paragraphs if p.text.strip()), "")
            if name and len(name.split()) <= 6 and re.fullmatch(r"[\w .’'-]+", name) and ":" not in name:
                letter.add_paragraph(name)
            _save_docx(letter, letter_path)
        message += " Cover letter draft ready for review."
    return ResumeReview(resume, message, letter_path)
