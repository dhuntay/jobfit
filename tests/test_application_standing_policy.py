from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docx import Document
from fixture_resume import make_resume_fixture

from jobfit.application_agent import attachment, prepare_answers, select_resume
from jobfit.application_resume_standing import standing_approval, write_variant


def choice(label, options=("Yes", "No"), required=True):
    labels = {str(i): value for i, value in enumerate(options)}
    return {"id": "question", "label": label, "kind": "choice", "required": required,
            "choices": list(labels), "choice_labels": labels}


def resolve(field, profile, employer="Cresta"):
    form = {"posting_key": "fixture", "workflow": "fixture", "origin": "fixture", "fields": [field]}
    return prepare_answers(form, profile, None, employer=employer)[:2]


class StandingPolicyTests(unittest.TestCase):
    def test_prior_employment_and_affiliate_questions(self):
        profile = {"previous_employment_default": "No", "verified_employers": ["Example Inc."],
                   "known_employment_affiliates": ["Example Subsidiary"], "roper_affiliation": "No"}
        ordinary = choice("Have you previously worked for this company?")
        self.assertEqual(resolve(ordinary, profile), ({"question": "1"}, {}))
        self.assertEqual(resolve(ordinary, profile, employer="EXAMPLE"), ({"question": "0"}, {}))
        self.assertIn("question", resolve(ordinary, profile, employer="Example Subsidiary")[1])
        self.assertIn("question", resolve(choice("Have you worked for this company or any affiliate?"), profile)[1])
        roper = choice("Have you ever been employed by Roper Technologies or any of its subsidiaries or affiliated companies?")
        self.assertEqual(resolve(roper, profile, employer="CentralReach"), ({"question": "1"}, {}))

    def test_voluntary_answers_require_current_grant_and_equivalent_options(self):
        profile = {"standing_eeo_reuse": ["gender", "disability"],
                   "voluntary_self_identification": {"gender": "Male", "disability": "No"}}
        gender = choice("Gender", ("Female", "Male", "Prefer not to answer"), required=False)
        self.assertEqual(resolve(gender, profile), ({"question": "1"}, {}))
        self.assertEqual(resolve(gender, {**profile, "standing_eeo_reuse": []}), ({}, {}))
        self.assertEqual(resolve(choice("Do you have a disability?", required=False), profile), ({"question": "1"}, {}))
        historical = choice("Do you have a disability?", ("Yes", "No, I have not had a disability"), required=False)
        self.assertEqual(resolve(historical, profile), ({}, {}))
        self.assertEqual(resolve(historical, profile, employer="Other"), ({}, {}))
        self.assertEqual(resolve(choice("Race", ("Not stated", "Other"), required=False), profile), ({}, {}))

    def test_standard_answers_clearance_and_related_people(self):
        p = {"future_sponsorship": "No", "active_security_clearance": "No",
             "friends_or_family_default": "No", "employer_relationships": {"Cresta": "Yes"}}
        for question in ("Will you require sponsorship in the future?", "Do you currently hold an active security clearance?"):
            self.assertEqual(resolve(choice(question), p), ({"question": "1"}, {}))
        friends = choice("Do you have any friends or family members currently working at this company?")
        self.assertEqual(resolve(friends, p), ({"question": "0"}, {}))
        self.assertIn("question", resolve(choice("Do you have relatives on this board or employed by a vendor?"), p)[1])

    def test_derivative_preserves_facts_and_changed_document_requires_review(self):
        source = TemporaryDirectory()
        self.addCleanup(source.cleanup)
        bank, base, candidate = make_resume_fixture(source.name)
        pinned = attachment(base)
        profile = {"standing_resume_sources": [{**pinned, "families": ["openshift-platform"]}]}
        job = {"company": "Example", "title": "OpenShift Platform Engineer",
               "description": "Operate OpenShift and Kubernetes with Terraform"}
        approval = partial(standing_approval, bank_path=bank, profile_path=candidate)
        with patch("jobfit.application_resume_standing.standing_approval", approval):
            self.assertEqual(select_resume(job, profile)["sha256"], pinned["sha256"])
            self.assertIsNone(select_resume({**job, "title": "Unknown Role"}, profile))
        with TemporaryDirectory() as folder:
            result = Path(folder) / "resume.docx"
            write_variant(job, profile, result, bank_path=bank, profile_path=candidate)
            self.assertTrue(standing_approval(job, profile, attachment(result), bank, candidate))
            edited = Document(result)
            edited.add_paragraph("New unverified employer and credential")
            edited.save(result)
            self.assertFalse(standing_approval(job, profile, attachment(result), bank, candidate))
