"""Offline tests: GitHub transport is untrusted; no RDC, model API, or live GitHub."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import github_issue_bridge as gb


class FakeClient:
    def __init__(self, issues=None):
        self.issues = issues or []
        self.posted = {}
        self.fail_once = False

    def list_requests(self, label):
        return self.issues

    def comments(self, number):
        return list(self.posted.get(number, []))

    def comment(self, number, body):
        if self.fail_once:
            self.fail_once = False
            raise gb.BridgeBlocked("GITHUB_API_FAILED")
        self.posted.setdefault(number, []).append({"body": body})


def request(**updates):
    data = {
        "schema": gb.REQUEST_SCHEMA,
        "request_id": "rq-safe-test-0001",
        "prompt": "Inspect the current state and return a short public verdict.",
        "mode": "audit",
        "agent": "codex",
        "kind": "reasoning",
        "max_seconds": 60,
        "max_turns": 2,
    }
    data.update(updates)
    return data


def issue(req=None, *, number=41, author="OWNER", state="open", label="aiye-hub-request"):
    payload = request() if req is None else req
    return {
        "number": number,
        "body": gb.REQUEST_PREFIX + json.dumps(payload, ensure_ascii=False),
        "user": {"login": author},
        "state": state,
        "labels": [{"name": label}],
    }


def config(**changes):
    data = {
        "schema": gb.CONFIG_SCHEMA,
        "enabled": True,
        "repository": "OWNER/aorus-ecosystem",
        "allowed_authors": ["owner"],
        "request_label": "aiye-hub-request",
        "enabled_modes": ["audit"],
        "repo_aliases": {},
        "code_approvals": {},
    }
    data.update(changes)
    return data


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        ex.root_init(self.root)
        self.client = FakeClient([issue()])
        self.bridge = gb.Bridge(config=config(), root=self.root, client=self.client)
        self.daemon_patch = patch.object(ex, "start_daemon", return_value=555)
        self.start_daemon = self.daemon_patch.start()
        self.addCleanup(self.daemon_patch.stop)

    def test_once_accept_and_terminal_receipt_never_publish_prompt_logs(self):
        out = self.bridge.tick()
        self.assertEqual(out["accepted"], 1)
        self.assertEqual(out["active"], 1)
        jid = gb.deterministic_job_id("OWNER/aorus-ecosystem", 41)
        folder = ex.job_dir(self.root, jid)
        self.assertTrue((folder / "spec.json").exists())
        spec = ex.json_read(folder / "spec.json")
        self.assertEqual(spec["external_request_sha256"], gb.sha256(self.client.issues[0]["body"]))
        self.assertEqual(spec["external_transport"], "GITHUB_ISSUE")
        self.assertEqual(self.start_daemon.call_count, 1)
        self.assertIn("RUN_ACCEPTED", self.client.posted[41][0]["body"])
        ex.json_write(folder / "status.json", {"job_id": jid, "state": "SUCCEEDED"})
        ex.json_write(folder / "receipt.json", {
            "state": "SUCCEEDED", "stdout": "highly-sensitive-local-path",
            "reason": "UNSAFE EXTERNAL VALUE",
        })
        self.assertEqual(self.bridge.tick()["terminal"], 1)
        comments = self.client.posted[41]
        self.assertEqual(len(comments), 2)
        self.assertIn("Semantic acceptance: **NOT ESTABLISHED**", comments[1]["body"])
        self.assertNotIn("highly-sensitive", comments[1]["body"])
        self.assertNotIn("UNSAFE", comments[1]["body"])
        self.assertEqual(len(self.client.posted[41]), 2)
        self.bridge.tick()
        self.assertEqual(len(self.client.posted[41]), 2)

    def test_duplicate_issue_and_edit_do_not_spawn_second_job(self):
        self.bridge.tick()
        old_id = gb.deterministic_job_id(config()["repository"], 41)
        altered = issue(request(request_id="rq-changed-0002", prompt="CHANGED"))
        self.client.issues = [altered]
        with patch.object(ex, "submit", side_effect=AssertionError("second submission!")):
            self.bridge.tick()
        self.assertTrue(ex.job_dir(self.root, old_id).exists())

    def test_resume_after_crash_after_submit_before_journal(self):
        i = self.client.issues[0]
        spec, _, digest = gb.decode_request(i, config())
        jid = gb.deterministic_job_id(config()["repository"], i["number"])
        ex.submit(self.root, spec, external_job_id=jid, external_request_sha256=digest)
        with patch.object(ex, "submit", side_effect=AssertionError("resubmission!")):
            self.assertEqual(self.bridge.tick()["accepted"], 1)
        self.assertIn("RUN_ACCEPTED", self.client.posted[41][0]["body"])

    def test_conflicting_existing_deterministic_job_is_blocked(self):
        jid = gb.deterministic_job_id(config()["repository"], 41)
        folder = ex.job_dir(self.root, jid)
        folder.mkdir(parents=True)
        ex.json_write(folder / "spec.json", {"external_request_sha256": "0" * 64})
        with self.assertRaisesRegex(gb.BridgeBlocked, "EXISTING_JOB_DIGEST_CONFLICT"):
            self.bridge.tick()

    def test_partial_existing_job_fails_closed_and_never_deletes(self):
        jid = gb.deterministic_job_id(config()["repository"], 41)
        ex.job_dir(self.root, jid).mkdir(parents=True)
        with self.assertRaisesRegex(gb.BridgeBlocked, "INCOMPLETE_EXISTING_JOB"):
            self.bridge.tick()
        self.assertTrue(ex.job_dir(self.root, jid).exists())

    def test_post_failure_retry_uses_remote_event_marker(self):
        self.client.fail_once = True
        with self.assertRaises(gb.BridgeBlocked):
            self.bridge.tick()
        path = self.bridge.record_path(41)
        self.assertTrue(path.exists())   # local state survived failed remote POST
        self.bridge.tick()
        self.assertEqual(len(self.client.posted[41]), 1)
        self.assertEqual(self.start_daemon.call_count, 1)

    def test_remote_post_success_before_local_ack_not_duplicated(self):
        self.bridge.tick()
        rec = ex.json_read(self.bridge.record_path(41))
        rec.pop("last_published")
        ex.json_write(self.bridge.record_path(41), rec)
        self.bridge.tick()
        self.assertEqual(len(self.client.posted[41]), 1)

    def test_unauthorized_issue_is_a_block_with_no_job_and_no_prompt_echo(self):
        self.client.issues = [issue(request(prompt="DO_NOT_ECHO_ME"), author="other")]
        out = self.bridge.tick()
        self.assertGreaterEqual(out["blocked"], 1)
        self.assertEqual(list((self.root / "jobs").iterdir()), [])
        comment = self.client.posted[41][0]["body"]
        self.assertIn("UNAUTHORIZED_AUTHOR", comment)
        self.assertNotIn("DO_NOT_ECHO_ME", comment)

    def test_code_requires_local_digest_approval_even_from_repo_owner(self):
        req = request(mode="code", kind="code", repo_key="aorus", acceptance_criteria=[
            {"id": "A-01", "required_output_fragments": ["verified"]}
        ])
        candidate = issue(req)
        cfg = config(enabled_modes=["audit", "code"], repo_aliases={"aorus": r"C:\projects\aorus-ecosystem"})
        with self.assertRaisesRegex(gb.BridgeBlocked, "CODE_NOT_LOCALLY_APPROVED"):
            gb.decode_request(candidate, cfg)
        cfg["code_approvals"] = {"41": gb.sha256(candidate["body"])}
        spec, _, _ = gb.decode_request(candidate, cfg)
        self.assertTrue(spec["allow_edits"])
        self.assertEqual(spec["mode"], "code")
        candidate["body"] += " "
        with self.assertRaisesRegex(gb.BridgeBlocked, "REQUEST_JSON_INVALID|CODE_NOT_LOCALLY_APPROVED"):
            gb.decode_request(candidate, cfg)

    def test_unknown_keys_escalation_and_explicit_shell_fields_rejected(self):
        for bad in (
            {"allow_edits": True}, {"sensitive": True},
            {"command": "Remove-Item C:\\projects -Recurse"}, {"after": "jx-deadbeef0001"},
        ):
            i = issue(request(**bad))
            with self.subTest(bad=bad), self.assertRaisesRegex(gb.BridgeBlocked, "REQUEST_KEYS_INVALID"):
                gb.decode_request(i, config())

    def test_forged_label_and_closed_issue_rejected(self):
        for fake in (issue(label="anything"), issue(state="closed")):
            with self.assertRaisesRegex(gb.BridgeBlocked, "ISSUE_NOT_ELIGIBLE"):
                gb.decode_request(fake, config())

    def test_dry_run_never_submits_posts_or_writes(self):
        bridge = gb.Bridge(config=config(), root=self.root, client=self.client, dry_run=True)
        with patch.object(ex, "submit", side_effect=AssertionError("submit")):
            self.assertEqual(bridge.tick(), {"dry_run": 1, "would_accept": 1})
        self.assertFalse(bridge.record_path(41).exists())
        self.assertFalse(self.client.posted)

    def test_corrupt_journal_refuses_instead_of_resetting_state(self):
        self.bridge.record_path(41).parent.mkdir(parents=True)
        self.bridge.record_path(41).write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(gb.BridgeBlocked, "LOCAL_JOURNAL_CORRUPT"):
            self.bridge.tick()

    def test_single_consumer_lock_rejects_concurrent_acquisition(self):
        with gb.exclusive_bridge_lock(self.bridge.lock_file):
            with self.assertRaisesRegex(gb.BridgeBlocked, "ANOTHER_CONSUMER_RUNNING"):
                with gb.exclusive_bridge_lock(self.bridge.lock_file):
                    pass

    def test_deterministic_id_is_issue_bound(self):
        self.assertEqual(gb.deterministic_job_id("OWNER/aorus-ecosystem", 41),
                         gb.deterministic_job_id("owner/aorus-ecosystem", 41))
        self.assertNotEqual(gb.deterministic_job_id("OWNER/aorus-ecosystem", 41),
                            gb.deterministic_job_id("OWNER/aorus-ecosystem", 42))

    def test_intake_backpressure_defers_excess_without_starting_extra_workers(self):
        self.client.issues = [
            issue(request(request_id=f"rq-bounded-{n:04d}"), number=n)
            for n in (41, 42, 43, 44)
        ]
        self.bridge.config["max_new_per_cycle"] = 2
        self.bridge.config["max_pending_jobs"] = 3
        first = self.bridge.tick()
        self.assertEqual(first["accepted"], 2)
        self.assertEqual(first["deferred"], 2)
        self.assertFalse(ex.job_dir(self.root, gb.deterministic_job_id(
            config()["repository"], 44)).exists())
        second = self.bridge.tick()
        self.assertEqual(second["accepted"], 1)
        self.assertEqual(second["deferred"], 1)
        third = self.bridge.tick()
        self.assertEqual(third["accepted"], 0)
        self.assertEqual(third["deferred"], 1)

    def test_gh_transport_posts_json_over_stdin_not_in_process_argv(self):
        with patch.object(gb.shutil, "which", return_value="gh"), patch.object(
            gb.subprocess, "run", return_value=Mock(returncode=0, stdout='{"id":1}')
        ) as run:
            client = gb.GitHubCli("OWNER/aorus-ecosystem")
            client.comment(41, "private body content")
        args = run.call_args
        self.assertNotIn("private body content", " ".join(args.args[0]))
        self.assertIn("private body content", args.kwargs["input"])
        self.assertEqual(args.args[0][0], "gh")
        self.assertNotIn("shell", args.kwargs)

    def test_config_refuses_unauthenticated_or_invalid_values(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(config(allowed_authors=[])), encoding="utf-8")
        with self.assertRaisesRegex(gb.BridgeBlocked, "CONFIG_AUTHORS_INVALID"):
            gb.load_config(path)
        path.write_text(json.dumps(config(code_approvals={"41": "not-a-digest"})), encoding="utf-8")
        with self.assertRaisesRegex(gb.BridgeBlocked, "CONFIG_APPROVALS_INVALID"):
            gb.load_config(path)

    def test_remote_event_body_never_interpolates_freeform_reason(self):
        rec = {"issue_number": 41, "request_id": "rq-safe-test-0001",
               "fingerprint": "1" * 64, "job_id": "jx-000000000001"}
        s = gb.event_body(rec, "RUN_FAILED", terminal={"state": "FAILED",
              "reason": "shh a secret", "stdout": "secret"})
        self.assertNotIn("secret", s)
        self.assertNotIn("shh", s)


if __name__ == "__main__":
    unittest.main()
