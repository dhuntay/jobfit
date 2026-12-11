"""Regression checks for targeted OpenShift roles and sourced lab details."""
import unittest
from pathlib import Path
from jobfit.schemas import Profile


class ProfileAlignmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = Profile.model_validate_json(
            (Path(__file__).with_name("fixtures") / "candidate.json").read_text(encoding="utf-8")
        )

    def test_exact_target_roles(self):
        self.assertEqual(self.profile.target_roles, [
            "OpenShift Platform Engineer",
            "Site Reliability Engineer",
            "OpenShift Administrator",
            "AI Infrastructure/AIOps Engineer",
        ])

    def test_evidence_ids_unique_and_sources_present(self):
        ids = [record.id for record in self.profile.evidence]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(record.source.strip() and record.claim.strip()
                            for record in self.profile.evidence))

    def test_lab_is_detailed_but_separate_from_career(self):
        lab = [x for x in self.profile.evidence if x.category == "home_lab"]
        career = [x for x in self.profile.evidence if x.category == "professional"]
        self.assertTrue(lab)
        self.assertTrue(career)
        self.assertTrue(all("Fictional home_lab example" in x.source for x in lab))

if __name__ == "__main__":
    unittest.main()
