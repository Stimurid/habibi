"""G3 evidence-return publisher: offline contract tests.

Builds job folders by hand (status.json/spec.json/receipt.json/stdout.log/
stderr.log) exactly as executor.py would leave them, then exercises
publication_manifest in isolation. No git, no network, no process spawn.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publication_manifest as pm  # noqa: E402

JOB_ID = "jx-0123456789ab"


class PubBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def make_job(self, job_id=JOB_ID, status=None, spec=None, receipt=None,
                stdout="", stderr="", launch=None):
        folder = self.root / "jobs" / job_id
        folder.mkdir(parents=True, exist_ok=True)
        if status is not None:
            (folder / "status.json").write_text(json.dumps(status), encoding="utf-8")
        if spec is not None:
            (folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        if receipt is not None:
            (folder / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        (folder / "stdout.log").write_bytes(stdout.encode("utf-8"))
        (folder / "stderr.log").write_bytes(stderr.encode("utf-8"))
        if launch is not None:
            (folder / "launch.json").write_text(json.dumps(launch), encoding="utf-8")
        return folder

    def base_spec(self, **over):
        s = {"job_id": JOB_ID, "agent": "claude", "model": "sonnet", "mode": "audit",
             "role": "review", "ticket": "HYDRA-1", "client": "TEST",
             "prompt_sha256": "a" * 64, "attempt": 1, "retry_of": None,
             "repo": None, "ref": "HEAD"}
        s.update(over)
        return s

    def base_receipt(self, state, **over):
        r = {"job_id": JOB_ID, "state": state, "exit_code": 0 if state == "SUCCEEDED" else 1,
             "diagnosis": None, "quality": None, "git_head": None, "git_status_short": "",
             "git_branch": None, "prompt_sha256": "a" * 64}
        r.update(over)
        return r


class RefusalTests(PubBase):
    def test_unknown_job_raises(self):
        with self.assertRaisesRegex(pm.PublicationError, "unknown job"):
            pm.generate(self.root, JOB_ID)

    def test_queued_job_is_blocked_not_ready(self):
        self.make_job(status={"state": "QUEUED"}, spec=self.base_spec())
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "BLOCKED")

    def test_running_job_refuses_publish_ready(self):
        self.make_job(status={"state": "RUNNING"}, spec=self.base_spec())
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "BLOCKED")
        self.assertIn("RUNNING", " ".join(m["publication_notes"]))

    def test_terminal_state_without_receipt_is_blocked(self):
        # Worker-crash path: status says FAILED but no receipt.json was ever written.
        self.make_job(status={"state": "FAILED"}, spec=self.base_spec())
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "BLOCKED")
        self.assertIn("receipt.json is missing", " ".join(m["publication_notes"]))

    def test_cancelled_job_is_blocked(self):
        self.make_job(status={"state": "CANCELLED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("CANCELLED"))
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "BLOCKED")


class OutcomeTests(PubBase):
    def test_succeeded_without_review_is_not_ready(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("SUCCEEDED"), stdout="findings: all good " * 30)
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "AWAITING_SEMANTIC_REVIEW")
        self.assertEqual(m["semantic_acceptance"]["status"], "PENDING")
        self.assertEqual(m["terminal_status"], "SUCCEEDED")
        self.assertIsNone(m["error_class"])

    def test_succeeded_without_evidence_is_partial_not_ready(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("SUCCEEDED", quality="SUSPECT_EMPTY",
                                                 diagnosis={"class": "suspect_empty"}),
                      stdout="<think>never finished")
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "PARTIAL")
        self.assertEqual(m["error_class"], "suspect_empty")

    def test_failed_job_is_partial_with_error_class(self):
        self.make_job(status={"state": "FAILED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("FAILED", diagnosis={"class": "agent_error",
                                                                     "explanation": "the agent exited with code 1"}),
                      stderr="Traceback: boom")
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual((m["publication_status"], m["error_class"]), ("PARTIAL", "agent_error"))
        self.assertIn("agent exited", m["diagnosis_explanation"])

    def test_timed_out_job_is_partial(self):
        self.make_job(status={"state": "TIMED_OUT"}, spec=self.base_spec(),
                      receipt=self.base_receipt("TIMED_OUT", diagnosis={"class": "timeout"}))
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "PARTIAL")

    def test_auth_failure_is_needs_auth_not_partial(self):
        self.make_job(status={"state": "FAILED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("FAILED", diagnosis={"class": "auth"}),
                      stderr="Authentication required. Run 'agent login'")
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["publication_status"], "NEEDS_AUTH")

    def test_retry_chain_is_recorded(self):
        self.make_job(status={"state": "SUCCEEDED"},
                      spec=self.base_spec(attempt=2, retry_of="jx-aaaaaaaaaaaa"),
                      receipt=self.base_receipt("SUCCEEDED"))
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual((m["attempt_id"], m["retry_of"]), (f"{JOB_ID}#2", "jx-aaaaaaaaaaaa"))


class EvidenceHandlingTests(PubBase):
    def test_test_evidence_not_run_when_no_summary_present(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("SUCCEEDED"), stdout="just prose, no test runner output")
        m = pm.generate(self.root, JOB_ID)
        self.assertEqual(m["test_evidence"], "NOT_RUN")

    def test_test_evidence_captures_only_the_summary_line(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("SUCCEEDED"),
                      stdout="lots of chatter here\nRan 12 tests in 0.4s\nOK (skipped=1)\nmore chatter")
        m = pm.generate(self.root, JOB_ID)
        self.assertIn("Ran 12 tests", m["test_evidence"])
        self.assertNotIn("lots of chatter", m["test_evidence"])

    def test_manifest_never_contains_raw_prompt_or_full_logs(self):
        secret_prompt_marker = "SECRET_PROMPT_BODY_MARKER_XYZ"
        huge_stdout = secret_prompt_marker + ("x" * 5000)
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"),
                      stdout=huge_stdout, stderr="raw stderr body should not leak either")
        folder = self.root / "jobs" / JOB_ID
        (folder / "prompt.txt").write_text("the real prompt body, never to be echoed", encoding="utf-8")
        m = pm.generate(self.root, JOB_ID)
        blob = json.dumps(m)
        self.assertNotIn(secret_prompt_marker, blob)
        self.assertNotIn("the real prompt body", blob)
        self.assertNotIn("raw stderr body", blob)
        # only hashes/byte counts should represent the logs
        self.assertEqual(m["output_manifest"]["stdout_bytes"], len(huge_stdout.encode("utf-8")))
        self.assertEqual(m["output_manifest"]["stdout_sha256"], pm.sha256_bytes(huge_stdout.encode("utf-8")))

    def test_credential_shaped_field_is_redacted(self):
        spec = self.base_spec(client="token=sk-abcdefghijklmnopqrstuvwx")
        self.make_job(status={"state": "SUCCEEDED"}, spec=spec, receipt=self.base_receipt("SUCCEEDED"))
        m = pm.generate(self.root, JOB_ID)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwx", json.dumps(m))

    def test_credential_shaped_test_summary_line_is_redacted(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"),
                      stdout="OK (1 passed, api_key: sk-abcdefghijklmnopqrstuvwx)")
        m = pm.generate(self.root, JOB_ID)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwx", m["test_evidence"])

    def test_no_credentials_used_or_required_to_generate(self):
        # Sanity: generate() never looks at environment variables or any secret store.
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-should-never-be-read",
                                     "MINIMAX_API_KEY": "also-never-read"}, clear=False):
            self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"))
            m = pm.generate(self.root, JOB_ID)
        self.assertNotIn("sk-should-never-be-read", json.dumps(m))
        self.assertNotIn("also-never-read", json.dumps(m))


class IdempotencyTests(PubBase):
    def test_repeated_generate_is_deterministic_and_appends_ledger(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"))
        first = pm.generate(self.root, JOB_ID)
        second = pm.generate(self.root, JOB_ID)
        self.assertEqual(first["manifest_id"], second["manifest_id"])
        without_ts = lambda m: {k: v for k, v in m.items() if k != "generated_at"}
        self.assertEqual(without_ts(first), without_ts(second))
        ledger = (self.root / "logs" / "publication_ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(ledger), 2)   # append-only: one line per invocation
        self.assertFalse(json.loads(ledger[1])["changed"])

    def test_different_job_states_produce_different_manifest_ids(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"))
        ready = pm.generate(self.root, JOB_ID)
        self.make_job(status={"state": "FAILED"}, spec=self.base_spec(),
                      receipt=self.base_receipt("FAILED", diagnosis={"class": "agent_error"}))
        failed = pm.generate(self.root, JOB_ID)
        self.assertNotEqual(ready["manifest_id"], failed["manifest_id"])
        ledger = (self.root / "logs" / "publication_ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(json.loads(ledger[1])["changed"])

    def test_manifest_file_is_written_and_idempotent_on_disk(self):
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"))
        pm.generate(self.root, JOB_ID)
        path = self.root / "jobs" / JOB_ID / "publication_manifest.json"
        first_bytes = path.read_bytes()
        pm.generate(self.root, JOB_ID)
        second = json.loads(path.read_bytes())
        self.assertEqual(json.loads(first_bytes)["manifest_id"], second["manifest_id"])


class DeliveryVerificationTests(PubBase):
    def setUp(self):
        super().setUp()
        self.make_job(status={"state": "SUCCEEDED"}, spec=self.base_spec(), receipt=self.base_receipt("SUCCEEDED"))
        self.manifest = pm.generate(self.root, JOB_ID)

    def test_record_delivery_requires_existing_manifest(self):
        with self.assertRaisesRegex(pm.PublicationError, "call generate"):
            pm.record_delivery(self.root, "jx-ffffffffffff", {})

    def test_record_delivery_requires_fields(self):
        with self.assertRaisesRegex(pm.PublicationError, "missing fields"):
            pm.record_delivery(self.root, JOB_ID, {"channel": "git"})

    def test_supplied_readback_match_stays_unverified_without_provider_fetch(self):
        receipt = {"channel": "git", "external_ref": "https://github.com/x/y/issues/1#comment",
                  "readback_sha256": self.manifest["result"]["result_sha256"],
                  "verified_by": "operator", "verified_at": pm.utc()}
        m = pm.record_delivery(self.root, JOB_ID, receipt)
        self.assertEqual(m["publication_status"], "PARTIAL")
        self.assertFalse(m["delivery"]["verified"])
        self.assertEqual(m["delivery"]["git"]["state"], "SUPPLIED_RECEIPT_MATCH_UNVERIFIED")

    def test_mismatched_readback_is_blocked_never_silently_published(self):
        receipt = {"channel": "drive", "external_ref": "drive:index-doc",
                  "readback_sha256": "deadbeef" * 8, "verified_by": "operator", "verified_at": pm.utc()}
        m = pm.record_delivery(self.root, JOB_ID, receipt)
        self.assertEqual(m["publication_status"], "BLOCKED")
        self.assertFalse(m["delivery"]["verified"])
        self.assertEqual(m["delivery"]["drive"]["state"], "MISMATCH")

    def test_invalid_channel_rejected(self):
        with self.assertRaisesRegex(pm.PublicationError, "channel"):
            pm.record_delivery(self.root, JOB_ID, {"channel": "slack", "external_ref": "x",
                                                    "readback_sha256": "y", "verified_by": "z", "verified_at": "w"})


if __name__ == "__main__":
    unittest.main()
