"""Readiness and local acceptance for the selected Cresta browser pilot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

from .application_agent import ApplicationLedger, encode
from .application_controlled_browser import AttemptJournal, Mode, Preparation, run_browser_write, run_fixture
from .application_cresta import CRESTA_KEY
from .application_external import ExternalRegistry
from .application_pilot_fixture import SCRIPT, synthetic_config


LEDGER = Path("data/applications/phase4f-cresta.sqlite3")
JOURNAL = Path("data/applications/controlled-browser.sqlite3")
EXTERNAL = Path("data/applications/external-submissions.sqlite3")


def prepared_binding(record):
    draft = record.get("prepared")
    if not draft or not draft["form"].get("controlled_pilot") or record["posting_key"] != CRESTA_KEY:
        raise ValueError("No local Cresta controlled-browser preview")
    form = draft["form"]
    return Preparation(record["posting_key"], record["employer"], form["workflow"],
                       form["provenance"]["payload_sha256"], (draft.get("resume") or {}).get("sha256", ""),
                       hashlib.sha256(encode(draft["answers"]).encode()).hexdigest(), draft["preview_version"])


def local_acceptance(record, journal, node, external):
    binding = prepared_binding(record)
    config = synthetic_config(record["prepared"]["form"], binding.version)
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "PLAYWRIGHT_BROWSERS_PATH", "JOBFIT_PLAYWRIGHT_MODULE",
        "JOBFIT_BROWSER_EXECUTABLE"}}

    def transport(attempt):
        payload = dict(config, attempt=attempt, fixture_name="Cresta Senior Infrastructure Engineer / SRE fixture")
        result = subprocess.run([node, str(SCRIPT)], input=json.dumps(payload), env=env,
                                encoding="utf-8", capture_output=True, timeout=45, check=True)
        observed = json.loads(result.stdout)
        if (observed.get("attempt") != attempt or observed.get("application_version") != binding.version
                or observed.get("confirmation") != "PILOT-SIM-" + binding.version
                or observed.get("external_contact") is not False
                or not all(observed.get(key) is True for key in (
                    "required_validation", "conditional_location", "exact_city_selection", "synthetic_attachment"))):
            raise ValueError("Fixture did not verify the observed application controls")
        return {"mode": "LOCAL_REHEARSAL", "receipt": "FIXTURE-" + attempt,
                "attempt": attempt, "version": binding.version, "external_contact": False,
                "validated": True, "fields_tested": observed["fields_tested"],
                "exact_city_selection": True, "synthetic_attachment": True}

    return run_fixture(journal, binding, transport, external=external)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ledger", type=Path, default=LEDGER)
    cli.add_argument("--node", default="node")
    cli.add_argument("mode", choices=[mode.value for mode in Mode])
    cli.add_argument("id", type=int)
    args = cli.parse_args(argv)
    try:
        ledger = ApplicationLedger(args.ledger, read_only=True, external_registry=EXTERNAL)
        mode = Mode(args.mode)
        record = ledger.view(args.id, private=mode is Mode.LOCAL_REHEARSAL)
        if record["posting_key"] != CRESTA_KEY:
            raise ValueError("Only the selected Cresta pilot is supported here")
        if mode is Mode.READ_ONLY:
            snapshot = json.loads(record["snapshot"])
            value = {"posting": record["posting_key"], "employer": record["employer"],
                     "mode": mode.value, "browser": snapshot.get("browser_inspection"),
                     "blockers": json.loads(record["reasons"])}
        elif mode is Mode.LOCAL_REHEARSAL:
            value = local_acceptance(record, AttemptJournal(JOURNAL), args.node, ExternalRegistry(EXTERNAL))
        else:
            # Deliberately decline before decrypting any candidate data.
            placeholder = Preparation(record["posting_key"], record["employer"], "unapproved", "", "", "", "")
            run_browser_write(mode, placeholder, external=ExternalRegistry(EXTERNAL))
        print(json.dumps(value, indent=2))
    except (ValueError, OSError) as exc:
        cli.exit(1, f"Controlled browser: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
