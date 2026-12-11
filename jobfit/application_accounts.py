"""Tenant-isolated employer accounts for explicitly permitted account adapters."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from urllib.parse import urlsplit

from .application_private import protect


class AccountReview(ValueError):
    """The applicant must resume an account or complete a human-only step."""


class AccountVault:
    def __init__(self, path, *, crypt=protect):
        self.path = Path(path)
        self.crypt = crypt
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS employer_accounts(
                account TEXT PRIMARY KEY, state TEXT NOT NULL, encrypted BLOB NOT NULL)""")

    def read(self, key):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            row = db.execute("SELECT state,encrypted FROM employer_accounts WHERE account=?", (key,)).fetchone()
        if row:
            return row[0], json.loads(self.crypt(row[1], decrypt=True))
        return None, None

    def reserve(self, key, email):
        password = token_urlsafe(32) + "aA7!"
        auth = {"email": email, "password": password}
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            row = db.execute("INSERT OR IGNORE INTO employer_accounts VALUES (?,'registering',?)",
                             (key, self.crypt(json.dumps(auth).encode())))
            if row.rowcount != 1:
                raise AccountReview("Account setup is already recorded; reconcile before trying again")
        return auth

    def transition(self, key, expected, state):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            row = db.execute("UPDATE employer_accounts SET state=? WHERE account=? AND state=?",
                             (state, key, expected))
            if row.rowcount != 1:
                raise AccountReview("Account state changed; reconcile before trying again")


def open_account(adapter, vault, employer, email, *, guard, verifier=None):
    """Continue one tenant. Only the permitted adapter may operate its account portal."""
    origin, tenant = adapter.account_scope()
    url = urlsplit(origin)
    if (adapter.registration_permission(employer, origin, tenant) is not True or url.scheme != "https"
            or not url.hostname or url.username or url.password or url.path not in {"", "/"}
            or url.query or url.fragment or not tenant or not email or "@" not in email):
        raise AccountReview("Employer permission or verified account identity is unavailable")
    key = sha256(json.dumps([origin, tenant, employer.casefold(), email.casefold()]).encode()).hexdigest()
    state, auth = vault.read(key)
    if state in {"registering", "uncertain"}:
        raise AccountReview("Prior registration outcome is uncertain; verify the employer account")
    if state == "active":
        guard()
        if adapter.sign_in(auth) != "signed_in":
            raise AccountReview("Employer sign-in now requires a human")
        return
    if state is None:
        guard()
        lookup = adapter.lookup_account(email)
        if lookup == "signed_in":
            return
        if lookup != "absent":
            raise AccountReview("Account existence or access requires candidate verification")
        if adapter.registration_barrier() is not None:
            raise AccountReview("Account creation requires consent, CAPTCHA, MFA, or another human step")
        guard()
        auth = vault.reserve(key, email)
        try:
            guard()
            result = adapter.register(auth)
        except Exception as exc:
            vault.transition(key, "registering", "uncertain")
            raise AccountReview("Could not verify registration; do not create a duplicate account") from exc
        if result == "signed_in":
            vault.transition(key, "registering", "active")
            return
        if result != "email_pending":
            vault.transition(key, "registering", "uncertain")
            raise AccountReview("Account registration requires candidate review")
        vault.transition(key, "registering", "email_pending")
    if verifier is None:
        raise AccountReview("Employer verification email needs a human; no authorized worker integration")
    guard()
    # The verifier is scoped to the employer's authenticated message and current registration.
    if verifier.verify(adapter, email) is not True:
        raise AccountReview("Employer verification message is missing, ambiguous, or needs a human")
    guard()
    if adapter.sign_in(auth) != "signed_in":
        raise AccountReview("Employer sign-in requires a human after email verification")
    vault.transition(key, "email_pending", "active")
