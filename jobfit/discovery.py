"""Phase 2A: read-only ATS job discovery; deliberately independent of Ollama.

Only documented provider-hosted GET endpoints are supported. No login, scraping,
job applications, or JavaScript execution is performed.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

AGGREGATOR_NAMES = {"weworkremotely": "We Work Remotely", "remoteok": "Remote OK"}
VALID_PROVIDERS = {"greenhouse", "lever", "ashby", *AGGREGATOR_NAMES}
TOKEN_RE = re.compile(r"^[a-zA-Z0-9_-]{1,100}$")
MAX_PAGES = 5
USER_AGENT = "JobFitDiscovery/0.1 (+personal read-only job search; contact: user)"


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.parts.append(data)

    def text(self) -> str:
        return re.sub(r"\s+", " ", unescape(" ".join(self.parts))).strip()


from .employer_exclusions import employer_excluded


def plain_text(value: str | None) -> str:
    parser = _PlainText()
    parser.feed(str(value or ""))
    return parser.text()[:18000]


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_url(url: str) -> str:
    parts = urlsplit(url)
    # Strip tracking query fragments; use a stable application URL when possible.
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


@dataclass(frozen=True)
class Job:
    provider: str
    board: str
    company: str
    source_job_id: str
    title: str
    location: str
    workplace: str
    url: str
    description: str
    published: str = ""


@dataclass(frozen=True)
class Decision:
    status: str  # shortlist | review_location | skip
    score: int
    reason: str


def _string(value: Any) -> str:
    return str(value or "").strip()


def parse_greenhouse(payload: dict, board: str, company: str) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        # Do not treat prospect/generic application listings as positions.
        if "internal_job_id" in item and item["internal_job_id"] is None:
            continue
        jobs.append(Job(
            "greenhouse", board, company, str(item["id"]),
            _string(item.get("title")),
            _string((item.get("location") or {}).get("name") if isinstance(item.get("location"), dict) else item.get("location")),
            "", _string(item.get("absolute_url")), plain_text(item.get("content")),
            _string(item.get("updated_at")),
        ))
    return jobs


def parse_lever(payload: list, board: str, company: str) -> list[Job]:
    jobs: list[Job] = []
    for item in payload:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        cats = item.get("categories") or {}
        content = item.get("content") or {}
        desc = " ".join([
            _string(item.get("descriptionPlain")),
            _string(item.get("additionalPlain")),
            plain_text(item.get("description")),
        ])
        if not desc.strip() and isinstance(content, dict):
            desc = plain_text(content.get("description") or "")
        loc = _string(cats.get("location"))
        if not loc and isinstance(item.get("country"), str):
            loc = _string(item["country"])
        jobs.append(Job(
            "lever", board, company, str(item["id"]), _string(item.get("text")),
            loc, _string(item.get("workplaceType")),
            _string(item.get("hostedUrl") or item.get("applyUrl")),
            desc[:18000], _string(item.get("createdAt")),
        ))
    return jobs


def parse_ashby(payload: dict, board: str, company: str) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        if not isinstance(item, dict) or item.get("isListed") is False:
            continue
        url = _string(item.get("jobUrl") or item.get("applyUrl"))
        job_id = _string(item.get("id")) or canonical_url(url)
        if not job_id:
            continue
        workplaces = "Remote" if item.get("isRemote") is True else _string(item.get("workplaceType"))
        jobs.append(Job(
            "ashby", board, company, job_id, _string(item.get("title")),
            _string(item.get("location")), workplaces, url,
            plain_text(item.get("descriptionHtml") or item.get("descriptionPlain") or item.get("description")),
            _string(item.get("publishedAt")),
        ))
    return jobs


def _get_payload(url: str, accept: str, timeout: int) -> bytes:
    req = Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=timeout) as response:
            if int(response.headers.get("Content-Length", "0")) > 8_000_000:
                raise ValueError("Provider response too large")
            body = response.read(8_000_001)
            if len(body) > 8_000_000:
                raise ValueError("Provider response too large")
            return body
    except HTTPError as exc:
        raise RuntimeError(f"Provider HTTP {exc.code}; do not retry rapidly if rate-limited") from exc
    except (URLError, TimeoutError) as exc:
        raise RuntimeError(f"Provider request failed: {type(exc).__name__}") from exc


def get_json(url: str, timeout: int = 25) -> Any:
    return json.loads(_get_payload(url, "application/json", timeout).decode("utf-8"))


def get_rss(url: str, timeout: int = 25) -> bytes:
    return _get_payload(url, "application/rss+xml, application/xml", timeout)


def _listing_url(value: str, host: str) -> str:
    url = urlsplit(value)
    if (url.scheme == "https" and url.netloc.casefold() in {host, f"www.{host}"}
            and url.path.startswith("/remote-jobs/") and url.path.strip("/") != "remote-jobs"):
        return canonical_url(value)
    return ""


def parse_weworkremotely(payload: bytes, board: str) -> list[Job]:
    if b"<!DOCTYPE" in payload.upper():
        raise ValueError("RSS feed must not contain a document type declaration")
    try:
        channel = ElementTree.fromstring(payload).find("channel")
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid We Work Remotely RSS") from exc
    if channel is None:
        raise ValueError("We Work Remotely RSS channel missing")
    jobs = []
    for item in channel.findall("item"):
        company, _, title = _string(item.findtext("title")).partition(":")
        url = _listing_url(_string(item.findtext("link")), "weworkremotely.com")
        if not (company.strip() and title.strip() and url):
            continue
        try:
            posted = parsedate_to_datetime(_string(item.findtext("pubDate"))).isoformat()
        except (TypeError, ValueError):
            posted = ""
        location = ", ".join(dict.fromkeys(
            _string(item.findtext(tag)) for tag in ("state", "country", "region")
            if _string(item.findtext(tag))
        ))
        jobs.append(Job("weworkremotely", board, company.strip(), url, title.strip(),
                        location, "Remote", url, plain_text(item.findtext("description")), posted))
    return jobs


def parse_remoteok(payload: list, board: str) -> list[Job]:
    if not isinstance(payload, list):
        raise ValueError("Expected a list of Remote OK postings")
    jobs = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        url = _listing_url(_string(item.get("url")), "remoteok.com")
        ident, company, title = (_string(item.get(key)) for key in ("id", "company", "position"))
        if ident and company and title and url:
            jobs.append(Job("remoteok", board, company, ident, title, _string(item.get("location")),
                            "Remote", url, plain_text(item.get("description")), _string(item.get("date"))))
    return jobs


def fetch_source(source: dict, requester=None) -> list[Job]:
    provider = source["provider"]
    board = source["board"]
    company = source["company"]
    if provider not in VALID_PROVIDERS or not TOKEN_RE.fullmatch(board):
        raise ValueError("Unsupported provider or invalid board token")
    if not isinstance(company, str) or not company.strip():
        raise ValueError("Company name required")
    if provider == "weworkremotely":
        fetch_rss = requester or get_rss
        return parse_weworkremotely(
            fetch_rss(f"https://weworkremotely.com/categories/{board}.rss"), board)
    requester = requester or get_json
    if provider == "remoteok":
        return parse_remoteok(requester(f"https://remoteok.com/api?{urlencode({'tag': board})}"), board)
    if provider == "greenhouse":
        data = requester(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true")
        return parse_greenhouse(data, board, company)
    if provider == "ashby":
        data = requester(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
        return parse_ashby(data, board, company)
    all_jobs: list[Job] = []
    for page in range(MAX_PAGES):
        params = urlencode({"mode": "json", "limit": 100, "skip": page * 100})
        data = requester(f"https://api.lever.co/v0/postings/{board}?{params}")
        if not isinstance(data, list):
            raise ValueError("Expected a list of Lever postings")
        all_jobs.extend(parse_lever(data, board, company))
        if len(data) < 100:
            break
    return all_jobs


# A targeted match requires role signals and relevant infrastructure technology.
ROLE_RULES = (
    (r"\b(open\s?shift)\b.{0,45}\b(engineer|administrator|admin|architect|specialist|platform)\b|\b(engineer|administrator|admin|architect)\b.{0,45}\bopen\s?shift\b", 95, "OpenShift role"),
    (r"\b(site reliability engineer|site reliability|\bsre\b)\b", 87, "SRE role"),
    (r"\b(ai infrastructure|ai platform|aiops|ml platform|mlops infrastructure)\b", 85, "AI infrastructure role"),
    (r"\b(kubernetes|k8s)\b.{0,30}\b(platform engineer|engineer|administrator)\b|\b(platform engineer|engineer|administrator)\b.{0,30}\b(kubernetes|k8s)\b", 84, "Kubernetes platform role"),
    (r"^(?=.*\bansible\b)(?=.*\b(?:automation|engineer|administrator|admin|architect|consultant|developer|specialist)\b)", 82, "Ansible automation role"),
    (r"\b(platform engineer|cloud platform engineer|infrastructure engineer|devops engineer)\b", 56, "Related platform role"),
)
AUTOMATION_TITLE_RE = re.compile(r"\bautomation (?:engineer|architect|specialist|consultant|developer|administrator)\b")
TEST_AUTOMATION_TITLE_RE = re.compile(r"\b(?:qa|sdet|quality assurance|test(?:ing)?)\b")
ANSIBLE_WORK_RE = re.compile(
    r"\bansible (?:automation platform|tower|playbooks?|roles?)\b"
    r"|\b(?:infrastructure automation|configuration management|provisioning)\b.{0,45}\bansible\b",
    re.DOTALL,
)
SKILL_WEIGHTS = {
    "openshift": 12,
    "kubernetes": 8,
    "argocd": 4,
    "argo cd": 4,
    "gitops": 6,
    "terraform": 4,
    "prometheus": 4,
    "ansible": 4,
    "slo": 4,
    "reliability": 2,
    "helm": 2,
    "linux": 1,
}
CHARLOTTE_METRO = (
    "charlotte", "huntersville", "cornelius", "davidson", "matthews", "pineville",
    "concord", "kannapolis", "mooresville", "gastonia", "belmont", "mint hill",
    "fort mill", "rock hill", "indian trail", "waxhaw", "monroe, nc",
)
US_MARKERS = ("united states", "u.s.", "usa", "us remote", "remote us", "remote - us", "remote within the us", "remote within us", "us-based", "us based", "north america (us)")
# ATS boards format the same geographic restriction differently: Remote, US;
# Remote- US; Remote (US); Remote / US; Remote US; etc.
US_REMOTE_RE = re.compile(
    r"\bremote\s*[-,(/]?\s*(?:us|usa|u\.?s\.?|united states)\b"
    r"|\b(?:us|usa|u\.?s\.?|united states)\s*[-,(/]?\s*remote\b",
    re.IGNORECASE,
)
# User seeks experienced roles. Title-only exclusion, not description-based:
# A senior role may mention mentoring junior engineers in the description.
ENTRY_LEVEL_TITLE_RE = re.compile(
    r"\b(?:jr\.?|junior|entry[ -]?level|new[ -]?grad|intern(?:ship)?|co[ -]?op)\b",
    re.IGNORECASE,
)
FOREIGN_LOCATION_RE = re.compile(
    r"\b(?:canada|mississauga|toronto|vancouver|europe|emea|united kingdom|germany|india|australia|latam)\b",
    re.IGNORECASE,
)
FOREIGN_ONLY = ("canada", "europe", "emea", "united kingdom", "germany", "india", "australia", "latam")


def assess(job: Job) -> Decision:
    if employer_excluded(job.company):
        return Decision("skip", 0, "Employer excluded by permanent policy")
    title = job.title.lower()
    desc = job.description.lower()
    location = " ".join((job.location, job.workplace)).lower()
    if ENTRY_LEVEL_TITLE_RE.search(title):
        return Decision("skip", 0, "Entry-level posting outside configured experienced-role search")
    # Titles must point to relevant jobs. Generic Platform Engineer requires skills.
    role = next(((score, label) for rule, score, label in ROLE_RULES if re.search(rule, title)), None)
    if not role and (AUTOMATION_TITLE_RE.search(title) and not TEST_AUTOMATION_TITLE_RE.search(title)
                     and ANSIBLE_WORK_RE.search(desc)):
        role = (82, "Ansible automation role")
    if not role:
        return Decision("skip", 0, "Title outside configured target role families")
    score, label = role
    matched = [skill for skill in SKILL_WEIGHTS if skill in f"{title} {desc}"]
    if score == 56 and not any(x in matched for x in ("openshift", "kubernetes", "terraform", "gitops", "prometheus", "ansible")):
        return Decision("skip", 0, "Generic platform title without relevant documented technology")
    score = min(100, score + min(20, sum(SKILL_WEIGHTS[x] for x in matched)))
    is_local = any(city in location for city in CHARLOTTE_METRO)
    remote_in_metadata = bool(re.search(r"\bremote\b", location))
    description_says_remote = bool(re.search(r"\bremote\b", desc[:700])) and not bool(
        re.search(r"\b(not remote|no remote|remote (?:work|option|positions?) (?:is|are) not available)\b", desc[:700])
    )
    # Explicit on-site/hybrid outside Charlotte wins over an incidental word "remote"
    # in a long description; descriptions can mention remote teams or restrictions.
    nonremote_metadata = bool(re.search(r"\b(on[ -]?site|hybrid)\b", job.workplace.lower()))
    remote_claim = remote_in_metadata or (description_says_remote and not nonremote_metadata)
    us_location = bool(US_REMOTE_RE.search(location)) or any(m in location for m in US_MARKERS)
    us_desc = bool(US_REMOTE_RE.search(desc[:1100])) or any(m in desc[:1100] for m in US_MARKERS)
    # Country can be part of a title even when ATS location is a city or "Remote".
    # An explicitly U.S.-remote posting still qualifies if it also lists a foreign city.
    foreign_only = bool(FOREIGN_LOCATION_RE.search(f"{location} {title}")) and not us_location
    if job.provider in AGGREGATOR_NAMES:
        if foreign_only:
            return Decision("skip", 0, "Remote role appears restricted outside the U.S.")
        return Decision("review_location", score, f"{label}; verify the employer posting and work location")
    if is_local:
        return Decision("shortlist", score, f"{label}; Charlotte metro location")
    if remote_claim:
        if foreign_only:
            return Decision("skip", 0, "Remote role appears restricted outside the U.S.")
        if us_location or us_desc:
            return Decision("shortlist", score, f"{label}; U.S. remote location")
        return Decision("review_location", score, f"{label}; remote geography requires verification")
    return Decision("skip", 0, "Not U.S. remote or Charlotte-area hybrid/on-site")


class DiscoveryStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("""
            CREATE TABLE IF NOT EXISTS discoveries (
                id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL,
                board TEXT NOT NULL,
                company TEXT NOT NULL,
                source_job_id TEXT NOT NULL,
                title TEXT NOT NULL,
                location TEXT NOT NULL,
                workplace TEXT NOT NULL,
                url TEXT NOT NULL,
                description TEXT NOT NULL,
                posted TEXT NOT NULL,
                first_seen_utc TEXT NOT NULL,
                last_seen_utc TEXT NOT NULL,
                status TEXT NOT NULL,
                score INTEGER NOT NULL,
                reason TEXT NOT NULL,
                revision_sha256 TEXT NOT NULL,
                UNIQUE(provider, board, source_job_id)
            )""")
            connection.execute("CREATE INDEX IF NOT EXISTS discovery_status_score ON discoveries(status, score DESC)")

    @contextmanager
    def _connect(self):
        # sqlite3.Connection.__exit__ commits/rolls back but DOES NOT close.
        # Explicitly close so Windows can delete SQLite files in temp directories.
        db = sqlite3.connect(self.path, timeout=15)
        db.create_function("employer_excluded", 1, employer_excluded, deterministic=True)
        try:
            with db:
                yield db
        finally:
            db.close()

    def save(self, job: Job, decision: Decision) -> None:
        if not job.title or not job.source_job_id or not job.url:
            return
        timestamp = now_utc()
        hash_value = hashlib.sha256(json.dumps(asdict(job), sort_keys=True).encode()).hexdigest()
        with self._connect() as db:
            db.execute("""
              INSERT INTO discoveries(provider,board,company,source_job_id,title,location,workplace,url,
                  description,posted,first_seen_utc,last_seen_utc,status,score,reason,revision_sha256)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(provider,board,source_job_id) DO UPDATE SET
                  company=excluded.company,title=excluded.title,location=excluded.location,
                  workplace=excluded.workplace,url=excluded.url,description=excluded.description,
                  posted=excluded.posted,last_seen_utc=excluded.last_seen_utc,
                  status=excluded.status,score=excluded.score,reason=excluded.reason,
                  revision_sha256=excluded.revision_sha256
            """, (job.provider, job.board, job.company, job.source_job_id, job.title, job.location,
                  job.workplace, job.url, job.description, job.published,
                  timestamp, timestamp, decision.status, decision.score, decision.reason, hash_value))

    def list(self, statuses: tuple[str, ...] = ("shortlist", "review_location"), limit: int = 30) -> list[dict]:
        placeholders = ",".join("?" * len(statuses))
        query = f"SELECT id,company,title,location,status,score,url,reason,first_seen_utc FROM discoveries WHERE status IN ({placeholders}) AND NOT employer_excluded(company) ORDER BY score DESC, last_seen_utc DESC LIMIT ?"
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, (*statuses, limit))]

    def count(self) -> int:
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM discoveries").fetchone()[0]


def load_sources(path: Path) -> list[dict]:
    obj = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    entries = obj.get("sources")
    if not isinstance(entries, list):
        raise ValueError("Expected JSON object with sources array")
    for s in entries:
        if not isinstance(s, dict) or s.get("provider") not in VALID_PROVIDERS or not TOKEN_RE.fullmatch(str(s.get("board", ""))) or not str(s.get("company", "")).strip():
            raise ValueError("Source must have supported provider, validated board token, and company")
    return entries
