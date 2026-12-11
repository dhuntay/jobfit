"""Combine the independent browser and public API observations for the Cresta pilot."""
from copy import deepcopy
import hashlib
import json

from .application_ats import validate_form


CRESTA_KEY = "greenhouse:cresta:5137153008"


def cresta_form(api, browser):
    if any(form["posting_key"] != CRESTA_KEY or form["origin"] != "public" for form in (api, browser)):
        raise ValueError("Cresta pilot observations must match the exact public posting")
    if not any(field["label"].rstrip(" *:").casefold() == "country" for field in browser["fields"]):
        raise ValueError("Rendered country selector could not be confirmed")
    schema = deepcopy(api)
    fields = schema["fields"]
    if not {"first_name", "last_name", "email", "phone", "location", "resume"} <= {field["id"] for field in fields}:
        raise ValueError("Public Cresta form changed; review before preparing")
    for field in fields:
        if field["id"] in {"latitude", "longitude"}:
            field["provider_derived"] = True
        if field["id"] == "location":
            field["key"] = "location"
    fields.append({"id": "pilot-country", "label": "Country", "kind": "text", "key": "phone_country",
                   "required": True, "source_group": "hosted_country_picker"})
    schema["provenance"] = {
        **browser["provenance"], "public_api_source": api["provenance"]["source"],
        "public_api_sha256": api["provenance"]["payload_sha256"],
        "dom_sha256": browser["provenance"]["payload_sha256"],
        "capabilities": "Read-only observation. Hosted pickers, upload and dispatch remain unvalidated",
    }
    schema["provenance"]["payload_sha256"] = hashlib.sha256(json.dumps(
        {"fields": fields, "dom": schema["provenance"]["dom_sha256"]}, sort_keys=True).encode()).hexdigest()
    schema["controlled_pilot"] = True
    return validate_form(schema, CRESTA_KEY)
