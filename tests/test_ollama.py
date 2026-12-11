import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from jobfit.__main__ import main
from jobfit.agent import DEFAULT_MODEL
from jobfit.service import load_profile, read_posting
from jobfit.ollama import OllamaError, OllamaEvaluator
from jobfit.store import Store

from test_jobfit import ASSESSMENT, EXAMPLE, PROFILE_PATH

MODEL = "qwen3:8b"


class OllamaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="job fit ollama ")
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "data" / "jobfit.sqlite3"
        self.requests = []
        self.models = [{"name": MODEL, "model": MODEL}]
        self.chat_status = 200
        self.chat_responses = []  # Optional queued responses for repair-loop tests.
        self.chat_response = {
            "model": MODEL, "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": ASSESSMENT.model_dump_json()},
        }
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                fixture.requests.append((self.path, None, self.headers.get("Authorization")))
                self.reply(200, {"models": fixture.models})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.requests.append((self.path, payload, self.headers.get("Authorization")))
                reply = (fixture.chat_responses.pop(0) if fixture.chat_responses
                         else fixture.chat_response)
                self.reply(fixture.chat_status, reply)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        base_url = f"http://127.0.0.1:{server.server_port}"
        options = {
            key: value for key, value in os.environ.items()
            if key not in {"JOBFIT_PROVIDER", "OPENAI_API_KEY", "OLLAMA_MODEL", "OLLAMA_NUM_CTX"}
        }
        options.update(OLLAMA_BASE_URL=base_url, OLLAMA_TIMEOUT_SECONDS="5")
        self.enterContext(patch.dict(os.environ, options, clear=True))

    def cli(self, *args):
        return main(["--db", str(self.db), *args])

    def evaluate(self):
        return self.cli("evaluate", str(EXAMPLE), "--profile", str(PROFILE_PATH), "--json")

    def test_connection_and_default_local_evaluation_without_api_key(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli("check-ollama"), 0)
        self.assertIn(f"Model available: {MODEL}", output.getvalue())
        self.assertFalse(self.db.exists())

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.evaluate(), 0)
        record = json.loads(output.getvalue())
        self.assertEqual(record["model"], f"ollama/{MODEL}")
        self.assertEqual(record["assessment"], ASSESSMENT.model_dump())
        self.assertEqual(Store(self.db).get(record["id"]), record)
        self.assertEqual([request[0] for request in self.requests], ["/api/tags", "/api/chat"])
        _, request, authorization = self.requests[1]
        self.assertIsNone(authorization)
        self.assertEqual(request["model"], MODEL)
        self.assertFalse(request["stream"])
        self.assertFalse(request["think"])
        self.assertEqual(request["options"]["temperature"], 0)
        self.assertIn("requirements", request["format"]["required"])
        prompt = json.loads(request["messages"][1]["content"])
        self.assertIn("candidate_evidence", prompt)
        self.assertNotIn("candidate", prompt)

    def test_existing_database_remains_readable_and_reuses_the_job(self):
        store = Store(self.db)
        old_id = store.save(read_posting(EXAMPLE), load_profile(PROFILE_PATH),
                            ASSESSMENT, DEFAULT_MODEL, "1")
        old_record = store.get(old_id)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.evaluate(), 0)
        new_record = json.loads(output.getvalue())
        self.assertEqual(new_record["job_id"], old_record["job_id"])
        self.assertNotEqual(new_record["id"], old_id)
        self.assertEqual(store.get(old_id), old_record)
        self.assertEqual(new_record["profile"], old_record["profile"])

    def test_missing_model_is_reported_without_an_evaluation(self):
        self.models = []
        with redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit):
            self.cli("check-ollama", "--model", "missing:8b")
        self.assertIn("ollama pull missing:8b", output.getvalue())
        self.assertFalse(self.db.exists())

    def test_schema_and_evidence_errors_do_not_save_any_records(self):
        altered = ASSESSMENT.model_copy(deep=True)
        altered.requirements[0].evidence_ids = ["INVENTED"]
        cases = [
            ("invalid json", "did not produce a valid assessment"),
            (altered.model_dump_json(), "unknown or duplicate evidence IDs"),
        ]
        for content, expected in cases:
            with self.subTest(expected=expected):
                self.chat_response["message"]["content"] = content
                with redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit):
                    self.evaluate()
                self.assertIn(expected, output.getvalue())
                self.assertFalse(self.db.exists())

    def test_known_gpu_and_credential_errors_are_conservatively_corrected(self):
        rejected = ASSESSMENT.model_copy(deep=True)
        rejected.requirements[2].status = "supported"
        rejected.requirements[2].evidence_ids = ["P01"]
        rejected.requirements[2].rationale = "Incorrectly credits production GPU expertise."
        rejected.requirements[2].follow_up = ""
        rejected.requirements[3].status = "supported"
        rejected.requirements[3].evidence_ids = ["C01"]
        rejected.requirements[3].follow_up = ""
        self.chat_response["message"]["content"] = rejected.model_dump_json()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.evaluate(), 0)
        saved = json.loads(output.getvalue())["assessment"]
        self.assertEqual(saved["requirements"][2]["status"], "gap")
        self.assertEqual(saved["requirements"][2]["evidence_ids"], [])
        self.assertEqual(saved["requirements"][3]["status"], "verify")
        self.assertIn("Safety checks adjusted", saved["summary"])
        self.assertEqual(sum(path == "/api/chat" for path, _, _ in self.requests), 1)

    def test_semantic_evidence_failure_is_corrected_once_before_save(self):
        rejected = ASSESSMENT.model_copy(deep=True)
        rejected.requirements[4].status = "gap"
        rejected.requirements[4].evidence_ids = ["A01"]  # Contradictory gap citation.
        self.chat_responses = [
            {"done": True, "done_reason": "stop", "message": {
                "role": "assistant", "content": rejected.model_dump_json()}},
            {"done": True, "done_reason": "stop", "message": {
                "role": "assistant", "content": ASSESSMENT.model_dump_json()}},
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.evaluate(), 0)
        record = json.loads(output.getvalue())
        self.assertEqual(record["assessment"], ASSESSMENT.model_dump())
        chat_requests = [payload for path, payload, _ in self.requests if path == "/api/chat"]
        self.assertEqual(len(chat_requests), 2)
        self.assertEqual(len(chat_requests[0]["messages"]), 2)
        self.assertEqual(len(chat_requests[1]["messages"]), 4)
        self.assertIn("Requirement 5 cites evidence for a documentation gap",
                      chat_requests[1]["messages"][3]["content"])

    def test_semantic_failure_twice_never_saves(self):
        rejected = ASSESSMENT.model_copy(deep=True)
        rejected.requirements[4].status = "gap"
        rejected.requirements[4].evidence_ids = ["A01"]
        self.chat_response["message"]["content"] = rejected.model_dump_json()
        with redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit):
            self.evaluate()
        self.assertIn("after one correction attempt", output.getvalue())
        self.assertIn("Requirement 5 cites evidence for a documentation gap", output.getvalue())
        chat_requests = [path for path, _, _ in self.requests if path == "/api/chat"]
        self.assertEqual(len(chat_requests), 2)
        self.assertFalse(self.db.exists())

    def test_provider_and_model_are_configurable(self):
        os.environ.update(JOBFIT_PROVIDER="ollama", OLLAMA_MODEL="custom:4b", OLLAMA_NUM_CTX="8192")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.evaluate(), 0)
        self.assertEqual(self.requests[0][1]["model"], "custom:4b")
        self.assertEqual(self.requests[0][1]["options"]["num_ctx"], 8192)

    def test_offline_and_nonlocal_endpoints(self):
        evaluator = OllamaEvaluator(MODEL)
        with patch.object(evaluator.opener, "open", side_effect=URLError(ConnectionRefusedError)):
            with self.assertRaisesRegex(OllamaError, "Cannot reach Ollama"):
                evaluator.check()
        with self.assertRaisesRegex(ValueError, "local HTTP address"):
            OllamaEvaluator(MODEL, "https://remote.example")
        with self.assertRaisesRegex(ValueError, "downloaded local Ollama model"):
            OllamaEvaluator("example:cloud")

    def test_model_generation_limit_and_http_error_do_not_save(self):
        self.chat_response["done_reason"] = "length"
        with redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit):
            self.evaluate()
        self.assertIn("context or output limit", output.getvalue())
        self.chat_status = 404
        with redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit):
            self.evaluate()
        self.assertIn(f"ollama pull {MODEL}", output.getvalue())
        self.assertFalse(self.db.exists())
