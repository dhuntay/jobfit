"""Run the exact public pilot schema locally with synthetic values only."""
import argparse
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess

from .application_agent import ApplicationLedger
from .application_pilot import PILOT_KEY
from .application_pilot_journal import BeforeDispatchError, PilotJournal


SCRIPT = Path(__file__).resolve().parent.parent / "scripts/jobfit-centralreach-pilot.cjs"


def synthetic_config(form, version):
    from docx import Document

    result = [{"id": "pilot-country", "label": "Country", "kind": "choice", "required": True,
               "choices": [{"value": "synthetic", "label": "Synthetic country"}]}]
    for field in form["fields"]:
        ident = field["id"]
        if ident in {"pilot-country", "latitude", "longitude"} or not (field["required"] or ident == "resume"):
            continue
        if field["kind"] not in {"text", "choice", "file", "consent"}:
            raise ValueError(f"Cannot rehearse required unsupported control: {ident}")
        if field["kind"] == "choice" and not field["choices"]:
            raise ValueError(f"Required choice has no observed options: {ident}")
        result.append({"id": ident, "label": field["label"], "required": field["required"],
                       "kind": "checkbox" if field["kind"] == "consent" else field["kind"],
                       "choices": [{"value": value, "label": field.get("choice_labels", {}).get(value, value)}
                                   for value in field.get("choices", [])]})
    if not {"location", "resume"} <= {field["id"] for field in result}:
        raise ValueError("Fixture requires the observed location and resume fields")
    doc = Document()
    doc.add_paragraph("Synthetic CentralReach fixture document. This is not an applicant resume.")
    data = BytesIO()
    doc.save(data)
    return {"version": version, "fields": result,
            "synthetic_docx": base64.b64encode(data.getvalue()).decode("ascii")}


def run_fixture(ledger, ident, journal, node):
    record = ledger.view(ident, private=True)
    prepared = record.get("prepared", {})
    form = prepared.get("form", {})
    if record["posting_key"] != PILOT_KEY or not form.get("pilot"):
        raise ValueError("The record does not contain a prepared CentralReach pilot")
    version = prepared["preview_version"]
    config = synthetic_config(form, version)
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
                                     "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                                     "PLAYWRIGHT_BROWSERS_PATH", "JOBFIT_PLAYWRIGHT_MODULE",
                                     "JOBFIT_BROWSER_EXECUTABLE"}}

    def transport(attempt):
        try:
            response = subprocess.run([node, str(SCRIPT)], input=json.dumps(dict(config, attempt=attempt)),
                                      env=environment, encoding="utf-8", capture_output=True, timeout=45, check=True)
        except FileNotFoundError as exc:
            raise BeforeDispatchError("Node could not start. A fresh local attempt is safe.") from exc
        return json.loads(response.stdout)

    return journal.dispatch(mode="fixture", posting=PILOT_KEY, version=version, transport=transport)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=Path("data/applications/phase4d-review.sqlite3"))
    parser.add_argument("--journal", type=Path, default=Path("data/applications/phase4d-fixture.sqlite3"))
    parser.add_argument("--node", default="node")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run").add_argument("id", type=int)
    sub.add_parser("history")
    sub.add_parser("reconcile").add_argument("receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.ledger.resolve() == args.journal.resolve() or (
            args.ledger.exists() and args.journal.exists() and args.ledger.samefile(args.journal)
        ):
            raise ValueError("Keep fixture and application databases separate")
        journal = PilotJournal(args.journal)
        if args.command == "run":
            result = run_fixture(ApplicationLedger(args.ledger, read_only=True), args.id, journal, args.node)
        elif args.command == "reconcile":
            result = journal.reconcile_fixture(PILOT_KEY, json.loads(args.receipt.read_text(encoding="utf-8")))
        else:
            result = journal.history(PILOT_KEY)
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, BeforeDispatchError) as exc:
        parser.exit(1, f"Pilot fixture: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
