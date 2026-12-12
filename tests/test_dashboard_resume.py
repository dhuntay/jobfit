import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docx import Document

from jobfit.dashboard_resume import MASTER_NAME, prepare_resume
from jobfit.job_dashboard_data import Opportunity


class DashboardResumeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()  # Resolve 8.3 short temp paths (RUNNER~1) on Windows CI.
        self.master = self.folder / MASTER_NAME

    def write_master(self, bullets):
        doc = Document()
        doc.add_paragraph("Example Candidate")
        doc.add_heading("Professional Experience", level=1)
        doc.add_paragraph("Role One")
        for bullet in bullets:
            doc.add_paragraph(bullet, style="List Bullet")
        doc.add_heading("Personal Projects", level=1)
        doc.add_paragraph("Used Google Cloud at home.", style="List Bullet")
        doc.save(self.master)

    def test_tailors_only_by_promoting_existing_evidence_and_writes_optional_letter(self):
        early = ["Maintained internal documentation.", "Supported change windows."]
        supported = "Operated Kubernetes and managed OpenShift clusters."
        self.write_master([*early, supported])
        original_bytes = self.master.read_bytes()
        job = Opportunity("dice:unique", "Example", "Platform Engineer", "Remote",
                          description="Maintain Kubernetes and OpenShift workloads. Google Cloud preferred.")
        result = prepare_resume(job, self.folder)
        self.assertIsNone(result.cover_letter)
        self.assertNotEqual(result.resume, self.master)
        self.assertEqual([p.text for p in Document(result.resume).paragraphs][3:6], [supported, *early])
        with_letter = prepare_resume(job, self.folder, include_cover_letter=True)
        self.assertEqual(with_letter.resume, result.resume)
        letter = "\n".join(p.text for p in Document(with_letter.cover_letter).paragraphs)
        self.assertIn(supported, letter)
        self.assertNotIn("Google Cloud", letter)
        self.assertEqual(self.master.read_bytes(), original_bytes)

    def test_uses_current_base_when_relevant_evidence_is_already_early(self):
        self.write_master(["Operated Kubernetes.", "Managed OpenShift.", "Wrote Kubernetes runbooks."])
        job = Opportunity("linkedin:1234", "Example", "Platform Engineer", "Remote",
                          description="Maintain Kubernetes and OpenShift workloads.")
        result = prepare_resume(job, self.folder)
        self.assertEqual(result.resume.resolve(), self.master.resolve())
        self.assertEqual(list(self.folder.iterdir()), [self.master])

        self.write_master(["Wrote runbooks.", "Scheduled changes.", "Operated Kubernetes and OpenShift."])
        self.assertNotEqual(prepare_resume(job, self.folder).resume, self.master)

    def test_missing_description_keeps_base_and_blocks_cover_letter(self):
        self.write_master(["Operated Kubernetes."])
        job = Opportunity("indeed:missing", "Example", "Platform Engineer", "Remote")
        self.assertEqual(prepare_resume(job, self.folder).resume, self.master)
        with self.assertRaisesRegex(ValueError, "saved job description"):
            prepare_resume(job, self.folder, include_cover_letter=True)

    def test_ai_rewrites_only_grounded_and_approved_excerpts(self):
        original = "Operated Kubernetes in production and wrote operational runbooks."
        revised = "Operated production Kubernetes clusters and documented operating procedures."
        self.write_master([original, "Maintained Linux servers.", "Handled change windows."])
        original_bytes = self.master.read_bytes()
        job = Opportunity("dice:123", "Example", "Infrastructure Engineer", "Remote",
                          description="Operate production Kubernetes and maintain Linux servers.")
        letter = "I bring experience operating Kubernetes in production and writing runbooks."
        draft = {"edits": [
            {"id": 0, "text": revised, "requirement": "Operate production Kubernetes"},
            {"id": 1, "text": "Maintained 400 Linux servers.", "requirement": "maintain Linux servers"},
            {"id": 2, "text": "Coordinated change windows.", "requirement": "maintain Linux servers"},
        ], "letter": {"body": letter, "evidence_ids": [0]}}
        verdict = {"approved_ids": [0, 1], "approve_letter": True}

        def replies(*objects):
            return [{"message": {"content": json.dumps(obj)}} for obj in objects]

        with patch("jobfit.ollama.OllamaEvaluator.request", side_effect=replies(draft, verdict)) as request:
            result = prepare_resume(job, self.folder, include_cover_letter=True, use_ai=True)
        self.assertEqual(request.call_count, 2)
        sent = json.loads(request.call_args.args[1]["messages"][1]["content"])
        self.assertEqual([edit["id"] for edit in sent["draft_edits"]], [0, 2])
        self.assertEqual([p.text for p in Document(result.resume).paragraphs][3:6],
                         [revised, "Maintained Linux servers.", "Handled change windows."])
        self.assertIn(letter, [p.text for p in Document(result.cover_letter).paragraphs])
        self.assertIn(original, (result.resume.parent / "Resume Changes.txt").read_text(encoding="utf-8"))
        self.assertEqual(self.master.read_bytes(), original_bytes)

        verdict = {"approved_ids": [], "approve_letter": False}
        with patch("jobfit.ollama.OllamaEvaluator.request", side_effect=replies(draft, verdict)):
            rejected = prepare_resume(job, self.folder, include_cover_letter=True, use_ai=True)
        self.assertEqual(rejected.resume, self.master)
        self.assertIsNone(rejected.cover_letter)
        self.assertIn("did not pass review", rejected.message)

    def test_ai_reuses_base_when_no_meaningful_change_is_proposed(self):
        self.write_master(["Operated Kubernetes.", "Maintained Linux servers."])
        job = Opportunity("dice:123", "Example", "Infrastructure Engineer", "Remote",
                          description="Operate Kubernetes and maintain Linux servers.")
        reply = {"edits": [], "letter": {"body": "", "evidence_ids": []}}
        with patch("jobfit.ollama.OllamaEvaluator.request",
                   return_value={"message": {"content": json.dumps(reply)}}) as request:
            result = prepare_resume(job, self.folder, use_ai=True)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(result.resume.resolve(), self.master.resolve())
        self.assertEqual(list(self.folder.iterdir()), [self.master])
