"""Regression tests for the CI gate, independent of the application database."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_test_baseline as guard


class BaselineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / 'suite.log'

    def check(self, text, code):
        self.log.write_text(text)
        return guard.parse_failures(self.log, code)

    def test_completed_success(self):
        self.assertEqual(self.check('Found 2 test(s).\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n', 0), set())

    def test_subtests_are_counted_before_deduplication(self):
        log = ('Found 1 test(s).\nFAIL: test_x (app.C.test_x) (store=1)\n'
               'ERROR: test_x (app.C.test_x) (store=2)\n'
               'Ran 1 test in 0.2s\n\nFAILED (failures=1, errors=1)\n')
        self.assertEqual(self.check(log, 1), {'app.C.test_x'})

    def test_incomplete_or_inconsistent_runs_block_ci(self):
        success = 'Found 1 test(s).\nRan 1 test in 0.1s\n\nOK\n'
        for log, code in [
            ('', 0), ('Traceback (most recent call last):\n', 1), (success, 137),
            (success + 'Traceback (most recent call last):\n', 1),
            (success + success, 0), (success.replace('Found 1', 'Found 2'), 0),
            (success.replace('OK', 'OK (skipped=1)'), 0),
            (success.replace('OK', 'FAILED (errors=1)'), 1),
            (success.replace('1 test', '0 tests'), 0),
        ]:
            with self.subTest(log=log, code=code), self.assertRaises(ValueError):
                self.check(log, code)

    def test_only_known_failures_can_pass(self):
        known = 'known.C.test_x'
        baseline = self.log.with_name('baseline.txt')
        baseline.write_text(known + '\n')
        for name, result in [(known, 0), ('new.C.test_regression', 1)]:
            self.log.write_text(f'Found 1 test(s).\nFAIL: test_x ({name})\n'
                                'Ran 1 test in 0.1s\n\nFAILED (failures=1)\n')
            args = ['guard', '--log', str(self.log), '--exit-code', '1']
            with patch.object(guard, 'BASELINE', baseline), contextlib.redirect_stdout(io.StringIO()):
                with patch('sys.argv', args):
                    self.assertEqual(guard.main(), result)
                with patch('sys.argv', [*args, '--write-baseline']):
                    self.assertEqual(guard.main(), result)
                self.assertEqual(baseline.read_text(), known + '\n')


if __name__ == '__main__':
    unittest.main()
