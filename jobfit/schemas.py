from typing import Literal

from pydantic import BaseModel, ConfigDict

TargetRole = Literal[
    "OpenShift Platform Engineer",
    "Site Reliability Engineer",
    "OpenShift Administrator",
    "AI Infrastructure/AIOps Engineer",
]
EvidenceCategory = Literal["professional", "home_lab", "ai_projects", "credentials"]
Status = Literal["supported", "partial", "gap", "verify"]


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(StrictRecord):
    id: str
    category: EvidenceCategory
    source: str
    claim: str


class Profile(StrictRecord):
    candidate: str
    target_roles: list[TargetRole]
    evidence: list[Evidence]


class Requirement(StrictRecord):
    posting_quote: str
    priority: Literal["required", "preferred", "unspecified"]
    status: Status
    evidence_ids: list[str]
    rationale: str
    follow_up: str


class Assessment(StrictRecord):
    job_title: str
    employer: str
    target_role: TargetRole | None
    summary: str
    requirements: list[Requirement]
