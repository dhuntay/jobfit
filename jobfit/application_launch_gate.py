"""Prerequisite checks for a future live transport. Live execution is unavailable."""
from dataclasses import dataclass


LIVE_KILL_SWITCH = True


@dataclass(frozen=True)
class Authorization:
    posting_key: str
    employer: str
    workflow: str
    preview_version: str


def submission_blockers(*, scope, authorization, allowlist, previous_attempt, policy_decision):
    reasons = []
    if LIVE_KILL_SWITCH:
        reasons.append("Global live submission kill switch is engaged")
    if (scope.employer, scope.workflow) not in allowlist:
        reasons.append("Employer/workflow is outside the live allowlist")
    if authorization != scope:
        reasons.append("Application-specific authorization is missing or stale")
    if policy_decision != "AUTO_ELIGIBLE":
        reasons.append("Policy decision requires resolution before dispatch")
    if previous_attempt in {"running", "submitting", "uncertain", "submitted", "confirmed"}:
        reasons.append("Previous attempt requires reconciliation or is already confirmed")
    return tuple(reasons)
