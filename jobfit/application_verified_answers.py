"""Conservative reuse of verified answers and explicitly authorized standing preferences."""
import re
import unicodedata


def words(label):
    return " ".join(re.findall(r"[a-z0-9]+", label.casefold()))


QUESTIONS = {
    "roper_affiliation": (
        "Have you ever been employed by Roper Technologies or any of its subsidiaries or affiliated companies",
        "Have you ever worked for Roper Technologies or any of its subsidiaries or affiliates",
        "Have you previously been employed by Roper Technologies or any of its subsidiaries or affiliates",
    ),
    "work_authorization": (
        "Are you legally authorized to work in the United States without need for future sponsorship This includes F-1 and OPT",
        "Are you legally authorized to work in the United States", "Are you authorized to work in the US",
        "Are you legally authorized to work in the U.S.", "Are you authorized to work in the United States",
        "Are you legally authorized to work in the US",
    ),
    "us_citizen": ("Are you a U.S. citizen", "Are you a US citizen", "Are you a United States citizen", "U.S. citizenship"),
    "future_sponsorship": (
        "Will you now or in the future require sponsorship for employment visa status",
        "Do you now or will you in the future require sponsorship to work in the United States",
        "Will you require sponsorship now or in the future", "Will you require sponsorship in the future",
        "Do you require visa sponsorship", "Will you now or in the future require visa sponsorship",
        "Will you require employment sponsorship now or in the future",
    ),
    "active_security_clearance": (
        "Do you currently hold an active security clearance", "Do you have an active security clearance",
        "Do you currently have an active US security clearance",
    ),
    "prior_employment": (
        "Have you previously worked for this company", "Have you ever worked for this company",
        "Have you worked for us before", "Have you previously been employed by this company",
        "Have you ever been employed by this company", "Have you previously been employed with us",
    ),
    "friends_or_family": (
        "Do you have any friends or family members currently working at this company",
        "Do you have any friends or family working at this company",
        "Do you have friends or family who work here", "Do you have any friends or family members who work here",
    ),
    "linkedin": ("LinkedIn Profile",),
    "gender": ("Gender", "Please identify your gender"),
    "race": ("Please identify your race", "Race", "Race or ethnicity"),
    "hispanic_or_latino": ("Are you Hispanic/Latino", "Are you Hispanic or Latino", "Hispanic or Latino"),
    "veteran_status": ("Veteran Status", "Protected Veteran Status", "Are you a protected veteran"),
    "veteran_yes_no": ("Are you a veteran", "Do you identify as a veteran"),
    "disability": ("Disability status", "Do you currently have a disability", "Do you have a disability"),
}
KEYS = {words(label): key for key, labels in QUESTIONS.items() for label in labels}
SENSITIVE = {"gender", "race", "hispanic_or_latino", "veteran_status", "veteran_yes_no", "disability"}
DEMOGRAPHIC_GROUPS = {"demographic_questions", "eeoc_questions"}
DECLINE = {"decline to self identify", "prefer not to answer", "i do not wish to answer"}


def candidate_screening_key(label):
    return KEYS.get(words(label))


def sensitive_question(field):
    return (field.get("source_group") in DEMOGRAPHIC_GROUPS
            or candidate_screening_key(field["label"]) in SENSITIVE)


def employer_key(label):
    value = unicodedata.normalize("NFKC", label).casefold().replace("&", " and ")
    return " ".join(re.sub(r"\b(?:incorporated|inc|llc|ltd|corporation|corp)\.?$", "", value).split()).strip(" ,.")


def prior_employment(verified, employer):
    if not employer or not verified.get("previous_employment_default") == "No":
        return None
    identity = employer_key(employer)
    if identity in {employer_key(value) for value in verified.get("verified_employers", [])}:
        return "Yes"
    if identity in {employer_key(value) for value in verified.get("known_employment_affiliates", [])}:
        return None
    return "No" if verified.get("verified_employers") else None


def matched_choice(field, accepted):
    labels = field.get("choice_labels") or {}
    matching = [item for item in field.get("choices", []) if words(str(labels.get(item, item))) in accepted]
    if len(matching) == 1:
        return matching[0]
    return None


def eeo_value(field, verified, key):
    if field["required"] or key not in SENSITIVE or field["kind"] != "choice":
        return None
    scope = "veteran_status" if key == "veteran_yes_no" else key
    if scope not in verified.get("standing_eeo_reuse", []):
        return None
    value = verified.get("voluntary_self_identification", {}).get(scope)
    category = words(field["label"])
    if key == "race" and category == "race or ethnicity":
        return None  # A combined question can have different meanings and options.
    selected = {words(value)} if isinstance(value, str) and value else set()
    if key == "veteran_yes_no":
        selected = {words(verified["veteran_yes_no"])} if verified.get("veteran_yes_no") in {"Yes", "No"} else set()
    elif key == "veteran_status" and category == "are you a protected veteran":
        if selected == {"i am not a protected veteran"}:
            selected.add("no")
    elif key == "disability" and words(value or "") in {"no", "yes"}:
        # Use a current-status answer only for equivalent Yes/No options.
        selected = selected & {"yes", "no"}
    answer = matched_choice(field, selected)
    if answer is None and (selected & DECLINE or scope in verified.get("standing_eeo_decline", [])):
        return matched_choice(field, DECLINE)
    return answer


def verified_screening_answer(field, verified, *, employer=None):
    key = candidate_screening_key(field["label"])
    if key is None and employer and words(field["label"]) in {
            words(f"Have you previously worked for {employer}"),
            words(f"Have you ever been employed by {employer}"),
            words(f"Have you ever worked for {employer}")}:
        key = "prior_employment"
    if sensitive_question(field):
        return key, eeo_value(field, verified, key)
    value = verified.get(key) if key else None
    if key == "prior_employment":
        value = prior_employment(verified, employer)
    elif key == "friends_or_family":
        if not employer:
            return None, None
        known = {employer_key(name): answer for name, answer in verified.get("employer_relationships", {}).items()}
        value = known.get(employer_key(employer), verified.get("friends_or_family_default"))
    if key == "linkedin" and field["kind"] == "text":
        return key, value
    if field["kind"] == "choice" and value in {"Yes", "No"}:
        answer = matched_choice(field, {words(value)})
        if answer is not None:
            return key, answer
    return None, None
