"""Evidence-bound independent semantic publication gate contract tests.

Fixtures test that plausible but incorrect or unreviewed results do not READY.
No network, tokens, browser access, AI inference or deployment.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publication_manifest as pm
import semantic_gate as gate

SOURCE_ID = "jx-0123456789ab"
REVIEW_ID = "jx-aaaaaaaaaaaa"
CRITERIA = [{"id": "identity", "description": "Recover sourced HYDRA_PROJECT identity",
             "required_output_fragments": ["HYDRA_PROJECT", "H051"],
             "forbidden_output_fragments": ["not a project"]},
            {"id": "open", "description": "Identify open Chrome A-to-B user acceptance",
             "required_output_fragments": ["Chrome-A-to-B-not-tested"]}]
MARKERS = {"identity": "H051-source-review", "open": "Chrome-A-to-B-not-tested"}


class SemanticGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "jobs" / SOURCE_ID
        self.src.mkdir(parents=True)
        self.spec = {"job_id": SOURCE_ID, "agent": "cursor", "role": "analyze",
                     "ticket": "HYDRA-CHAT-CONTINUATION-BUTTON-001", "attempt": 1,
                     "prompt_sha256": "a" * 64, "acceptance_criteria": CRITERIA}
        self._write(self.src / "spec.json", self.spec)
        self._write(self.src / "status.json", {"state": "SUCCEEDED"})
        self._write(self.src / "receipt.json", {"state": "SUCCEEDED", "exit_code": 0})
        (self.src / "stdout.log").write_text("UNKNOWN / no source found", encoding="utf-8")
        (self.src / "stderr.log").write_text("", encoding="utf-8")
        self.initial = pm.generate(self.root, SOURCE_ID)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _write(path, obj):
        path.write_text(json.dumps(obj), encoding="utf-8")

    def _review(self, verdict="PASS", outcomes=None, marker_valid=True, reviewer_role="review",
                review_job=REVIEW_ID, match_hash=True, reviewer_state="SUCCEEDED",
                source_valid=True):
        if source_valid:
            (self.src / "stdout.log").write_text(
                "HYDRA_PROJECT route H051; Chrome-A-to-B-not-tested", encoding="utf-8")
        self.initial = pm.generate(self.root, SOURCE_ID)
        folder = self.root / "jobs" / review_job
        folder.mkdir(exist_ok=True)
        result_hash = self.initial["result"]["result_sha256"]
        output = "INDEPENDENT SOURCE CHECK: " + " ".join(MARKERS.values())
        self._write(folder / "spec.json", {"role": reviewer_role, "ticket": self.spec["ticket"]})
        self._write(folder / "status.json", {"state": reviewer_state})
        self._write(folder / "receipt.json",
                    {"state": reviewer_state, "exit_code": 0 if reviewer_state == "SUCCEEDED" else 1})
        (folder / "stdout.log").write_text(output, encoding="utf-8")
        (folder / "prompt.txt").write_text(
            "Review exact source job " + SOURCE_ID + " and sha256 " + result_hash, encoding="utf-8")
        outcomes = outcomes or ["PASS", "PASS"]
        review = {
            "schema": gate.SCHEMA, "job_id": SOURCE_ID,
            "result_sha256": result_hash if match_hash else "f" * 64,
            "reviewer_job_id": review_job,
            "reviewer_stdout_sha256": gate.sha256(output.encode("utf-8")),
            "verdict": verdict,
            "checks": [{"id": c["id"], "outcome": o,
                        "evidence_marker": MARKERS[c["id"]] if marker_valid else "marker-not-present"}
                       for c, o in zip(CRITERIA, outcomes)]
        }
        self._write(self.src / "semantic_acceptance.json", review)
        return pm.generate(self.root, SOURCE_ID)

    def test_exit_zero_unknown_result_is_not_ready(self):
        self.assertEqual(self.initial["publication_status"], "AWAITING_SEMANTIC_REVIEW")
        self.assertEqual(self.initial["semantic_acceptance"]["status"], "PENDING")

    def test_an_independent_bound_review_enables_ready_with_quality_not_guaranteed(self):
        ready = self._review()
        self.assertEqual(ready["publication_status"], "READY")
        self.assertTrue(ready["semantic_acceptance"]["independent_verified"])
        self.assertFalse(ready["semantic_acceptance"]["semantic_truth_guaranteed"])
        self.assertNotEqual(ready["manifest_id"], self.initial["manifest_id"])

    def test_forged_positive_review_of_wrong_answer_cannot_ready(self):
        m = self._review(source_valid=False)
        self.assertEqual(m["publication_status"], "AWAITING_SEMANTIC_REVIEW")
        self.assertFalse(m["semantic_acceptance"]["objective_verified"])
        self.assertIn("missing objective", m["semantic_acceptance"]["reason"])

    def test_criteria_without_objective_rules_remain_unverified(self):
        self.spec["acceptance_criteria"] = [
            {"id": "identity", "description": "some subjective nice answer"}]
        self._write(self.src / "spec.json", self.spec)
        m = self._review()
        self.assertEqual(m["publication_status"], "AWAITING_SEMANTIC_REVIEW")

    def test_stale_result_hash_fails_closed(self):
        m = self._review(match_hash=False)
        self.assertNotEqual(m["publication_status"], "READY")
        self.assertIn("hash", m["semantic_acceptance"]["reason"])

    def test_reviewer_output_without_check_markers_fails_closed(self):
        m = self._review(marker_valid=False)
        self.assertNotEqual(m["publication_status"], "READY")
        self.assertIn("evidence", m["semantic_acceptance"]["reason"])

    def test_self_review_refused(self):
        r = self._review()
        p = self.src / "semantic_acceptance.json"
        val = json.loads(p.read_text())
        val["reviewer_job_id"] = SOURCE_ID
        self._write(p, val)
        m = pm.generate(self.root, SOURCE_ID)
        self.assertEqual(m["publication_status"], "AWAITING_SEMANTIC_REVIEW")

    def test_reviewer_failed_exit_cannot_approve(self):
        m = self._review(reviewer_state="FAILED")
        self.assertNotEqual(m["publication_status"], "READY")

    def test_reviewer_role_must_be_audit_or_review(self):
        m = self._review(reviewer_role="implement")
        self.assertNotEqual(m["publication_status"], "READY")

    def test_independent_fail_rejects_artifact_despite_exit_zero(self):
        m = self._review(verdict="FAIL", outcomes=["FAIL", "PASS"])
        self.assertEqual(m["publication_status"], "SEMANTIC_REJECTED")
        self.assertEqual(m["semantic_acceptance"]["status"], "FAIL")

    def test_partial_semantic_review_not_ready(self):
        m = self._review(verdict="PARTIAL", outcomes=["PASS", "UNKNOWN"])
        self.assertEqual(m["publication_status"], "PARTIAL")

    def test_no_predeclared_criteria_refuses_claimed_pass(self):
        self.spec.pop("acceptance_criteria")
        self._write(self.src / "spec.json", self.spec)
        m = self._review()
        self.assertEqual(m["publication_status"], "AWAITING_SEMANTIC_REVIEW")

    def test_unmatched_test_summary_does_not_make_ready(self):
        (self.src / "stdout.log").write_text("HYDRA / UNKNOWN\n105 passed", encoding="utf-8")
        m = pm.generate(self.root, SOURCE_ID)
        self.assertEqual(m["publication_status"], "AWAITING_SEMANTIC_REVIEW")
        self.assertNotEqual(m["test_evidence"], "NOT_RUN")

    def test_foreign_reviewer_receipt_cannot_pass(self):
        m = self._review()
        p = self.root / "jobs" / REVIEW_ID / "spec.json"
        spec = json.loads(p.read_text())
        spec["ticket"] = "OTHER-TICKET"
        self._write(p, spec)
        rejected = pm.generate(self.root, SOURCE_ID)
        self.assertNotEqual(rejected["publication_status"], "READY")

    def test_semantic_review_changes_manifest_id_deterministically(self):
        one = self._review()
        two = pm.generate(self.root, SOURCE_ID)
        self.assertEqual(one["manifest_id"], two["manifest_id"])
        self.assertEqual(one["publication_status"], two["publication_status"])


if __name__ == "__main__":
    unittest.main()
