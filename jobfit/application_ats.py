"""ATS identity and form inspection. Transport here is read-only."""
from __future__ import annotations

import json
import hashlib
from html import unescape
from .discovery import plain_text
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

HOSTS = {
    "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever", "jobs.eu.lever.co": "lever", "jobs.ashbyhq.com": "ashby",
}


def posting_key(url):
    u = urlsplit(url)
    provider = HOSTS.get(u.netloc.lower())
    parts = u.path.strip("/").split("/")
    if provider == "greenhouse" and len(parts) == 3 and parts[1] == "jobs" and parts[2].isdigit():
        board, ident = parts[0], parts[2]
    elif provider in {"lever", "ashby"} and (len(parts) == 2 or len(parts) == 3 and parts[2] == "apply"):
        board, ident = parts[:2]
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", ident):
            raise ValueError("Invalid ATS posting ID")
        if provider == "lever" and u.netloc.lower() == "jobs.eu.lever.co":
            provider = "lever-eu"
    elif u.scheme == "https" and u.hostname and not u.username and not u.password:
        return "unsupported:" + u.netloc.lower() + u.path.rstrip("/")
    else:
        raise ValueError("Posting must use HTTPS")
    if u.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9_-]+", board):
        raise ValueError("Invalid ATS posting URL")
    return f"{provider}:{board.lower()}:{ident.lower()}"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _get_json(url):
    with build_opener(NoRedirect()).open(url, timeout=15) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Public response exceeded the size limit")
    return json.loads(raw)


def greenhouse_form(key, get_json=_get_json):
    provider, board, ident = key.split(":")
    if provider != "greenhouse" or not re.fullmatch(r"[a-z0-9_-]+", board) or not re.fullmatch(r"[0-9]+", ident):
        raise ValueError("Only Greenhouse supports live form inspection")
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{ident}?questions=true"
    data = get_json(url)
    if str(data.get("id")) != ident or not isinstance(data.get("questions"), list) or not data["questions"]:
        raise ValueError("Greenhouse did not return matching form requirements")
    fields = []
    standard = {"first_name", "last_name", "email", "phone", "resume"}
    types = {"input_text": "text", "textarea": "text", "input_file": "file",
             "multi_value_single_select": "choice", "input_checkbox": "consent"}
    for group in ("questions", "location_questions", "compliance", "eeoc_questions"):
        questions = data.get(group)
        if questions is None:
            continue
        if not isinstance(questions, list):
            fields.append({"id": group, "label": group, "kind": "unsupported", "required": True})
            continue
        for question in questions:
            options = question.get("fields", [])
            label = plain_text(unescape(question.get("label") or ""))[:250] or "Unrecognized Greenhouse question"
            required = question.get("required") is not False
            if group == "compliance" and not options and question.get("description") and not question.get("label"):
                fields.append({"id": f"compliance-info-{len(fields)}", "label": "Compliance instructions",
                               "kind": "unsupported", "required": question.get("required") is True,
                               "source_group": group, "description": plain_text(unescape(question["description"]))[:2000]})
                continue
            # Greenhouse sometimes offers attachment OR text for a single question.
            files = [field for field in options if field.get("type") == "input_file"]
            if len(files) == 1 and files[0].get("name") == "resume":
                options = files
            if len(options) != 1:
                fields.append({"id": f"{group}-{len(fields)}", "label": label,
                               "kind": "unsupported", "required": required, "source_group": group,
                               "alternative_types": [field.get("type") for field in options]})
                continue
            field = options[0]
            name = field["name"]
            fields.append({"id": name, "label": label, "required": required,
                           "source_group": group, "source_type": field.get("type"),
                           "kind": types.get(field.get("type"), "unsupported"),
                           "key": name if group == "questions" and name in standard else None,
                           "choices": [str(value["value"]) for value in field.get("values") or []],
                           "choice_labels": {str(value["value"]): value.get("label", str(value["value"]))
                                             for value in field.get("values") or []}})
    demographics = data.get("demographic_questions")
    if demographics:
        questions = demographics.get("questions") if isinstance(demographics, dict) else None
        if not isinstance(questions, list):
            questions = [{"id": "unknown", "label": "Unrecognized demographic questions"}]
        for question in questions:
            choice = question.get("type") == "multi_value_single_select"
            options = {str(item["id"]): item["label"] for item in question.get("answer_options") or []
                       if isinstance(item, dict) and "id" in item and isinstance(item.get("label"), str)
                       and not item.get("free_form")}
            fields.append({"id": f"demographic-{question['id']}", "label": question["label"],
                           "kind": "choice" if choice and options else "unsupported",
                           "required": question.get("required") is True,
                           "choices": list(options), "choice_labels": options,
                           "source_group": "demographic_questions", "source_type": question.get("type")})
    for index, rule in enumerate(data.get("data_compliance") or []):
        for flag, label in (("requires_processing_consent", "Processing consent"),
                            ("requires_retention_consent", "Retention consent"),
                            ("requires_consent", "Data compliance consent")):
            if flag == "requires_consent" and any(key in rule for key in
                                                  ("requires_processing_consent", "requires_retention_consent")):
                continue
            if rule.get(flag) is True:
                fields.append({"id": f"consent-{index}-{flag}", "label": label, "kind": "consent",
                               "required": True, "source_group": "data_compliance", "policy": rule})
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return validate_form({"posting_key": key, "workflow": "greenhouse-job-board", "origin": "public",
                          "fields": fields, "provenance": {"schema": 1, "method": "GET", "source": url,
                          "observed_at": datetime.now(timezone.utc).isoformat(),
                          "payload_sha256": hashlib.sha256(payload).hexdigest()}}, key)


def validate_form(form, key):
    if form["posting_key"] != key or not form["workflow"] or form["origin"] not in {"fixture", "public"}:
        raise ValueError("Form does not match the posting or has an unknown origin")
    fields = form["fields"]
    if not isinstance(fields, list) or not fields:
        raise ValueError("Form contains no fields")
    seen = set()
    for field in fields:
        ident = field["id"]
        if not isinstance(ident, str) or not ident or ident in seen or not field["label"]:
            raise ValueError("Invalid or duplicate form field ID")
        if type(field["required"]) is not bool:
            raise ValueError("Form field required flag must be Boolean")
        seen.add(ident)
    return form
