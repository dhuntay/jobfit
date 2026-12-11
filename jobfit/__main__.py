import argparse
import json
import os
from pathlib import Path
import sqlite3

from agents.exceptions import AgentsException
from openai import OpenAIError, RateLimitError

from .agent import DEFAULT_MODEL, RUBRIC_VERSION, OpenAIEvaluator
from .ollama import (
    DEFAULT_OLLAMA_CONTEXT, DEFAULT_OLLAMA_MAX_OUTPUT, DEFAULT_OLLAMA_MODEL, DEFAULT_OLLAMA_TIMEOUT, DEFAULT_OLLAMA_URL,
    OllamaError, OllamaEvaluator,
)
from .service import evaluate_and_save, load_profile, read_posting
from .store import Store

CATEGORY_NAMES = {
    "professional": "Professional experience",
    "home_lab": "Home lab",
    "ai_projects": "AI/AIOps project",
    "credentials": "Credentials",
}


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def ollama_evaluator(model: str | None) -> OllamaEvaluator:
    return OllamaEvaluator(
        model or os.environ.get("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL,
        base_url=os.environ.get("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_URL,
        timeout=ollama_setting("OLLAMA_TIMEOUT_SECONDS", DEFAULT_OLLAMA_TIMEOUT),
        context=ollama_setting("OLLAMA_NUM_CTX", DEFAULT_OLLAMA_CONTEXT),
        max_output=ollama_setting("OLLAMA_MAX_OUTPUT_TOKENS", DEFAULT_OLLAMA_MAX_OUTPUT),
    )


def ollama_setting(name: str, default: int) -> int:
    try:
        return positive_int(os.environ.get(name) or str(default))
    except (ValueError, argparse.ArgumentTypeError) as exc:
        raise ValueError(f"{name} must be a positive integer.") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate job descriptions against candidate evidence.")
    parser.add_argument("--db", type=Path, default=Path("data", "jobfit.sqlite3"),
                        help="SQLite file (default: data/jobfit.sqlite3)")
    commands = parser.add_subparsers(dest="command", required=True)

    evaluate = commands.add_parser("evaluate", help="evaluate and save one text posting")
    evaluate.add_argument("posting", type=Path, help="path to a plain-text job description")
    evaluate.add_argument("--profile", type=Path, default=Path("profile", "candidate.json"))
    evaluate.add_argument("--provider", choices=("ollama", "openai"),
                          help="default: JOBFIT_PROVIDER, then ollama")
    evaluate.add_argument("--model", help="override the selected provider's model")
    evaluate.add_argument("--json", action="store_true", help="print the saved record as JSON")

    check = commands.add_parser("check-ollama", help="verify local Ollama and the selected model")
    check.add_argument("--model", help="override OLLAMA_MODEL")

    recent = commands.add_parser("list", help="list recent evaluations")
    recent.add_argument("--limit", type=positive_int, default=20)

    show = commands.add_parser("show", help="read a saved evaluation")
    show.add_argument("id", type=positive_int)
    show.add_argument("--json", action="store_true", help="include the saved posting and profile")
    return parser


def print_assessment(record: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(record, indent=2, ensure_ascii=True))
        return
    assessment = record["assessment"]
    print(f"Evaluation #{record['id']} | Job #{record['job_id']} | {record['model']}")
    title = assessment["job_title"] or "Untitled posting"
    employer = assessment["employer"] or "Employer unspecified"
    print(f"{title} | {employer}")
    print(f"Target role: {assessment['target_role'] or 'Outside target roles'}")
    print(f"\n{assessment['summary']}")
    evidence = {item["id"]: item for item in record["profile"]["evidence"]}
    for item in assessment["requirements"]:
        print(f"\n[{item['status'].upper()} / {item['priority']}] {item['posting_quote']}")
        print(f"  {item['rationale']}")
        for evidence_id in item["evidence_ids"]:
            source = evidence[evidence_id]
            category = CATEGORY_NAMES[source["category"]]
            print(f"  {evidence_id} | {category} | {source['source']}")
            print(f"    {source['claim']}")
        if item["follow_up"]:
            print(f"  Follow-up: {item['follow_up']}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = Store(args.db)
    try:
        if args.command == "check-ollama":
            evaluator = ollama_evaluator(args.model)
            evaluator.check()
            print(f"Ollama is reachable at {evaluator.base_url}. Model available: {evaluator.model_name}")
            return 0

        if args.command == "list":
            rows = store.list_recent(args.limit)
            if not rows:
                print("No evaluations saved.")
            for row in rows:
                assessment = row["assessment"]
                title = assessment["job_title"] or "Untitled posting"
                employer = assessment["employer"] or "Employer unspecified"
                print(f"#{row['id']} | {row['created_utc']} | {title} | {employer} | {row['model']}")
            return 0

        if args.command == "evaluate":
            profile = load_profile(args.profile)
            posting = read_posting(args.posting)
            provider = args.provider or os.environ.get("JOBFIT_PROVIDER") or "ollama"
            if provider == "ollama":
                evaluator = ollama_evaluator(args.model)
            elif provider == "openai":
                model = args.model or os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL
                evaluator = OpenAIEvaluator(model)
            else:
                raise ValueError("JOBFIT_PROVIDER must be ollama or openai.")
            evaluation_id = evaluate_and_save(posting, profile, evaluator, store, RUBRIC_VERSION)
        else:
            evaluation_id = args.id
        record = store.get(evaluation_id)
        if record is None:
            parser.exit(1, f"Error: evaluation #{evaluation_id} was not found.\n")
        print_assessment(record, args.json)
        return 0
    except (OSError, ValueError, sqlite3.Error, OllamaError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    except RateLimitError as exc:
        code = exc.code
        reason = code if isinstance(code, str) and code.replace("_", "").isalnum() else "unknown"
        parser.exit(1, f"Error: OpenAI HTTP 429 ({reason}). Check API quota or request limits.\n")
    except (OpenAIError, AgentsException) as exc:
        parser.exit(1, f"Error: evaluation failed ({type(exc).__name__}). "
                    "Check API access, model availability, or retry the posting.\n")


if __name__ == "__main__":
    raise SystemExit(main())
