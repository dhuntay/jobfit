import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from jobfit.application_controlled_browser import verify_hosted
from jobfit.application_lever_transport import LeverContracts, LeverTransport, WORKFLOW, api_destination, eligibility_key, multipart
from jobfit.application_controlled_browser import Preparation


KEY = "lever:example:751bb03e-a0f6-4f0e-90ad-90decd103af3"
RECEIPT_ID = "f9fab0b7-af30-4cb8-b0d1-e084dff4a5cc"


class LeverTransportTests(unittest.TestCase):
    def test_submission_uses_one_call_and_accepts_only_observed_bound_receipt(self):
        with TemporaryDirectory() as folder:
            credential = Path(folder) / "credential.dpapi"
            credential.write_bytes(b"protected")
            response = json.dumps({"ok": True, "applicationId": RECEIPT_ID}).encode()
            request = Mock(return_value=(200, response))
            transport = LeverTransport({"credential_file": credential}, Mock(), request=request)
            prepared = Preparation(KEY, "Example", WORKFLOW, "form", "resume", "answers", "v1")
            transport.staged = prepared, multipart({"name": "Fixture Name"}, b"fixture file")
            with patch("jobfit.application_lever_transport.protect", return_value=b"test-secret"):
                observed = transport.submit_once(prepared, "attempt")
                with self.assertRaisesRegex(ValueError, "matching staged"):
                    transport.submit_once(prepared, "attempt")
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0], KEY)
            self.assertIn(b'filename="resume.docx"', request.call_args.args[3])
            row = {"namespace": "live", "token": "attempt", "binding": json.dumps(vars(prepared))}
            self.assertEqual(verify_hosted(row, observed, transport.authenticate_receipt)["application_id"], RECEIPT_ID)
            with self.assertRaisesRegex(ValueError, "trustworthy"):
                verify_hosted(row, {**observed, "application_id": "00000000-0000-0000-0000-000000000000"},
                              transport.authenticate_receipt)

    def test_api_destination_is_fixed_and_regional(self):
        host, path = api_destination(KEY.replace("lever:", "lever-eu:"))
        self.assertEqual(host, "api.eu.lever.co")
        self.assertTrue(path.startswith("/v0/postings/example/"))
        with self.assertRaises(ValueError):
            api_destination(KEY.replace("example", "other.example/A"))

    def test_board_contract_preserves_exact_posting_answers_and_requirements(self):
        form = {"posting_key": KEY, "fields": []}
        registry = LeverContracts({"lever:example:*": {"form": form}}, Mock(), "node")
        second = KEY.replace("751bb03e", "751bb03f")
        self.assertEqual(registry[second].contract["form"]["posting_key"], second)
        self.assertIsNone(registry.get(second.replace("example", "another-board")))
        job = {"company": "Example", "title": "SRE", "location": "Remote", "description": "Requires Python"}
        self.assertEqual(eligibility_key(job), eligibility_key({**job, "id": 2}))
        self.assertNotEqual(eligibility_key(job), eligibility_key({**job, "description": "Requires Go"}))
