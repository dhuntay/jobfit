"""Submission boundary and test confirmation transport."""
from typing import Protocol


class SubmissionTransport(Protocol):
    def submit(self, posting_key: str, envelope: dict, attempt: str) -> dict:
        """Return confirmation evidence for a submitted, immutable payload."""


class FixtureTransport:
    def submit(self, posting_key, envelope, attempt):
        form = envelope["form"]
        if form["origin"] != "fixture" or form["posting_key"] != posting_key:
            raise ValueError("Fixture transport accepts matching local test forms only")
        answers = envelope["answers"]
        for field in form["fields"]:
            condition = field.get("visible_if")
            if condition and answers.get(condition["field"]) != condition["value"]:
                continue
            if field["required"] and field["id"] not in answers:
                raise ValueError("Mock form rejected an incomplete application")
        return {"mode": "simulation", "confirmation": f"SIM-{attempt}",
                "workflow": form["workflow"], "external_contact": False}


def submit_live(*args, **kwargs):
    raise ValueError("Live submission is disabled. No authorized live transport is installed.")
