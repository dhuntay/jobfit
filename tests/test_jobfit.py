import asyncio
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx2
from agents import Agent, OpenAIResponsesModel
from openai import AsyncOpenAI

from jobfit.__main__ import main
from jobfit.agent import DEFAULT_MODEL, RUBRIC_VERSION, OpenAIEvaluator
from jobfit.schemas import Assessment, Requirement
from jobfit.service import evaluate_and_save, load_profile, read_posting
from jobfit.store import Store

ROOT = Path(__file__).resolve().parents[1]
PROFILE_PATH = ROOT / "tests/fixtures/candidate.json"
EXAMPLE = ROOT / "tests/fixtures/posting.txt"

ASSESSMENT = Assessment(
    job_title="AI Infrastructure Engineer",
    employer="Example Systems (fictional)",
    target_role="AI Infrastructure/AIOps Engineer",
    summary="Production OpenShift and lab AIOps are documented. GPU scheduling is a gap.",
    requirements=[
        Requirement(
            posting_quote="Operate production Kubernetes or OpenShift clusters.",
            priority="required", status="supported", evidence_ids=["P01"],
            rationale="The fictional infrastructure role documents production OpenShift administration.",
            follow_up="",
        ),
        Requirement(
            posting_quote="Write Python automation for platform operations.",
            priority="required", status="supported", evidence_ids=["P07", "P10"],
            rationale="The resume documents Python deployment and infrastructure automation.",
            follow_up="",
        ),
        Requirement(
            posting_quote="Own production GPU scheduling on Kubernetes using the NVIDIA GPU Operator.",
            priority="required", status="gap", evidence_ids=[],
            rationale="The profile does not document GPU scheduling or the NVIDIA GPU Operator.",
            follow_up="Confirm whether there is an undocumented GPU platform project.",
        ),
        Requirement(
            posting_quote="Hold an active Certified Kubernetes Administrator (CKA) credential.",
            priority="required", status="verify", evidence_ids=["C01"],
            rationale="CKA is listed without an expiration date.",
            follow_up="Confirm the credential is current.",
        ),
        Requirement(
            posting_quote="Build a read-only AIOps tool that combines metrics and runbook retrieval.",
            priority="preferred", status="supported", evidence_ids=["A01"],
            rationale="The home-lab AIOps project combined metrics and runbook retrieval.",
            follow_up="",
        ),
        Requirement(
            posting_quote="Use Prometheus and Alertmanager for production alert routing.",
            priority="preferred", status="supported", evidence_ids=["P04"],
            rationale="The fictional infrastructure role documents Prometheus and Alertmanager routing.",
            follow_up="",
        ),
    ],
)


class StubEvaluator:
    model = "test-fixture"

    def __init__(self, assessment: Assessment = ASSESSMENT) -> None:
        self.assessment = assessment

    def evaluate(self, posting, profile):
        return self.assessment


class JobFitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="job fit ")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = Store(self.directory / "data" / "jobfit.sqlite3")
        self.profile = load_profile(PROFILE_PATH)
        self.posting = read_posting(EXAMPLE)

    def save(self, evaluator=None, posting=None):
        return evaluate_and_save(
            posting if posting is not None else self.posting,
            self.profile, evaluator or StubEvaluator(), self.store, RUBRIC_VERSION,
        )

    def test_profile_categories_and_targets(self):
        self.assertEqual(len(self.profile.target_roles), 4)
        self.assertEqual({item.category for item in self.profile.evidence},
                         {"professional", "home_lab", "ai_projects", "credentials"})
        self.assertTrue(all(item.source for item in self.profile.evidence))

    def test_windows_posting_encodings(self):
        posting = self.directory / "Unicode posting.txt"
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "utf-16-be"):
            with self.subTest(encoding=encoding):
                raw = "SRE – OpenShift\r\nOn-call résumé\r\n".encode(encoding)
                posting.write_bytes(b"\xfe\xff" + raw if encoding == "utf-16-be" else raw)
                self.assertEqual(read_posting(posting), "SRE – OpenShift\nOn-call résumé")

    def test_rejects_empty_oversized_and_invalid_posting(self):
        posting = self.directory / "Invalid posting.txt"
        for raw in (b"\r\n", b"X" * 60_001, b"X\x00Y", b"\xff broken"):
            with self.subTest(byte_count=len(raw)):
                posting.write_bytes(raw)
                with self.assertRaises(ValueError):
                    read_posting(posting)

    def test_duplicate_posting_keeps_two_snapshots(self):
        first = self.save()
        revised = self.profile.model_copy(update={"candidate": "Updated profile"})
        second = evaluate_and_save(
            self.posting.replace("\n", "\r\n"), revised, StubEvaluator(),
            self.store, RUBRIC_VERSION,
        )
        before = self.store.get(first)
        after = self.store.get(second)
        self.assertNotEqual(first, second)
        self.assertEqual(before["job_id"], after["job_id"])
        self.assertEqual(before["profile"]["candidate"], self.profile.candidate)
        self.assertEqual(after["profile"]["candidate"], "Updated profile")
        self.assertEqual(after["assessment"]["requirements"][2]["status"], "gap")
        self.assertEqual([row["id"] for row in self.store.list_recent(1)], [second])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_fabricated_quotes_or_evidence_are_rejected_before_save(self):
        baseline = ASSESSMENT.requirements[0]
        invalid = (
            {"evidence_ids": ["INVENTED"]},
            {"evidence_ids": []},
            {"evidence_ids": ["P01", "P01"]},
            {"posting_quote": "This requirement is fabricated."},
            {"status": "gap", "follow_up": "Confirm this."},
            {"status": "partial", "follow_up": ""},
        )
        for change in invalid:
            with self.subTest(change=change):
                item = baseline.model_copy(update=change)
                bad = ASSESSMENT.model_copy(update={"requirements": [item]})
                with self.assertRaises(ValueError):
                    self.save(StubEvaluator(bad))
                self.assertFalse(self.store.path.exists())

    def test_failed_write_does_not_leave_an_orphan_job(self):
        self.save()
        with closing(self.store.connect()) as db:
            db.execute("""
                CREATE TRIGGER block_evaluations BEFORE INSERT ON evaluations
                BEGIN SELECT RAISE(ABORT, 'test write failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.save(posting=self.posting + "\nExtra details")
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0], 1)

    def test_sdk_request_and_cli_round_trip(self):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            self.assertEqual(request.url.path, "/v1/responses")
            return httpx2.Response(200, json={
                "id": "resp_fixture", "object": "response", "created_at": 1.0,
                "status": "completed", "model": DEFAULT_MODEL,
                "tools": [], "parallel_tool_calls": False, "tool_choice": "none",
                "output": [{
                    "id": "msg_fixture", "type": "message", "role": "assistant",
                    "status": "completed",
                    "content": [{
                        "type": "output_text", "text": ASSESSMENT.model_dump_json(),
                        "annotations": [],
                    }],
                }],
            })

        client = AsyncOpenAI(
            api_key="fixture-key", base_url="https://api.example.test/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle), trust_env=False),
        )

        def make_agent(**kwargs):
            model = OpenAIResponsesModel(kwargs.pop("model"), client)
            return Agent(**kwargs, model=model)

        options = ["--db", str(self.store.path)]
        output = io.StringIO()
        environment = {key: value for key, value in os.environ.items()
                       if not key.lower().endswith("_proxy")}
        environment["OPENAI_API_KEY"] = "fixture-key"
        with asyncio.Runner() as session:
            session.get_loop()
            try:
                with patch.dict(os.environ, environment, clear=True):
                    with patch("jobfit.agent.Agent", side_effect=make_agent), redirect_stdout(output):
                        self.assertEqual(main(options + [
                            "evaluate", str(EXAMPLE), "--profile", str(PROFILE_PATH),
                            "--provider", "openai", "--model", DEFAULT_MODEL, "--json",
                        ]), 0)
            finally:
                session.run(client.close())
        self.assertEqual(len(requests), 1)
        body = requests[0]
        self.assertFalse(body["store"])
        self.assertFalse(body.get("tools"))
        self.assertEqual(body["text"]["format"]["type"], "json_schema")
        self.assertIn("candidate_evidence", str(body["input"]))
        self.assertNotIn(self.profile.candidate, str(body["input"]))
        saved = json.loads(output.getvalue())
        self.assertEqual(saved["assessment"], ASSESSMENT.model_dump())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(options + ["list"]), 0)
            self.assertEqual(main(options + ["show", str(saved["id"])]), 0)
        self.assertIn("AI Infrastructure Engineer", output.getvalue())
        self.assertIn("A01 | AI/AIOps project", output.getvalue())
        self.assertIn("[GAP / required]", output.getvalue())

    def test_bullet_requirements_cannot_be_combined(self):
        grouped = ASSESSMENT.model_copy(deep=True)
        grouped.requirements = [
            grouped.requirements[0], grouped.requirements[1],
            grouped.requirements[3], grouped.requirements[4],
            grouped.requirements[5],
        ]
        with self.assertRaisesRegex(ValueError, "Expected 6 independent"):
            self.save(StubEvaluator(grouped))

    def test_gpu_operator_cannot_be_supported_without_direct_evidence(self):
        incorrect = ASSESSMENT.model_copy(deep=True)
        incorrect.requirements[2].status = "supported"
        incorrect.requirements[2].evidence_ids = ["P01"]
        incorrect.requirements[2].follow_up = ""
        with self.assertRaisesRegex(ValueError, "without an evidence record"):
            self.save(StubEvaluator(incorrect))

    def test_active_cka_must_be_verified_if_currency_is_unknown(self):
        incorrect = ASSESSMENT.model_copy(deep=True)
        incorrect.requirements[3].status = "supported"
        incorrect.requirements[3].follow_up = ""
        with self.assertRaisesRegex(ValueError, "active credential"):
            self.save(StubEvaluator(incorrect))

    def test_live_evaluator_requires_api_key(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
                OpenAIEvaluator(DEFAULT_MODEL)


if __name__ == "__main__":
    unittest.main()
