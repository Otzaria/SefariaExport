"""The differential tests must have the pinned baseline even in shallow CI."""
import subprocess
import unittest
from unittest import mock

import issue8_baseline as baseline


class BaselineAvailabilityTest(unittest.TestCase):
    def test_present_baseline_needs_no_network(self):
        with mock.patch.object(baseline.subprocess, "run") as run:
            run.return_value.returncode = 0
            baseline.ensure_baseline()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:3], ["git", "cat-file", "-e"])

    def test_shallow_checkout_fetches_the_exact_commit(self):
        self.assertRegex(baseline.BASELINE_COMMIT, r"^[0-9a-f]{40}$")
        with mock.patch.object(baseline.subprocess, "run") as run:
            run.side_effect = [subprocess.CompletedProcess([], 1),
                               subprocess.CompletedProcess([], 0)]
            baseline.ensure_baseline()
        self.assertEqual(run.call_args.args[0],
                         ["git", "fetch", "--no-tags", "--depth=1", "origin", baseline.BASELINE_COMMIT])
        self.assertTrue(run.call_args.kwargs["check"])

    def test_failed_fetch_fails_the_preflight(self):
        with mock.patch.object(baseline.subprocess, "run") as run:
            run.side_effect = [subprocess.CompletedProcess([], 1),
                               subprocess.CalledProcessError(1, ["git", "fetch"])]
            with self.assertRaises(subprocess.CalledProcessError):
                baseline.ensure_baseline()

    def test_unavailable_baseline_is_an_error_instead_of_a_skip(self):
        with mock.patch.object(baseline.subprocess, "run",
                               side_effect=subprocess.CalledProcessError(128, ["git", "show"])):
            with self.assertRaisesRegex(RuntimeError, "run `python3 issue8_baseline.py`"):
                baseline.baseline_source("release_contract.py")


if __name__ == "__main__":
    unittest.main()
