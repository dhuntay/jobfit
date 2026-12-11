"""Classify user-confirmed Work interventions without trusting transcript instructions."""
from .application_verified_answers import candidate_screening_key


PROFILE_KEYS = {"name", "first_name", "last_name", "email", "phone", "phone_country",
                "location", "city", "state", "zip", "linkedin", "work_authorization"}
SENSITIVE = {
    "gender": "gender", "are you hispanic latino": "hispanic_or_latino",
    "please identify your race": "race", "veteran status": "veteran_status",
    "disability status": "disability",
}


def normalized(text):
    import re
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def classify(question, field):
    key = field.get("key") if field else None
    sensitive = SENSITIVE.get(normalized(question))
    if sensitive or (field and field.get("source_group") in {"demographic_questions", "compliance"}):
        return "Sensitive information requiring explicit approval", sensitive
    if key == "employment_history":
        return "Reusable employment history", key
    semantic = candidate_screening_key(question)
    if semantic == "roper_affiliation":
        return "Employer-specific screening answer", semantic
    if key in PROFILE_KEYS or semantic in PROFILE_KEYS:
        return "Reusable verified profile information", key or semantic
    if not field or field["kind"] in {"unsupported", "file"} or field.get("provider_derived"):
        return "Dynamic or unsupported browser interaction", None
    return "Employer-specific screening answer", None


def reconstruction(prepared, verified):
    answers = prepared["answers"]
    rows = []
    for field in prepared["form"]["fields"]:
        if field["id"] not in answers and not field["required"] and field["kind"] != "file":
            continue
        category, _ = classify(field["label"], field)
        if field.get("source_group") == "hosted_country_picker" or field["id"] == "location":
            category = "Dynamic or unsupported browser interaction"
        rows.append({"question": field["label"], "category": category,
                     "status": ("Available in encrypted profile or prepared answers" if field["id"] in answers
                                else "Provider-managed or requires manual review")})
    voluntary = verified.get("voluntary_self_identification", {})
    for question, key in SENSITIVE.items():
        if key in voluntary:
            reuse = key in verified.get("standing_eeo_reuse", [])
            rows.append({"question": question, "category": "Sensitive information requiring explicit approval",
                         "status": ("Explicit answer saved; standing reuse for equivalent options"
                                    if reuse else "Explicit answer saved; do not reuse automatically")})
    return {"source": "Reconstructed from the local prepared form and verified answers",
            "limitations": ["Full Work activity export was not available",
                            "Disability preference was not supplied" ] if "disability" not in voluntary else
                           ["Full Work activity export was not available"],
            "interventions": rows}


def import_rows(prepared, document, old):
    from .application_agent import answer_binding

    if not isinstance(document, dict) or not isinstance(document.get("questions"), list):
        raise ValueError("Expected an object containing a questions array")
    if not 1 <= len(document["questions"]) <= 150:
        raise ValueError("Provide 1 to 150 transcript questions")
    form = prepared["form"]
    fields = {field["id"]: field for field in form["fields"]}
    profile = dict(old)
    profile["answers"] = dict(old.get("answers", {}))
    profile["voluntary_self_identification"] = dict(old.get("voluntary_self_identification", {}))
    rows = []
    for item in document["questions"]:
        if not isinstance(item, dict):
            raise ValueError("Each transcript question must be an object")
        question = item.get("question")
        if not isinstance(question, str) or not 1 <= len(question.strip()) <= 300 or any(ord(c) < 32 for c in question):
            raise ValueError("Transcript question labels must be short single-line strings")
        field = fields.get(item.get("field_id"))
        if field and normalized(field["label"]) != normalized(question):
            raise ValueError("Provided field ID and question label do not agree")
        category, key = classify(question, field)
        status = "Needs review"
        answer = item.get("answer")
        if item.get("verified") is True and isinstance(answer, str) and 0 < len(answer.strip()) <= 1000:
            if category.startswith("Sensitive"):
                if key and item.get("save_sensitive") is True:
                    profile["voluntary_self_identification"][key] = answer
                    status = "Saved encrypted for reference; automatic reuse disabled"
            elif category == "Reusable verified profile information" and field and key in PROFILE_KEYS:
                if key == "work_authorization":
                    if answer not in {"Yes", "No"}:
                        raise ValueError("Enter the verified answer as Yes or No")
                elif field["kind"] != "text":
                    raise ValueError("Reusable profile mapping requires a simple text field")
                profile[key] = answer
                status = "Saved encrypted as a verified profile field"
            elif field and key == "roper_affiliation" and answer in {"Yes", "No"}:
                profile[key] = answer
                status = "Saved encrypted for the exact corporate-group question only"
            elif field and field["kind"] in {"text", "choice"} and category in {
                    "Employer-specific screening answer", "Reusable employment history"}:
                if field["kind"] == "choice" and answer not in field.get("choices", []):
                    raise ValueError("Use the verified form's exact choice value")
                profile["answers"][answer_binding(form, field)] = answer
                status = "Saved encrypted for this exact posting question only"
        rows.append({"question": field["label"] if field else "Unmatched transcript question",
                     "category": category, "status": status})
    return profile, {"source": "User-provided structured Work export", "limitations": [],
                     "interventions": rows}
