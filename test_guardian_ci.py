"""Offline, synthetic acceptance tests for Guardian CI health classification."""
import json
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import guardian_ci as guardian

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def run(hours_ago=1, *, status="completed", conclusion="success", run_id=123):
    return {
        "id": run_id,
        "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "status": status,
        "conclusion": conclusion,
    }


def classify(*runs):
    return guardian.evaluate_runs({"workflow_runs": list(runs)}, now=NOW, repo="jlemay90/j-god-agent")


class GuardianCiTests(unittest.TestCase):
    def test_recent_success_is_healthy_with_traceable_url(self):
        result = classify(run())
        self.assertEqual(result["status"], "HEALTHY")
        self.assertEqual(result["reason"], "LATEST_CI_RUN_SUCCEEDED")
        self.assertEqual(result["run_url"], "https://github.com/jlemay90/j-god-agent/actions/runs/123")

    def test_recent_failure_is_detected(self):
        result = classify(run(conclusion="failure"))
        self.assertEqual(result["status"], "ATTENTION")
        self.assertEqual(result["reason"], "LATEST_CI_RUN_FAILED")

    def test_new_failure_overrides_older_success(self):
        result = classify(run(50, run_id=77), run(1, conclusion="failure", run_id=88))
        self.assertEqual(result["status"], "ATTENTION")
        self.assertEqual(result["run_id"], 88)

    def test_stalled_workflow_is_detected(self):
        result = classify(run(6, status="in_progress", conclusion=None))
        self.assertEqual(result["status"], "ATTENTION")
        self.assertEqual(result["reason"], "CI_RUN_MAY_BE_STALLED")

    def test_recent_in_progress_workflow_is_not_called_failure(self):
        result = classify(run(0.2, status="in_progress", conclusion=None))
        self.assertEqual(result["status"], "PENDING")

    def test_old_success_is_stale_evidence_not_failure(self):
        result = classify(run(200))
        self.assertEqual(result["status"], "STALE")
        self.assertEqual(result["reason"], "CI_EVIDENCE_OLDER_THAN_THRESHOLD")

    def test_missing_runs_are_unknown_not_healthy(self):
        self.assertEqual(classify()["status"], "UNKNOWN")

    def test_malformed_payload_is_unknown(self):
        self.assertEqual(guardian.evaluate_runs({"workflow_runs": {}}, now=NOW)["status"], "UNKNOWN")
        self.assertEqual(guardian.evaluate_runs([], now=NOW)["status"], "UNKNOWN")

    def test_corrupt_timestamps_do_not_create_fake_green(self):
        self.assertEqual(classify({"created_at": "invalid", "status": "completed", "conclusion": "success"})["status"], "UNKNOWN")

    def test_cancelled_latest_run_cannot_establish_success(self):
        result = classify(run(9), run(1, conclusion="cancelled"))
        self.assertEqual(result["status"], "UNKNOWN")

    def test_future_run_is_reported_as_clock_skew(self):
        result = classify(run(-4))
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "CLOCK_SKEW")

    def test_unrecognized_state_cannot_establish_success(self):
        self.assertEqual(classify(run(status="unexpected"))["status"], "UNKNOWN")

    def test_bad_repo_is_rejected_before_network(self):
        with patch.object(guardian.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(ValueError):
                guardian.fetch_ci_runs("github.com/owner/../bad", "dummy")
            urlopen.assert_not_called()

    def test_no_token_is_rejected_before_network(self):
        with patch.object(guardian.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(ValueError):
                guardian.fetch_ci_runs("jlemay90/j-god-agent", "")
            urlopen.assert_not_called()

    def test_denied_api_is_unknown_without_leaking_body(self):
        from urllib.error import HTTPError
        with patch.dict(guardian.os.environ, {"GITHUB_TOKEN": "fictional-test-token", "GITHUB_REPOSITORY": "jlemay90/j-god-agent"}, clear=True):
            with patch.object(guardian, "fetch_ci_runs", side_effect=HTTPError("https://api.github.com", 403, "private diagnostic", {}, None)):
                with patch.object(guardian, "write_summary") as summary:
                    self.assertEqual(guardian.main([]), 0)
                    report = summary.call_args.args[0]
                    self.assertEqual(report["status"], "UNKNOWN")
                    self.assertEqual(report["reason"], "GITHUB_HTTP_403")
                    self.assertNotIn("fictional-test-token", json.dumps(report))

    def test_diagnostic_exits_nonzero_on_evidenced_failure(self):
        with patch.dict(guardian.os.environ, {"GITHUB_TOKEN": "dummy", "GITHUB_REPOSITORY": "jlemay90/j-god-agent"}, clear=True):
            with patch.object(guardian, "fetch_ci_runs", return_value={"workflow_runs": [run(conclusion="failure")]}):
                with patch.object(guardian, "write_summary") as summary:
                    with patch.object(guardian, "datetime") as dt:
                        dt.now.return_value = NOW
                        self.assertEqual(guardian.main([]), 1)
                    self.assertEqual(summary.call_args.args[0]["status"], "ATTENTION")


if __name__ == "__main__":
    unittest.main()
