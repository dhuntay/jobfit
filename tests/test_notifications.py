import json
from pathlib import Path
import tempfile
import unittest

from jobfit.notifications import NotificationError, collect_archived_new_jobs, dispatch
from jobfit.notifications_cli import run


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.reports = self.root / 'reports'
        self.reports.mkdir()
        self.state = self.root / 'alerts' / 'notification-state.json'
        self.inbox = self.root / 'alerts' / 'latest.md'
        self.calls = []
        self.sender = lambda pending, script: self.calls.append(list(pending))
        self.toast = self.root / 'test.ps1'
        self.toast.write_text('')

    def post(self, name='01', jobs=None):
        payload = {'schema': 1, 'new_jobs': jobs if jobs is not None else [self.job()]}
        (self.reports / f'jobfit-20261122T08000{name}.json').write_text(json.dumps(payload), encoding='utf-8')

    @staticmethod
    def job(url='https://example.org/a', status='shortlist', title='Sr. SRE'):
        return {
            'url': url, 'title': title, 'company': 'Example Co', 'location': 'Remote US',
            'evidence_priority_points': 88, 'status': status,
            'explicit_eligibility_flags': [{'category': 'citizenship', 'excerpt': 'US citizen required'}],
            'seniority_review': False,
        }

    def dispatch(self, mode='toast'):
        return dispatch(self.reports, self.state, self.inbox, mode=mode,
                        toast_script=self.toast, sender=self.sender)

    def test_no_new_jobs_no_notification(self):
        self.post(jobs=[])
        self.assertEqual(self.dispatch()['dispatched'], 0)
        self.assertFalse(self.state.exists())

    def test_new_shortlist_dispatches_once(self):
        self.post()
        self.assertEqual(self.dispatch()['dispatched'], 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.dispatch()['dispatched'], 0)
        self.assertEqual(len(self.calls), 1)
        self.assertIn('https://example.org/a', self.inbox.read_text())

    def test_location_review_never_pops(self):
        self.post(jobs=[self.job(status='review_location')])
        self.assertEqual(self.dispatch()['known'], 0)
        self.assertEqual(len(self.calls), 0)

    def test_skipped_never_pops(self):
        self.post(jobs=[self.job(status='skip')])
        self.assertEqual(self.dispatch()['known'], 0)

    def test_retry_after_sender_failure_even_if_latest_overwritten(self):
        self.post()
        (self.reports / 'latest.json').write_text(json.dumps({'schema':1,'new_jobs': []}))
        def fail(pending, script):
            raise NotificationError('desktop unavailable')
        with self.assertRaises(NotificationError):
            dispatch(self.reports, self.state, self.inbox, toast_script=self.toast, sender=fail)
        self.assertFalse(self.state.exists())
        self.post('02', jobs=[])
        self.assertEqual(self.dispatch()['dispatched'], 1)

    def test_baseline_existing_archives(self):
        self.post()
        self.assertEqual(self.dispatch('baseline')['baselined'], 1)
        self.assertEqual(self.dispatch()['dispatched'], 0)
        self.post('02', jobs=[self.job(url='https://example.org/b')])
        self.assertEqual(self.dispatch()['dispatched'], 1)

    def test_dry_run_does_not_write_state_or_send(self):
        self.post()
        self.assertEqual(self.dispatch('dry-run')['pending'], 1)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.inbox.exists())
        self.assertEqual(self.calls, [])

    def test_archived_duplicate_sent_only_once(self):
        self.post()
        self.post('02')
        self.assertEqual(len(collect_archived_new_jobs(self.reports)), 1)
        self.assertEqual(self.dispatch()['dispatched'], 1)

    def test_invalid_archive_aborts_without_state_change(self):
        self.post()
        (self.reports / 'jobfit-corrupted.json').write_text('{')
        with self.assertRaises(NotificationError):
            self.dispatch()
        self.assertFalse(self.state.exists())

    def test_corrupted_state_is_not_silently_reset(self):
        self.post()
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text('not-json')
        with self.assertRaises(NotificationError):
            self.dispatch()

    def test_untrusted_title_remains_data_only(self):
        self.post(jobs=[self.job(title='$(Remove-Item C:/) \n Sr. SRE')])
        self.dispatch()
        self.assertIn('$(Remove-Item C:/)', self.inbox.read_text())
        self.assertEqual(len(self.calls), 1)

    def test_invalid_url_is_rejected(self):
        self.post(jobs=[self.job(url='javascript:alert(1)')])
        with self.assertRaises(NotificationError):
            self.dispatch()

    def test_cli_baseline_and_dry_run(self):
        self.post()
        self.assertEqual(run(['--reports',str(self.reports),'--state',str(self.state),'--inbox',str(self.inbox),'--dry-run']),0)
        self.assertFalse(self.state.exists())
        self.assertEqual(run(['--reports',str(self.reports),'--state',str(self.state),'--inbox',str(self.inbox),'--baseline']),0)
        self.assertTrue(self.state.exists())


if __name__ == '__main__':
    unittest.main()

# End-to-end check: archived output from the real monitor is consumed by the notifier.
class MonitorNotificationIntegrationTest(unittest.TestCase):
    def test_real_monitor_report_dispatched_once(self):
        from jobfit.monitor import MonitorPaths, run_monitor
        from jobfit.discovery import Job
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / 'profile.json'
            profile.write_text(json.dumps({'evidence': [
                {'id':'P1','category':'professional','claim':'Production Kubernetes SRE Terraform Prometheus'}
            ]}))
            sources = root / 'sources.json'
            sources.write_text(json.dumps({'sources': [
                {'provider': 'greenhouse', 'board':'testboard', 'company':'Example Co'}
            ]}))
            paths = MonitorPaths(root / 'db.sqlite3', profile, sources,
                                 root / 'state.json', root / 'reports')
            job = Job('greenhouse','testboard','Example Co','abc123',
                      'Senior Site Reliability Engineer','Remote US', 'remote',
                      'https://example.org/roles/abc123', 'Kubernetes Terraform Prometheus')
            first = run_monitor(paths, fetcher=lambda source: [job])
            self.assertEqual(first['report']['summary']['new_relevant'], 1)
            self.assertEqual(first['report']['new_jobs'][0]['status'], 'shortlist')
            calls = []
            send = lambda pending, script: calls.append(pending)
            state = root / 'alerts' / 'state.json'
            inbox = root / 'alerts' / 'latest.md'
            toast = root / 'popup.ps1'
            result = dispatch(paths.reports_dir, state, inbox, toast_script=toast, sender=send)
            self.assertEqual(result['dispatched'], 1)
            self.assertEqual(calls[0][0]['title'], job.title)
            second = run_monitor(paths, fetcher=lambda source: [job])
            self.assertEqual(second['report']['summary']['new_relevant'], 0)
            self.assertEqual(dispatch(paths.reports_dir, state, inbox, toast_script=toast, sender=send)['dispatched'], 0)
            self.assertEqual(len(calls), 1)
