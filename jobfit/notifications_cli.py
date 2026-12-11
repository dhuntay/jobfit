"""Report-backed desktop notification dispatcher. Run after a successful monitor scan."""
from __future__ import annotations

import argparse
from pathlib import Path

from .notifications import NotificationError, dispatch, windows_balloon


def run(argv=None) -> int:
    parser = argparse.ArgumentParser(description="JobFit notifications (no applications or LLM)")
    parser.add_argument("--reports", type=Path, default=Path("data/reports"))
    parser.add_argument("--state", type=Path, default=Path("data/alerts/notification-state.json"))
    parser.add_argument("--inbox", type=Path, default=Path("data/alerts/latest.md"))
    parser.add_argument("--toast-script", type=Path, default=Path("scripts/Show-JobFitToast.ps1"))
    exclusive = parser.add_mutually_exclusive_group()
    exclusive.add_argument("--dry-run", action="store_true")
    exclusive.add_argument("--baseline", action="store_true")
    exclusive.add_argument("--test-toast", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.test_toast:
            windows_balloon([{
                "title": "Test notification", "company": "JobFit", "url": "https://example.org/test"
            }], args.toast_script)
            print("Desktop notification requested; check Windows notifications/Do Not Disturb settings if invisible.")
            return 0
        mode = "baseline" if args.baseline else ("dry-run" if args.dry_run else "toast")
        result = dispatch(args.reports, args.state, args.inbox, mode=mode, toast_script=args.toast_script)
    except (OSError, ValueError, TimeoutError, NotificationError) as exc:
        parser.exit(1, f"JobFit notification error: {exc}\n")
    print(f"Known new shortlisted jobs: {result['known']}; pending: {result['pending']}; "
          f"dispatched: {result['dispatched']}; baselined: {result['baselined']}")
    if mode == "toast" and result["dispatched"]:
        print(f"Notification inbox: {args.inbox}")
        print("Desktop notification requested; display and user attention cannot be guaranteed.")
    elif mode == "dry-run":
        print("Dry run: no notifications or files changed.")
    elif mode == "baseline":
        print("Existing archived jobs acknowledged; only future new shortlist jobs can alert.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
