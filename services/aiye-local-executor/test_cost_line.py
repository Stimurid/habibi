"""Failed-spend accounting must not hide retries, archive copies or missing measurements."""
import test_support  # noqa: F401
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import cost_line


class CostLineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def job(self, jid, ordinary=0, state="SUCCEEDED", sub="jobs", source="measured", **extra):
        path = self.root / sub / jid / "receipt.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"state": state, "ticket": "TEST-007", "ended_at": "2026-12-13T10:00:00Z",
            "tokens": {"input": ordinary, "output": 0, "cache": 1_000_000, "source": source}, **extra}), encoding="utf-8")
        return path

    def test_active_copy_wins_without_counting_the_archive_twice(self):
        self.job("jx-a", 90)
        self.job("jx-a", 900, state="FAILED", sub="jobs-archive")
        result = cost_line.cost_line(self.root)
        self.assertEqual((result["jobs"], result["ordinary"], result["failed_ordinary"]), (1, 90, 0))

    def test_archived_failure_and_successful_retry_both_count(self):
        self.job("jx-a", 70, state="TIMED_OUT", sub="jobs-archive", diagnosis={"class": "timeout"})
        self.job("jx-b", 930, retry_of="jx-a")
        result = cost_line.cost_line(self.root)
        self.assertEqual(result["failed_spend_budget"]["measured_percent"], 7)
        self.assertEqual(result["failed_spend_budget"]["verdict"], "WITHIN_MEASURED_TARGET")
        self.assertEqual(result["failed_ordinary"], 70)
        self.assertEqual(result["by_failure"]["timeout"]["ordinary"], 70)
        self.assertEqual(result["cache"], 2_000_000)

    def test_over_target_is_not_hidden_by_later_success_or_unknowns(self):
        self.job("jx-a", 71, state="FAILED")
        self.job("jx-b", 929)
        self.job("jx-c", source="unknown")
        result = cost_line.cost_line(self.root)
        self.assertEqual(result["failed_spend_budget"]["verdict"], "OVER_TARGET")
        self.assertEqual(result["failed_spend_budget"]["semantic_acceptance"], "NOT_ASSESSED")

    def test_measured_zero_is_known_but_unknown_zero_cannot_turn_green(self):
        self.job("jx-a", 100)
        self.job("jx-b", 0, state="FAILED")
        self.assertEqual(cost_line.cost_line(self.root)["unmeasured_jobs"], 0)
        self.job("jx-c", 0, state="FAILED", source="unknown")
        result = cost_line.cost_line(self.root)
        self.assertEqual(result["unmeasured_jobs"], 1)
        self.assertEqual(result["failed_spend_budget"]["verdict"], "INSUFFICIENT_EVIDENCE")

    def test_unknown_nonzero_counters_are_not_claimed_as_measurements(self):
        self.job("jx-a", 100, state="FAILED", source="unknown")
        result = cost_line.cost_line(self.root)
        self.assertEqual((result["ordinary"], result["unmeasured_jobs"]), (0, 1))
        self.assertIsNone(result["failed_spend_budget"]["measured_percent"])

    def test_corrupt_current_receipt_is_visible_and_not_replaced_by_stale_archive(self):
        self.job("jx-a", 100).write_text("broken", encoding="utf-8")
        self.job("jx-a", 100, sub="jobs-archive")
        self.job("jx-b", 100)
        result = cost_line.cost_line(self.root)
        self.assertEqual((result["jobs"], result["ordinary"], result["scan_errors"]), (1, 100, 1))
        self.assertEqual(result["failed_spend_budget"]["verdict"], "INSUFFICIENT_EVIDENCE")

    def test_empty_data_cannot_turn_green(self):
        self.assertEqual(cost_line.cost_line(self.root)["failed_spend_budget"]["verdict"], "INSUFFICIENT_EVIDENCE")

    def test_missing_state_cannot_turn_green(self):
        self.job("jx-a", 100, state=None)
        result = cost_line.cost_line(self.root)
        self.assertEqual(result["unclassified_jobs"], 1)
        self.assertEqual(result["failed_spend_budget"]["verdict"], "INSUFFICIENT_EVIDENCE")

    def test_finished_job_without_receipt_blocks_a_complete_verdict_but_running_job_does_not(self):
        self.job("jx-a", 100)
        path = self.job("jx-b")
        path.unlink()
        (path.parent / "status.json").write_text(json.dumps({"state": "RUNNING"}), encoding="utf-8")
        self.assertEqual(cost_line.cost_line(self.root)["scan_errors"], 0)
        (path.parent / "status.json").write_text(json.dumps({"state": "FAILED"}), encoding="utf-8")
        result = cost_line.cost_line(self.root)
        self.assertEqual(result["scan_errors"], 1)
        self.assertEqual(result["failed_spend_budget"]["verdict"], "INSUFFICIENT_EVIDENCE")

    def test_prefix_and_time_filter_keep_the_requested_population(self):
        self.job("jx-a", 100, ended_at="2026-12-12T10:00:00Z")
        self.job("jx-b", 100, ticket="OTHER-001")
        self.job("jx-c", 100, state="FAILED")
        result = cost_line.cost_line(self.root, prefix="TEST", since="2026-12-13")
        self.assertEqual((result["jobs"], result["ordinary"], result["failed_ordinary"]), (1, 100, 100))

    def test_cli_all_does_not_launch_models_and_returns_the_budget(self):
        self.job("jx-a", 100)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cost_line.main(["--root", str(self.root), "--all", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["failed_spend_budget"]["target_percent"], 7)


if __name__ == "__main__":
    unittest.main()
