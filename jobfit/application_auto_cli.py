"""Inspect legacy AUTO_APPLY state. Use the JobFit dashboard for manual applications."""
import argparse
import json
from pathlib import Path
import sqlite3

from .application_agent import ApplicationLedger
from .application_auto import AutoQueue
from .application_cli import PROFILE, ROOT_DB
from .application_cresta_run import EXTERNAL, JOURNAL

QUEUE = Path("data/applications/auto-apply-continuous.sqlite3")
VERIFIED = Path("data/applications/phase4.sqlite3")


class TransportSet:
    def __init__(self, lever, greenhouse):
        self.lever, self.greenhouse = lever, greenhouse

    def __len__(self):
        return len(self.lever) + len(self.greenhouse)

    def __contains__(self, key):
        return key in self.greenhouse or key in self.lever

    def __getitem__(self, key):
        return self.greenhouse[key] if key in self.greenhouse else self.lever[key]

    def get(self, key):
        return self[key] if key in self else None


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--queue", type=Path, default=QUEUE)
    cli.add_argument("--discovery", type=Path, default=ROOT_DB)
    cli.add_argument("--profile", type=Path, default=PROFILE)
    cli.add_argument("--lever-contracts", type=Path, help="Local employer-granted Lever transport contracts")
    cli.add_argument("--greenhouse-contracts", type=Path, help="Reviewed public hosted Greenhouse workflows")
    cli.add_argument("--node", default="node")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("observe-lever").add_argument("url")
    commands.add_parser("observe-greenhouse").add_argument("url")
    policy = commands.add_parser("policy")
    policy.add_argument("--import-json", type=Path)
    for name in ("approve-pilot", "activate"):
        commands.add_parser(name).add_argument("--approve-exact", required=True)
    grant = commands.add_parser("grant-standing")
    grant.add_argument("--approve-exact", required=True)
    grant.add_argument("--register-accounts", action="store_true")
    commands.add_parser("revoke-standing")
    commands.add_parser("resume-account-review").add_argument("posting")
    worker = commands.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--interval", type=int, default=15)
    for name in ("status", "stop", "resume"):
        commands.add_parser(name)
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.command in {"worker", "resume", "approve-pilot", "activate", "grant-standing", "resume-account-review"}:
        cli.exit(1, "AUTO_APPLY is retired. Open the JobFit dashboard with python -m jobfit.application_cli dashboard.\n")
    try:
        if args.queue.resolve() in {args.discovery.resolve(), ROOT_DB.resolve(), EXTERNAL.resolve(),
                                     JOURNAL.resolve(), VERIFIED.resolve()}:
            raise ValueError("AUTO_APPLY requires a database separate from discovery and submission history")
        if args.command in {"observe-lever", "observe-greenhouse"}:
            from .application_ats import posting_key
            from .application_browser_liveform import observe_browser
            providers = ("greenhouse:",) if args.command == "observe-greenhouse" else ("lever:", "lever-eu:")
            if not posting_key(args.url).startswith(providers):
                raise ValueError("Use a supported official posting URL")
            _, url, observed = observe_browser(args.url, node=args.node)
            if observed.get("barrier"):
                raise ValueError("Public page is unavailable or requires human access")
            print(json.dumps({"official_url": url, "observation": observed}, indent=2, ensure_ascii=True))
            return
        queue = AutoQueue(args.queue)

        def verified_profile():
            if not VERIFIED.is_file():
                return {}
            try:
                return ApplicationLedger(VERIFIED, read_only=True).setting("verified")
            except (OSError, sqlite3.Error, ValueError):
                return {}

        def transports():
            from .application_lever_transport import load_transports
            from .application_greenhouse_transport import load_hosted_transports
            return TransportSet(
                load_transports(args.lever_contracts, verified_profile, node=args.node) if args.lever_contracts else {},
                load_hosted_transports(args.greenhouse_contracts, verified_profile, node=args.node)
                if args.greenhouse_contracts else {})

        if args.command == "policy" and args.import_json:
            queue.configure(json.loads(args.import_json.read_text(encoding="utf-8-sig")))
        elif args.command == "revoke-standing":
            queue.revoke()
        elif args.command == "stop":
            queue.set_stopped(True)
        value = queue.status()
        if args.lever_contracts is not None or args.greenhouse_contracts is not None:
            value["transport_count"] = len(transports())
        if args.command == "policy":
            value = {key: value[key] for key in ("policy", "policy_sha256", "approved", "pilot_authorized",
                                                "standing_authorized", "account_registration_authorized",
                                                "approved_scope_count", "live_switch_enabled")}
        print(json.dumps(value, indent=2, ensure_ascii=True))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        cli.exit(1, f"AUTO_APPLY: {exc}\n")


if __name__ == "__main__":
    main()
