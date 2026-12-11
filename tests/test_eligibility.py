import sqlite3
from contextlib import closing
import tempfile
from pathlib import Path
import unittest

from jobfit.eligibility import find_review_flags, load_saved_shortlist, assess_saved_shortlist
from jobfit.eligibility_cli import run


class EligibilityTests(unittest.TestCase):
    def test_citizenship_required(self):
        flags = find_review_flags('Applicant must be a US citizen to qualify.')
        self.assertIn('citizenship', [f.category for f in flags])

    def test_zscaler_citizenship_due_to_customer_requirement(self):
        text = "<ul><li>Expert-level programming skills in Python or Go</li><li>U.S. citizenship due to the nature of the customers assigned to this role</li></ul>"
        flags = find_review_flags(text, title="Principal Site Reliability Engineer")
        citizenship = [f for f in flags if f.category == 'citizenship']
        self.assertEqual(len(citizenship), 1)
        self.assertIn('citizenship due to', citizenship[0].excerpt)
        self.assertNotIn('<li>', citizenship[0].excerpt)

    def test_citizenship_required_around_html_tags(self):
        flags = find_review_flags('<li>U.S. citizenship <strong>is required</strong> to serve government customers.</li>')
        self.assertIn('citizenship', [f.category for f in flags])

    def test_citizenship_because_of_customer_requirement(self):
        flags = find_review_flags('U.S. citizenship because of the customers this role supports.')
        self.assertIn('citizenship', [f.category for f in flags])

    def test_non_requirement_citizenship_language(self):
        flags = find_review_flags('US citizenship is not required. Our team welcomes candidates from all backgrounds.')
        self.assertNotIn('citizenship', [f.category for f in flags])

    def test_reimbursement_is_not_certification_requirement(self):
        text = 'Flexible time off, certification and training reimbursement, healthcare and parental leave.'
        self.assertNotIn('certification', [f.category for f in find_review_flags(text, title="Senior SRE (FedRAMP)")])

    def test_html_script_does_not_create_requirement(self):
        flags = find_review_flags('<script>US citizenship is required</script><div>Python and Terraform.</div>')
        self.assertNotIn('citizenship', [f.category for f in flags])

    def test_saved_job_html_citizenship_detected_end_to_end(self):
        # Regression for the real Zscaler wording in a saved Greenhouse posting.
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'discovery.sqlite3'
            with closing(sqlite3.connect(db)) as cx, cx:
                cx.execute('CREATE TABLE discoveries (id INTEGER, company TEXT, title TEXT, location TEXT, url TEXT, status TEXT, score INTEGER, description TEXT)')
                cx.execute('INSERT INTO discoveries VALUES (?,?,?,?,?,?,?,?)', (
                    1, 'Zscaler', 'Principal Site Reliability Engineer',
                    'Remote - USA', 'https://example.com/role', 'shortlist', 98,
                    '<ul><li>Python or Go</li><li>U.S. citizenship due to the nature of the customers assigned to this role</li></ul>'
                ))
            assessments = assess_saved_shortlist(db)
            self.assertEqual(len(assessments), 1)
            self.assertIn('citizenship', [flag.category for flag in assessments[0][1]])
            db.unlink()

    def test_citizenship_not_required(self):
        flags = find_review_flags('US citizenship is not required for this role.')
        self.assertNotIn('citizenship', [f.category for f in flags])

    def test_clearance_required(self):
        flags = find_review_flags('Must have an active security clearance.')
        self.assertIn('clearance', [f.category for f in flags])

    def test_sponsorship_limitation(self):
        flags = find_review_flags('We will not provide visa sponsorship.')
        self.assertIn('sponsorship', [f.category for f in flags])

    def test_active_cka_required(self):
        flags = find_review_flags('Active CKA certification required.')
        self.assertIn('certification', [f.category for f in flags])

    def test_location_restriction(self):
        flags = find_review_flags('Candidates must reside in California or New York.')
        self.assertIn('location_restriction', [f.category for f in flags])

    def test_fedramp_is_not_clearance_or_citizenship(self):
        flags = find_review_flags('SRE FedRAMP program experience preferred.')
        self.assertEqual(flags, [])

    def test_no_claim_of_eligibility(self):
        flags = find_review_flags('Kubernetes and Terraform background required.')
        self.assertEqual(flags, [])

    def test_read_only_db_connection_closed_for_windows(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'data.sqlite3'
            # On Windows, sqlite3.Connection context manager commits but does not close.
            # Closing the writer explicitly lets TemporaryDirectory clean up the file.
            with closing(sqlite3.connect(db)) as cx, cx:
                cx.execute('CREATE TABLE discoveries (id INTEGER, company TEXT, title TEXT, location TEXT, url TEXT, status TEXT, score INTEGER, description TEXT)')
                cx.execute("INSERT INTO discoveries VALUES (1,'Example','SRE','Remote US','https://example.com','shortlist',99,'Must be a US citizen')")
            rows = load_saved_shortlist(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['title'], 'SRE')
            self.assertEqual(run(['--db', str(db)]), 0)
            # Verify SQLite file is not held open by the reader (especially on Windows).
            db.unlink()
            self.assertFalse(db.exists())

    def test_invalid_limit(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td)/'x.db'
            db.touch()
            with self.assertRaises(ValueError):
                load_saved_shortlist(db, 0)

    def test_missing_db_not_created(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td)/'missing.db'
            with self.assertRaises(FileNotFoundError):
                load_saved_shortlist(db)
            self.assertFalse(db.exists())


if __name__ == '__main__':
    unittest.main()
