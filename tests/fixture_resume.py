"""Build independent fictional DOCX and bank fixtures in a temporary folder."""
import hashlib
import json
from pathlib import Path
from shutil import copyfile

from docx import Document


def make_resume_fixture(folder):
    folder = Path(folder)
    master = folder / "master_resume.docx"
    profile = folder / "candidate.json"
    bank_path = folder / "resume_bank.json"
    copyfile(Path(__file__).with_name("fixtures") / "candidate.json", profile)
    identity = {"name": "Jordan Sample", "email": "candidate@example.invalid", "phone": "555-0100"}
    doc = Document()
    paragraphs = [
        "Jordan Sample, candidate@example.invalid, 555-0100",
        "Professional Summary",
        "Experience supporting production services.",
        "Tracked service SLOs and operational changes.",
        "Deployed and managed OpenShift/Kubernetes.",
        "Technical Skills",
        "Operating System tools and Linux.",
        "Containerization, CI & Monitoring Tools.",
        "Professional Experience",
        "Fictional Infrastructure Co., 2022 to 2026",
        "Participated in service recovery exercises.",
        "Implemented SLI/SLO-based reviews.",
        "Configured and managed Prometheus.",
        "Adopted GitOps practices with Argo CD.",
        "Education",
        "Fictional technical qualification",
    ]
    for paragraph in paragraphs:
        doc.add_paragraph(paragraph)
    doc.save(master)
    role = {
        "employer": "Fictional Infrastructure Co.", "title": "Platform Engineer", "dates": "2022 to 2026",
        "bullets": [{"id": "bullet-one", "text": paragraphs[11], "keys": ["slo"],
                     "evidence_ids": ["P11"], "source_paragraphs": [11]}],
    }
    bank = {
        "schema": 1, "candidate": identity, "jobs": [role],
        "master_sha256": hashlib.sha256(master.read_bytes()).hexdigest(),
        "standing_required_phrases": [paragraphs[9], paragraphs[11]],
        "tailoring": {
            "moves": {
                "sre": [
                    ["Professional Summary", 2, "Experience supporting", [[3, "Tracked service", ["slo", "sre"]]]],
                    ["Technical Skills", 6, "Operating System", [[7, "Containerization", ["prometheus"]]]],
                    ["Professional Experience", 10, "Participated", [[11, "Implemented", ["slo"]],
                                                                    [12, "Configured", ["prometheus"]]]],
                ],
                "openshift-platform": [
                    ["Professional Summary", 2, "Experience supporting", [[4, "Deployed", ["openshift", "kubernetes"]]]],
                    ["Professional Experience", 10, "Participated", [[13, "Adopted", ["gitops"]]]],
                ],
                "ai-infrastructure": [
                    ["Professional Summary", 2, "Experience supporting", [[4, "Deployed", ["kubernetes"]]]],
                    ["Professional Experience", 10, "Participated", [[13, "Adopted", ["gitops"]]]],
                ],
            },
            "copy_edits": [[11, 0, "Implemented SLI", "Implemented an SLI", "Clarify the sentence."]],
            "factual_questions": {"CKA validity": "Confirm current status before use."},
            "keep_with_next_prefixes": [paragraphs[9]],
        },
    }
    bank_path.write_text(json.dumps(bank), encoding="utf-8")
    return bank_path, master, profile
