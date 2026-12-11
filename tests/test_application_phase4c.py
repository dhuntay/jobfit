import subprocess
from pathlib import Path
import tempfile
import unittest

from jobfit.application_agent import answer_binding, prepare_answers
from jobfit.application_browser_liveform import (
    BrowserInspectionError, browser_url, inspect_browser, normalize_browser, reserve_inspection,
)
from jobfit.application_launch_gate import Authorization, submission_blockers


URL = "https://job-boards.greenhouse.io/example/jobs/99?tracking=discard"


def observation():
    return {"fields": [
        {"id": "email", "type": "email", "label": "Email", "required": True, "visible": True},
        {"id": "resume", "type": "file", "label": "Resume/CV", "required": True, "visible": True,
         "accept": ".docx,.pdf"},
        {"id": "question", "type": "radio", "label": "Can you work this rotation?", "required": True,
         "visible": True, "options": [{"value": "1", "label": "Yes"}, {"value": "0", "label": "No"}]},
    ], "multiStep": True}


class Phase4C(unittest.TestCase):
    def test_mapping_schema_and_conditional_step_review(self):
        key, canonical = browser_url(URL)
        self.assertNotIn("?", canonical)
        form = normalize_browser(key, canonical, observation())
        answers, missing, _ = prepare_answers(form, {"email": "candidate@example.invalid"},
                                              {"sha256": "example", "path": "example.docx"})
        self.assertEqual(set(answers), {"email", "resume"})
        self.assertEqual(set(missing), {"question", "jobfit-next-step"})
        updated = observation()
        updated["fields"][2]["options"][0]["label"] = "Sometimes"
        changed = normalize_browser(key, canonical, updated)
        self.assertNotEqual(form["provenance"]["payload_sha256"], changed["provenance"]["payload_sha256"])
        self.assertNotEqual(answer_binding(form, form["fields"][2]), answer_binding(changed, changed["fields"][2]))

    def test_wrong_standard_label_or_hidden_control_cannot_map(self):
        key, url = browser_url(URL)
        payload = observation()
        payload["fields"][1]["label"] = "Security clearance document"
        form = normalize_browser(key, url, payload)
        self.assertIsNone(form["fields"][1]["key"])
        payload["fields"][0]["visible"] = False
        with self.assertRaisesRegex(BrowserInspectionError, "could not be verified"):
            normalize_browser(key, url, payload)

    def test_supported_hosts_and_barrier(self):
        for url, prefix in (
            ("https://jobs.lever.co/example/11111111-1111-4111-8111-111111111111", "lever:"),
            ("https://jobs.ashbyhq.com/Example/22222222-2222-4222-8222-222222222222", "ashby:"),
        ):
            key, canonical = browser_url(url)
            self.assertTrue(key.startswith(prefix))
            self.assertTrue(canonical.endswith("/apply"))
            if prefix == "ashby:":
                self.assertIn("/Example/", canonical)
            with self.assertRaisesRegex(BrowserInspectionError, "CAPTCHA"):
                normalize_browser(key, canonical, {"barrier": "CAPTCHA"})
        with self.assertRaises(BrowserInspectionError):
            browser_url("https://careers.example.invalid/job/1")

    def test_browser_timeout_has_no_candidate_arguments(self):
        def runner(args, **kwargs):
            self.assertEqual(len(args), 3)
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            raise subprocess.TimeoutExpired(args, 1)
        with self.assertRaisesRegex(BrowserInspectionError, "timed out"):
            inspect_browser(URL, runner=runner)

    def test_restart_preserves_employer_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "applications.sqlite3"
            self.assertTrue(reserve_inspection(path, "Example", "first"))
            self.assertFalse(reserve_inspection(path, "example", "second"))
            self.assertTrue(reserve_inspection(path, "Another employer", "third"))

    def test_future_gates_stay_engaged_and_detect_stale_approval(self):
        current = Authorization("key", "Example", "browser", "new")
        stale = Authorization("key", "Example", "browser", "old")
        result = submission_blockers(scope=current, authorization=stale,
                                     allowlist={("Example", "browser")}, previous_attempt="uncertain",
                                     policy_decision="AUTO_ELIGIBLE")
        self.assertEqual(len(result), 3)
        self.assertIn("kill switch", result[0])
