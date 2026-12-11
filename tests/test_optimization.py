"""Offline regression checks for low-cost evidence selection and bounded claims."""
import json
import unittest
from pathlib import Path

from jobfit.agent import evaluation_input
from jobfit.guardrails import apply_known_boundaries
from jobfit.retrieval import DEFAULT_EVIDENCE_LIMIT, select_evidence
from jobfit.schemas import Assessment, Requirement
from jobfit.service import expected_bullet_requirements, load_profile, validate_assessment

ROOT = Path(__file__).resolve().parents[1]


class OptimizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load_profile(ROOT / 'tests/fixtures/candidate.json')
        cls.posting = (ROOT / 'tests/fixtures/posting.txt').read_text(encoding='utf-8')

    def test_shortlist_reduces_work_without_losing_core_sample_evidence(self):
        requirements = [item[0] for item in expected_bullet_requirements(self.posting)]
        chosen = select_evidence(self.posting, self.profile, requirements=requirements)
        self.assertLess(len(chosen), len(self.profile.evidence))
        self.assertLessEqual(len(chosen), DEFAULT_EVIDENCE_LIMIT)
        ids = {item.id for item in chosen}
        for evidence_id in ('P01', 'P04', 'P07', 'C01', 'A01'):
            self.assertIn(evidence_id, ids)
        self.assertNotIn('NVIDIA GPU Operator', ' '.join(e.claim for e in chosen))
        prompt = json.loads(evaluation_input(self.posting, self.profile))
        self.assertEqual(len(prompt['candidate_evidence']), len(chosen))
        self.assertEqual(len(prompt['expected_bullet_requirements']), 6)
        self.assertNotIn('candidate', prompt)

    def test_high_risk_unsupported_claims_are_downgraded_not_enhanced(self):
        bullets = expected_bullet_requirements(self.posting)
        items = [Requirement(posting_quote=quote, priority=priority, status='gap',
                             evidence_ids=[], rationale='No evidence.', follow_up='Verify.')
                 for quote, priority in bullets]
        items[2].status = 'supported'
        items[2].evidence_ids = ['P01']
        items[3].status = 'supported'
        items[3].evidence_ids = ['C01']
        report = Assessment(job_title='AI Infrastructure Engineer', employer='Example Systems',
                            target_role='AI Infrastructure/AIOps Engineer',
                            summary='Incorrect GPU and CKA claims.', requirements=items)
        fixed = apply_known_boundaries(report, self.profile)
        self.assertEqual(fixed.requirements[2].status, 'gap')
        self.assertEqual(fixed.requirements[2].evidence_ids, [])
        self.assertEqual(fixed.requirements[3].status, 'verify')
        self.assertEqual(fixed.requirements[3].evidence_ids, ['C01'])
        self.assertIn('Safety checks adjusted', fixed.summary)
        self.assertEqual(report.requirements[2].status, 'supported')  # does not mutate input
        validate_assessment(fixed, self.posting, self.profile)

    def test_unrelated_invalid_claim_is_not_silently_repaired(self):
        bullets = expected_bullet_requirements(self.posting)
        items = [Requirement(posting_quote=quote, priority=priority, status='gap',
                             evidence_ids=[], rationale='No evidence.', follow_up='Verify.')
                 for quote, priority in bullets]
        items[4].evidence_ids = ['A01']
        report = Assessment(job_title='', employer='', target_role=None,
                            summary='Unverified result.', requirements=items)
        fixed = apply_known_boundaries(report, self.profile)
        with self.assertRaisesRegex(ValueError, 'Requirement 5 cites evidence'):
            validate_assessment(fixed, self.posting, self.profile)


if __name__ == '__main__':
    unittest.main()
