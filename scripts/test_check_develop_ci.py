"""The main PR must reference a complete develop push, even after a rerun."""
import unittest
from unittest.mock import patch

import check_develop_ci as gate


class DevelopGateTests(unittest.TestCase):
    def setUp(self):
        self.run_info = dict(id=42, head_branch='develop', head_sha='abc', event='push',
                             status='completed', conclusion='success', html_url='run-42')
        self.jobs = [dict(name=name, head_sha='abc', conclusion='success')
                     for name in sorted(gate.REQUIRED)]

    def verify(self, *runs):
        with patch.object(gate, 'api', side_effect=[
            {'workflow_runs': list(runs)}, {'jobs': self.jobs},
        ]) as api:
            result = gate.verify('owner/repo', 'abc')
            self.assertIn('workflows/ci.yml/runs?branch=develop&event=push&head_sha=abc',
                          api.call_args_list[0].args[0])
            self.assertIn('runs/42/jobs', api.call_args_list[1].args[0])
            return result

    def test_exact_push(self):
        self.assertEqual(self.verify(self.run_info), 'run-42')

    def test_no_run(self):
        with self.assertRaises(ValueError):
            self.verify()

    def test_cannot_use_an_old_or_unrelated_success(self):
        for changes in (dict(event='workflow_dispatch'), dict(event='pull_request'),
                        dict(head_branch='main'), dict(head_sha='other'),
                        dict(status='in_progress', conclusion=None),
                        dict(conclusion='failure'), dict(conclusion='cancelled')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.verify({**self.run_info, **changes}, self.run_info)

    def test_missing_skipped_failed_or_unrelated_job(self):
        job = self.jobs.pop()
        for changes in (dict(name='MySQL full suite (diagnostic)'), dict(conclusion='skipped'),
                        dict(conclusion='failure'), dict(head_sha='other')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.jobs.append({**job, **changes})
                try:
                    self.verify(self.run_info)
                finally:
                    self.jobs.pop()
        with self.assertRaises(ValueError):
            self.verify(self.run_info)
