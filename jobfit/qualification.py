"""Phase 2C: offline, evidence-grounded ranking of saved job discoveries.

This is NOT a qualification decision. It matches *mentions* in job descriptions to
candidate profile evidence and preserves professional versus lab distinctions.
No model, network, job application, or database write occurs.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from .discovery import plain_text
from .eligibility import find_review_flags, load_saved_shortlist


@dataclass(frozen=True)
class Signal:
    key: str
    label: str
    pattern: str
    weight: int


# Signal detection is intentionally explainable and conservative. A mention in a
# posting is not necessarily a mandatory requirement. Avoid short substring tests
# (e.g., matching "go" inside "ongoing" or "ai" inside "maintain").
SIGNALS: tuple[Signal, ...] = (
    Signal("openshift", "OpenShift", r"\bopen[\s-]?shift\b", 10),
    Signal("kubernetes", "Kubernetes", r"\b(?:kubernetes|k8s)\b", 9),
    Signal("sre", "SRE / reliability", r"\b(?:site reliability|\bsre\b|reliability engineering)\b", 8),
    Signal("slo", "SLI / SLO / error budgets", r"\b(?:slis?|slos?|service[- ]level (?:indicators?|objectives?)|error budgets?)\b", 7),
    Signal("prometheus", "Prometheus / Alertmanager", r"\b(?:prometheus|alertmanager)\b", 6),
    Signal("terraform", "Terraform", r"\bterraform\b", 7),
    Signal("ansible", "Ansible", r"\bansible\b", 6),
    Signal("argocd", "Argo CD", r"\bargo\s*cd\b|\bargocd\b", 6),
    Signal("gitops", "GitOps", r"\bgitops\b", 6),
    Signal("helm", "Helm", r"\bhelm\b", 5),
    Signal("python", "Python", r"\bpython\b", 6),
    Signal("go", "Go / Golang", r"\b(?:go|golang)\b", 5),
    Signal("aws", "AWS", r"\b(?:aws|amazon web services)\b", 6),
    Signal("azure", "Azure", r"\bazure\b", 5),
    Signal("gcp", "Google Cloud", r"\b(?:gcp|google cloud)\b", 5),
    Signal("linux", "Linux", r"\blinux\b", 3),
    Signal("jenkins", "Jenkins", r"\bjenkins\b", 4),
    Signal("cicd", "CI/CD", r"\bci\s*/\s*cd\b|\bcontinuous (?:integration|delivery|deployment)\b", 4),
    Signal("docker", "Docker", r"\bdocker\b", 4),
    Signal("vault", "HashiCorp Vault", r"\b(?:hashicorp\s+)?vault\b", 4),
    Signal("rbac", "RBAC", r"\brbac\b|\brole[- ]based access\b", 4),
    Signal("networkpolicies", "NetworkPolicies", r"\bnetwork\s*polic(?:y|ies)\b", 4),
    Signal("grafana", "Grafana", r"\bgrafana\b", 3),
    Signal("splunk", "Splunk", r"\bsplunk\b", 3),
    Signal("dynatrace", "Dynatrace", r"\bdynatrace\b", 3),
    Signal("kafka", "Kafka", r"\bkafka\b", 3),
    Signal("kubevirt", "OpenShift Virtualization / KubeVirt", r"\b(?:kubevirt|openshift virtualization)\b", 5),
    Signal("gpu_operator", "NVIDIA GPU Operator", r"\b(?:nvidia\s+)?gpu\s+operator\b", 7),
    Signal("mcp", "Model Context Protocol", r"\b(?:model context protocol|mcp)\b", 3),
    Signal("qdrant", "Qdrant", r"\bqdrant\b", 3),
    Signal("rag", "Retrieval-augmented generation", r"\brag\b|\bretrieval[- ]augmented generation\b", 3),
    Signal("ollama", "Ollama", r"\bollama\b", 3),
    Signal("cka", "CKA credential", r"\bcka\b|\bcertified kubernetes administrator\b", 4),
)

# Professional-level evidence and personal projects MUST remain distinct.
PROFESSIONAL = "professional"
PROJECT_CATEGORIES = {"home_lab", "ai_projects"}
CREDENTIAL = "credentials"


def _hits(text: str) -> set[str]:
    return {s.key for s in SIGNALS if re.search(s.pattern, text, re.IGNORECASE)}


def load_profile(path: Path) -> list[dict[str, str]]:
    """Load local, existing evidence profile. No external enrichment/guesses."""
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    evidence = raw.get("evidence") if isinstance(raw, dict) else None
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("Candidate profile must contain a non-empty 'evidence' list")
    result: list[dict[str, str]] = []
    ids: set[str] = set()
    for item in evidence:
        if not isinstance(item, dict):
            raise ValueError("Each evidence record must be an object")
        record = {field: item.get(field) for field in ("id", "category", "claim")}
        if any(not isinstance(v, str) or not v.strip() for v in record.values()):
            raise ValueError("Each evidence record needs id, category and claim")
        if record["id"] in ids:
            raise ValueError(f"Duplicate evidence id: {record['id']}")
        ids.add(record["id"])
        result.append(record)
    return result


def _role_priority(title: str) -> int:
    if re.search(r"\bopen[\s-]?shift\b", title, re.I):
        return 30
    if re.search(r"\b(?:site reliability|sre)\b", title, re.I):
        return 26
    if re.search(r"\b(?:ai infrastructure|aiops|ml platform|mlops)\b", title, re.I):
        return 24
    if re.search(r"\b(?:platform|infrastructure|devops)\b", title, re.I):
        return 18
    return 0


def index_profile_evidence(evidence: list[dict[str, str]]) -> dict[str, dict[str, list[str]]]:
    """Compute skill signals once for the entire candidate profile."""
    index: dict[str, dict[str, list[str]]] = {}
    for record in evidence:
        for key in _hits(record["claim"]):
            index.setdefault(key, {}).setdefault(record["category"], []).append(record["id"])
    return index


def rank_job(job: dict[str, Any], evidence_index: dict[str, dict[str, list[str]]]) -> dict[str, Any]:
    """Rank one discovered posting; never equate a keyword hit with a requirement."""
    description = plain_text(job.get("description") or "")
    title = str(job.get("title") or "")
    matched_keys = _hits(f"{title} {description}")
    professional: list[dict[str, Any]] = []
    projects: list[dict[str, Any]] = []
    credentials: list[dict[str, Any]] = []
    not_documented: list[str] = []
    points = _role_priority(title)
    for signal in SIGNALS:
        if signal.key not in matched_keys:
            continue
        sources = evidence_index.get(signal.key, {})
        prof_ids = sources.get(PROFESSIONAL, [])
        project_ids = [r for category in ("home_lab", "ai_projects") for r in sources.get(category, [])]
        credential_ids = sources.get(CREDENTIAL, [])
        if prof_ids:
            professional.append({"name": signal.label, "evidence_ids": prof_ids[:4]})
            points += signal.weight
        elif project_ids:
            projects.append({"name": signal.label, "evidence_ids": project_ids[:4]})
            points += max(1, signal.weight // 3)
        elif credential_ids:
            # Listing a credential, without currency/expiration evidence, does not
            # establish that the user currently satisfies a credential requirement.
            credentials.append({"name": signal.label, "evidence_ids": credential_ids[:4],
                                "status": "listed; validity unverified"})
        else:
            not_documented.append(signal.label)
    flags = find_review_flags(job.get("description") or "", title=title)
    seniority_check = bool(re.search(r"\b(?:principal|staff|distinguished|director|head of)\b", title, re.I))
    return {
        "id": job["id"], "title": title, "company": job["company"],
        "location": job["location"], "url": job["url"], "discovery_score": job["score"],
        "status": job["status"], "evidence_priority_points": points,
        "professional_evidence": professional, "personal_project_evidence": projects,
        "listed_credentials_unverified": credentials,
        "mentioned_but_not_documented": not_documented,
        "explicit_eligibility_flags": [{"category": x.category, "excerpt": x.excerpt} for x in flags],
        "seniority_review": seniority_check,
    }


def rank_saved_jobs(db_path: Path, profile_path: Path, limit: int = 30) -> list[dict[str, Any]]:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1..1000")
    # Database reader uses SQLite mode=ro and explicitly closes on Windows.
    jobs = load_saved_shortlist(db_path, limit=1000)
    evidence_index = index_profile_evidence(load_profile(profile_path))
    ranked = [rank_job(job, evidence_index) for job in jobs]
    return sorted(ranked, key=lambda r: (-r["evidence_priority_points"],
                                          -r["discovery_score"], r["company"], r["title"]))[:limit]



def rank_search_results(db_path: Path) -> list[dict[str, Any]]:
    """Use the stored profile score without adding legacy infrastructure weights."""
    ranked = []
    for job in load_saved_shortlist(db_path, limit=1000):
        title = job["title"]
        flags = find_review_flags(job["description"], title=title)
        ranked.append({
            "id": job["id"], "title": title, "company": job["company"],
            "location": job["location"], "url": job["url"], "status": job["status"],
            "discovery_score": job["score"], "evidence_priority_points": job["score"],
            "professional_evidence": [], "personal_project_evidence": [],
            "listed_credentials_unverified": [], "mentioned_but_not_documented": [],
            "explicit_eligibility_flags": [{"category": flag.category, "excerpt": flag.excerpt} for flag in flags],
            "seniority_review": False,
        })
    return sorted(ranked, key=lambda job: (-job["discovery_score"], job["company"], job["title"]))
