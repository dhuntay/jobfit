"""Shared search preferences and a private, local copy of the master resume."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from .discovery import Decision, employer_excluded

PROFILE_FILE = "search-profile.json"
TITLE_LIMIT = 80
RESUME_LIMIT = 10 * 1024 * 1024
SHARED_TEXT_LIMIT = 24_000
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WORK_MODES = ("remote", "hybrid", "on-site")
FIELDS = ("target_titles", "keywords", "locations", "work_modes", "seniority", "exclude_keywords")


def profile_path(discovery_db):
    return Path(discovery_db).parent / "imports" / PROFILE_FILE


def contains_term(text, term):
    escaped = r"\s+".join(re.escape(part) for part in term.split())
    return bool(re.search(r"(?<!\w)" + escaped + r"(?!\w)", text, re.IGNORECASE))


@dataclass(frozen=True)
class SearchProfile:
    target_titles: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()
    work_modes: tuple[str, ...] = ()
    seniority: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    resume_text: str = ""

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
            raise ValueError("Search profile must use schema version 1.")
        values = {}
        for field in FIELDS:
            items = payload.get(field, [])
            if (not isinstance(items, (list, tuple)) or len(items) > 50
                    or any(not isinstance(item, str) or len(item) > TITLE_LIMIT for item in items)):
                raise ValueError(f"{field} accepts up to 50 entries of {TITLE_LIMIT} characters each.")
            unique = {}
            for item in items:
                item = " ".join(item.split())
                if item:
                    unique.setdefault(item.casefold(), item)
            values[field] = tuple(unique.values())
        values["work_modes"] = tuple(mode.casefold() for mode in values["work_modes"])
        if any(mode not in WORK_MODES for mode in values["work_modes"]):
            raise ValueError("Work modes must be remote, hybrid, or on-site.")
        if not (values["target_titles"] or values["keywords"]):
            raise ValueError("Enter at least one target title or keyword.")
        shared_text = payload.get("resume_text", "")
        if not isinstance(shared_text, str) or len(shared_text) > SHARED_TEXT_LIMIT:
            raise ValueError("Shared resume text is invalid or exceeds the sharing limit.")
        return cls(**values, resume_text=shared_text)

    def assess(self, job, private_resume=""):
        if employer_excluded(job.company):
            return Decision("skip", 0, "Employer excluded by permanent policy")
        content = f"{job.title}\n{job.description}"
        if any(contains_term(content, term) for term in self.exclude_keywords):
            return Decision("skip", 0, "Posting matches an excluded term")
        titles = [term for term in self.target_titles if contains_term(job.title, term)]
        keywords = [term for term in self.keywords if contains_term(content, term)]
        if (self.target_titles and not titles) or (not self.target_titles and not keywords):
            return Decision("skip", 0, "Posting does not match the search targets")
        if self.seniority and not any(contains_term(job.title, term) for term in self.seniority):
            return Decision("skip", 0, "Title does not match the selected seniority terms")
        overlap = [term for term in keywords if contains_term(private_resume, term)]
        score = min(100, (65 if titles else 50) + min(25, 5 * len(keywords)) + min(10, 2 * len(overlap)))
        reason = "Matches search profile"
        if keywords:
            reason += f" · Keywords: {', '.join(keywords)}"
        if overlap:
            reason += f" · Mentioned in resume: {', '.join(overlap)}"
        metadata = f"{job.location} {job.workplace}"
        declared = job.workplace or job.location
        modes = [mode for mode, pattern in (
            ("hybrid", r"\bhybrid\b"), ("on-site", r"\bon[ -]?site\b"), ("remote", r"\bremote\b")
        ) if re.search(pattern, declared, re.IGNORECASE)]
        if self.work_modes and modes and not set(modes).intersection(self.work_modes):
            return Decision("skip", 0, "Work mode is outside the search profile")
        if self.locations and not any(contains_term(metadata, term) for term in self.locations):
            return Decision("review_location", score, f"{reason} · Verify permitted location")
        if (self.work_modes and len(modes) != 1) or (modes == ["remote"] and not self.locations):
            return Decision("review_location", score, f"{reason} · Verify work arrangement and location")
        return Decision("shortlist", score, reason)


def load_search_profile(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Could not read search-profile.json. Re-save it in JobFit.") from exc
    return SearchProfile.parse(payload)


def write_atomic(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            os.replace(temporary, path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def save_search_profile(path, profile):
    values = asdict(profile)
    if not values["resume_text"]:
        del values["resume_text"]
    payload = {"schema_version": 1, **values}
    SearchProfile.parse(payload)
    write_atomic(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def resume_text(path):
    """Read Word paragraph text locally. There is no model call."""
    if Path(path).suffix.lower() != ".docx" or Path(path).stat().st_size > RESUME_LIMIT:
        raise ValueError("Choose a Word .docx resume of 10 MB or less.")
    try:
        with ZipFile(path) as document, document.open("word/document.xml") as word:
            data = word.read(2 * RESUME_LIMIT + 1)
        if len(data) > 2 * RESUME_LIMIT:
            raise ValueError("The resume document exceeds the size limit.")
        root = ElementTree.fromstring(data)
    except (BadZipFile, ElementTree.ParseError, KeyError, RuntimeError) as exc:
        raise ValueError("The file is not a readable Word .docx resume.") from exc
    lines = ["".join(text.text or "" for text in paragraph.iter(WORD_NS + "t"))
             for paragraph in root.iter(WORD_NS + "p")]
    result = "\n".join(line for line in lines if line.strip())
    if not result:
        raise ValueError("No readable text was found in the resume.")
    return result


def import_resume(source, destination):
    source = Path(source)
    resume_text(source)
    if source.resolve() != Path(destination).resolve():
        write_atomic(destination, source.read_bytes())
