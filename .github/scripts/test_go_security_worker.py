import copy
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from wait_go_security_worker import wait_for_worker


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.run = {
            "id": 42, "head_branch": "automation/go-security-validation-123-1",
            "head_sha": "a" * 40, "event": "workflow_dispatch",
            "path": ".github/workflows/go-security-update-worker.yml",
            "head_repository": {"full_name": "example/repo"},
            "run_attempt": 1, "status": "completed", "conclusion": "success",
        }

    def wait(self):
        return wait_for_worker("example/repo", self.run["head_branch"], "a" * 40)

    def response(self, runs):
        return SimpleNamespace(stdout=json.dumps({"workflow_runs": runs}))

    @patch("wait_go_security_worker.time.sleep")
    @patch("wait_go_security_worker.subprocess.run")
    def test_waits_for_matching_successful_run(self, api, sleep):
        pending = {**self.run, "status": "in_progress", "conclusion": None}
        api.side_effect = [
            self.response([]), self.response([pending]), self.response([self.run]),
        ]
        self.assertEqual(self.wait(), 42)
        self.assertEqual(sleep.call_count, 2)

    @patch("wait_go_security_worker.subprocess.run")
    def test_rejects_mismatched_run_provenance(self, api):
        for field, value in [
            ("head_branch", "main"), ("head_sha", "b" * 40),
            ("event", "pull_request"), ("path", ".github/workflows/other.yml"),
            ("head_repository", {"full_name": "untrusted/fork"}), ("run_attempt", 2),
        ]:
            with self.subTest(field=field):
                run = copy.deepcopy(self.run)
                run[field] = value
                api.return_value = self.response([run])
                with self.assertRaisesRegex(RuntimeError, "provenance mismatch"):
                    self.wait()

    @patch("wait_go_security_worker.subprocess.run")
    def test_rejects_duplicate_or_failed_runs(self, api):
        api.return_value = self.response([self.run, self.run])
        with self.assertRaisesRegex(RuntimeError, "Multiple worker runs"):
            self.wait()
        for conclusion in ("failure", "cancelled", "timed_out", "skipped"):
            with self.subTest(conclusion=conclusion):
                api.return_value = self.response([{**self.run, "conclusion": conclusion}])
                with self.assertRaisesRegex(RuntimeError, f"finished with {conclusion}"):
                    self.wait()

    @patch("wait_go_security_worker.subprocess.run")
    def test_propagates_api_failure(self, api):
        api.side_effect = subprocess.CalledProcessError(1, ["gh", "api"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.wait()

    @patch("wait_go_security_worker.time.monotonic", side_effect=[0, 3001])
    @patch("wait_go_security_worker.subprocess.run")
    def test_times_out_without_publishing(self, api, monotonic):
        with self.assertRaisesRegex(RuntimeError, "Timed out"):
            self.wait()
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
