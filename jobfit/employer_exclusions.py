"""Employer exclusions shared by discovery and application processing.

No employers are excluded by default. Exclusions come only from the
user's local settings (policy blocked_employers / profile terms).
"""
import re
import unicodedata


# No built-in exclusions: new installs exclude nobody.
PERMANENT_EMPLOYER_EXCLUSIONS = ()
_LEGAL_SUFFIX = re.compile(r"(?:\s+|,\s*)(?:incorporated|inc|corporation|corp|limited|ltd|llc|llp)\.?$")


def employer_key(name):
    if not isinstance(name, str):
        return ""
    name = unicodedata.normalize("NFKC", name).casefold().strip()
    name = _LEGAL_SUFFIX.sub("", name)
    return "".join(character for character in name if character.isalnum())


_PERMANENT_KEYS = frozenset(map(employer_key, PERMANENT_EMPLOYER_EXCLUSIONS))


def employer_excluded(name, extra=()):
    key = employer_key(name)
    return bool(key) and (key in _PERMANENT_KEYS or any(key == employer_key(item) for item in extra))


def require_allowed_employer(name, extra=()):
    if employer_excluded(name, extra):
        raise ValueError("Employer is excluded from applications")
