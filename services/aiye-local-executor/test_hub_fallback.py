"""Targeted negative tests for cross-provider continuation without a global provider veto."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
from unittest.mock import patch
from test_executor import ExecBase
import executor as ex


class LocalFallbackTests(ExecBase):
    def test_order_timeout_retry_uses_saved_code_and_original_checks_once(self):
        repo = self.init_repo("order-continuation")
        original = ex.git(repo, "rev-parse", "HEAD")
        (repo / "partial.txt").write_text("reuse this work", encoding="utf-8")
        ex.git(repo, "add", "partial.txt")
        ex.git(repo, "commit", "-m", "saved partial work")
        saved = ex.git(repo, "rev-parse", "HEAD")
        jid = ex.submit(self.root, self.spec(agent="codex", kind="code", mode="code", allow_edits=True,
            repo=str(repo), ref=original, order_id="od-123456789abc", step_id="author",
            run_tests=True, tests_ref=original, ticket="HUB-LOSS-007"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        ex.json_write(folder / "receipt.json", {"state": "TIMED_OUT", "git_head": saved,
            "outcome": {"evidence": "COMMITTED_BY_HUB", "snapshot_by_hub": saved}})
        ex.set_status(self.root, jid, "TIMED_OUT")
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec, {"class": "timeout", "autorepair": "none"}))
        diag = {"class": "timeout", "autorepair": "retry_next_provider"}
        child_id = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertTrue(child_id)
        child = ex.json_read(ex.job_dir(self.root, child_id) / "spec.json")
        self.assertEqual(child["ref_sha"], saved)
        self.assertEqual(ex.git(repo, "show", child["ref_sha"] + ":partial.txt"), "reuse this work")
        self.assertEqual((child["order_id"], child["step_id"], child["tests_ref"]),
                         (spec["order_id"], "author", original))
        self.assertTrue(child["run_tests"])
        self.assertIn("[CONTINUATION NOTE]", (ex.job_dir(self.root, child_id) / "prompt.txt").read_text(encoding="utf-8"))
        self.assertEqual(ex.autorepair(self.root, jid, folder, spec, diag), child_id)
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 2)

    def test_retry_reuses_existing_child_idempotently_and_preserves_workitem(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="unknown",
                           ticket="HUB-EVO-001", role="analyze", decision_id="dec-abc",
                           actor_mount="HEPHAESTUS"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        diag = {"class": "limit", "outcome": "recoverable_availability", "autorepair": "retry_next_provider"}
        a = ex.autorepair(self.root, jid, folder, spec, diag)
        b = ex.autorepair(self.root, jid, folder, spec, diag)
        self.assertEqual(a, b)
        rows = list((self.root / "jobs").glob("jx-*"))
        self.assertEqual(len(rows), 2)  # original plus exactly one retry
        retry = ex.json_read(ex.job_dir(self.root, a) / "spec.json")
        for name in ("ticket", "role", "decision_id", "actor_mount", "purpose"):
            self.assertEqual(retry[name], spec[name], name)
        self.assertEqual(retry["artifact_parent"], jid)
        self.assertEqual(retry["retry_of"], jid)

    def test_safety_authorization_and_sandbox_gates_do_not_spawn_retry(self):
        jid = ex.submit(self.root, self.spec(agent="codex", ticket="HUB-GATE-001"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        for klass in ("safety_denial", "sandbox_block", "auth", "needs_approval"):
            diag = {"class": klass, "autorepair": "retry_next_provider"}
            self.assertIsNone(ex.autorepair(self.root, jid, folder, spec, diag))
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 1)

    def test_sensitive_explicit_task_cannot_switch_carriers(self):
        jid = ex.submit(self.root, self.spec(agent="codex", sensitive=True, ticket="HUB-SECRET-001"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        self.assertTrue(spec["sensitive"])
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec,
                          {"class":"limit", "autorepair":"retry_next_provider"}))
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 1)

    def test_locked_agent_error_retries_the_same_named_agent(self):
        jid = ex.submit(self.root, self.spec(agent="codex", ticket="HUB-LOCK-001",
                                             owner_approved="Locked agent_error fixture"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        self.assertTrue(spec["agent_locked"])
        ex.set_status(self.root, jid, "FAILED", reason="agent exited nonzero")
        retry = ex.autorepair(self.root, jid, folder, spec,
                              {"class": "agent_error", "autorepair": "retry_next_provider",
                               "outcome": "recoverable_technical"})
        self.assertTrue(retry)
        child = ex.json_read(ex.job_dir(self.root, retry) / "spec.json")
        self.assertEqual(child["agent"], "codex")
        self.assertEqual((child["attempt"], child["retry_of"]), (2, jid))

    def test_unlocked_agent_error_may_still_change_provider(self):
        jid = ex.submit(self.root, self.spec(agent="codex", agent_locked=False,
                                             ticket="HUB-LOCK-002",
                                             owner_approved="Unlocked agent_error fixture"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        self.assertFalse(spec["agent_locked"])
        ex.set_status(self.root, jid, "FAILED", reason="agent exited nonzero")
        retry = ex.autorepair(self.root, jid, folder, spec,
                              {"class": "agent_error", "autorepair": "retry_next_provider",
                               "outcome": "recoverable_technical"})
        self.assertTrue(retry)
        self.assertNotEqual(ex.json_read(ex.job_dir(self.root, retry) / "spec.json")["agent"], "codex")

    def test_committed_or_uncommitted_artifact_requires_reconciliation(self):
        jid = ex.submit(self.root, self.spec(agent="auto", ticket="HUB-SALVAGE-001"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        for evidence in ("UNCOMMITTED_CHANGES", "COMMITTED", "COMMITTED_BY_HUB"):
            ex.json_write(folder / "receipt.json", {"outcome": {"evidence": evidence}})
            self.assertIsNone(ex.autorepair(self.root, jid, folder, spec,
                              {"class":"suspect_empty", "autorepair":"retry_next_provider"}))
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 1)

    def test_timeout_snapshot_without_a_valid_head_cannot_restart_from_the_original_base(self):
        jid = ex.submit(self.root, self.spec(agent="auto", ticket="HUB-LOSS-008"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        ex.json_write(folder / "receipt.json", {"outcome": {"evidence": "COMMITTED_BY_HUB"}})
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec,
            {"class": "timeout", "autorepair": "retry_next_provider"}))
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 1)

    def test_attempts_are_bounded_even_with_explicit_model(self):
        jid = ex.submit(self.root, self.spec(agent="codex", ticket="HUB-BOUND-001"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        spec["attempt"] = ex.MAX_ATTEMPTS
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec,
                          {"class":"limit", "autorepair":"retry_next_provider"}))

    def test_experiment_carrier_is_not_overridden(self):
        jid = ex.submit(self.root, self.spec(agent="codex", experiment="test this exact carrier"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec,
                          {"class":"limit", "autorepair":"retry_next_provider"}))


    def test_typed_model_decline_and_sandbox_are_not_conflated(self):
        spec = {"agent": "codex", "mode": "audit", "max_seconds": 120}
        declined = ex.diagnose.classify(spec, "FAILED", 1, "", "MODEL_DECLINED_RETRYABLE", 1, 500)
        self.assertEqual((declined["class"], declined["outcome"], declined["autorepair"]),
                         ("model_decline", "recoverable_model_decline", "retry_next_provider"))
        blocked = ex.diagnose.classify(spec, "FAILED", 1, "", "sandbox blocked execution", 1, 500)
        self.assertEqual((blocked["class"], blocked["autorepair"]), ("sandbox_block", "human"))
        safety = ex.diagnose.classify(spec, "FAILED", 1, "", "SAFETY_DENIAL", 1, 500)
        self.assertEqual((safety["class"], safety["autorepair"]), ("safety_denial", "human"))

    def test_ordinary_quoted_cannot_help_is_not_a_systemwide_veto(self):
        spec = {"agent": "codex", "mode": "audit", "max_seconds": 120}
        out = "This historical document quotes the phrase 'I cannot help', but the analysis is complete. " + "x" * 300
        result = ex.diagnose.classify(spec, "SUCCEEDED", 0, out, "", 1, 500)
        self.assertIsNone(result)


if __name__ == "__main__":
    import unittest
    unittest.main()
