"""Offline contract tests for the hub's web-order defer queue."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import importlib
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor
import web_order


TASK = {"ticket": "HUB-WEB-ORACLE-001", "role": "analyze", "kind": "reasoning",
        "title": "small analysis", "purpose": "small analysis", "prompt": "Explain the result.",
        "instructions": "Explain the result.", "result_format": "doc", "client": "CHATGPT",
        "agent": "auto", "mode": "audit", "allow_edits": False}


class WebOrderDeferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_policy(self, **changes):
        p = dict(web_order.DEFAULT_POLICY); p.update(changes)
        (self.root / "web-orders").mkdir(parents=True, exist_ok=True)
        (self.root / "web-orders" / "defer_policy.json").write_text(json.dumps(p), encoding="utf-8")

    def test_policy_off_and_explicit_qualification_gates(self):
        self.assertFalse(web_order.defer_decision(self.root, TASK)[0])
        self.assertTrue(web_order.defer_decision(self.root, TASK, defer_ok=True)[0])
        for change in ({"role": "implement"}, {"prompt": "x" * 9000}, {"tests_needed": True}):
            self.assertFalse(web_order.defer_decision(self.root, {**TASK, **change}, defer_ok=True)[0])

    def test_manual_defer_and_started_refusal(self):
        (self.root / "jobs").mkdir()
        jid = "jx-000000000001"; folder = self.root / "jobs" / jid; folder.mkdir()
        spec = {**TASK, "job_id": jid}
        (folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        (folder / "prompt.txt").write_text(TASK["prompt"], encoding="utf-8")
        (folder / "status.json").write_text(json.dumps({"job_id": jid, "state": "QUEUED"}), encoding="utf-8")
        rec = executor.defer_queued_job(self.root, jid)
        self.assertEqual(rec["status"], "DELIVERED")
        self.assertEqual(executor.job_status(self.root, jid)["state"], "CANCELLED")
        jid2 = "jx-000000000002"; folder2 = self.root / "jobs" / jid2; folder2.mkdir()
        (folder2 / "spec.json").write_text(json.dumps({**spec, "job_id": jid2}), encoding="utf-8")
        (folder2 / "prompt.txt").write_text(TASK["prompt"] + " other", encoding="utf-8")
        (folder2 / "status.json").write_text(json.dumps({"job_id": jid2, "state": "RUNNING", "started_at": web_order.utc()}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "has not started"):
            executor.defer_queued_job(self.root, jid2)

    def test_heartbeat_expiry_once_late_submit_and_stats(self):
        rec = web_order.from_job(self.root, TASK, "jx-000000000003")
        beat = web_order.progress(self.root, rec["order_id"], "working", 2, chat_model_setting="6")
        self.assertEqual(beat["progress"]["tool_calls_so_far"], 2)
        beat["last_seen_utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        web_order._write(web_order._path(self.root, rec["order_id"]), beat)
        made = []
        expired = web_order.sweep_expired(self.root, lambda raw: made.append(raw) or "jx-000000000004")
        self.assertEqual(len(expired), 1)
        self.assertEqual(web_order.sweep_expired(self.root, lambda raw: "jx-000000000005"), [])
        late = web_order.submit(self.root, rec["order_id"], "", "https://example.invalid/result", "done", [],
                                chat_model_setting="6", effort="high", tool_calls_total=4)
        self.assertTrue(late["late"])
        self.assertTrue((self.root / "jobs" / late["completion_job_id"] / "receipt.json").exists())
        row = web_order.stats(self.root, "setting")[0]
        self.assertEqual(row["late"], 1); self.assertEqual(row["expired"], 1)

    def test_expiry_whose_requeue_is_refused_still_expires_and_is_not_retried(self):
        """5 real orders sat DELIVERED for good: the requeue was refused (ref_sha mismatch), the error was swallowed, and the supervisor retried
        every 30 s forever in its dispatch thread."""
        rec = web_order.from_job(self.root, TASK, "jx-000000000003")
        beat = web_order.progress(self.root, rec["order_id"], "working", 1, chat_model_setting="6")
        beat["last_seen_utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        web_order._write(web_order._path(self.root, rec["order_id"]), beat)

        def refuse(raw):
            raise ValueError("ecology preflight BLOCKED: ref_sha mismatch")

        expired = web_order.sweep_expired(self.root, refuse)
        self.assertEqual(len(expired), 1)
        self.assertEqual(web_order._read(web_order._path(self.root, rec["order_id"]))["status"], "EXPIRED")
        self.assertIn("ref_sha mismatch", web_order._read(web_order._path(self.root, rec["order_id"]))["requeue_skipped"])
        self.assertEqual(web_order.sweep_expired(self.root, lambda raw: self.fail("must not be retried")), [])

    def _expired_order(self, task):
        rec = web_order.from_job(self.root, task, "jx-000000000020")
        beat = web_order.get(self.root, rec["order_id"])
        beat["last_seen_utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        web_order._write(web_order._path(self.root, rec["order_id"]), beat)
        return rec["order_id"]

    def test_requeue_keeps_the_callers_agent_and_model_first(self):
        """An empty model made a review fail REVIEW_MODEL_TOO_WEAK (WO-20261123-005): the caller's own choice goes first."""
        oid = self._expired_order({**TASK, "agent": "codex", "model": "gpt-6-sol", "role": "review"})
        seen = []
        web_order.sweep_expired(self.root, lambda raw: seen.append((raw["agent"], raw["model"])) or "jx-000000000021")
        self.assertEqual(seen, [("codex", "gpt-6-sol")])
        self.assertEqual(web_order._read(web_order._path(self.root, oid))["requeued_job_id"], "jx-000000000021")

    def test_requeue_falls_back_to_router_when_the_original_choice_is_refused(self):
        oid = self._expired_order({**TASK, "agent": "codex", "model": "gpt-6-sol"})
        seen = []

        def requeue(raw):
            seen.append((raw["agent"], raw["model"]))
            if raw["agent"] == "codex":
                raise ValueError("REVIEW_MODEL_TOO_WEAK")
            return "jx-000000000022"
        web_order.sweep_expired(self.root, requeue)
        self.assertEqual(seen, [("codex", "gpt-6-sol"), ("auto", "")])
        rec = web_order._read(web_order._path(self.root, oid))
        self.assertEqual(rec["requeued_job_id"], "jx-000000000022")
        self.assertIn("REVIEW_MODEL_TOO_WEAK", rec["requeue_first_attempt_refused"])

    def test_requeue_repins_a_branch_that_moved_while_the_order_waited(self):
        """4 of 5 PROJECTD orders: 'ref_sha mismatch' because the branch advanced after the chat pinned it."""
        import subprocess
        repo = self.root / "repo"; repo.mkdir()
        def git(*a):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *a], capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q", "-b", "feat")
        (repo / "a").write_text("1"); git("add", "."); git("commit", "-q", "-m", "one"); old = git("rev-parse", "HEAD")
        (repo / "a").write_text("2"); git("commit", "-q", "-am", "two"); tip = git("rev-parse", "HEAD")
        oid = self._expired_order({**TASK, "repo": str(repo), "ref": "feat", "ref_sha": old})
        seen = []
        web_order.sweep_expired(self.root, lambda raw: seen.append(raw) or "jx-000000000023")
        self.assertEqual(seen[0]["ref_sha"], tip)
        self.assertIn("moved from", seen[0]["prompt"])
        self.assertEqual(web_order._read(web_order._path(self.root, oid))["requeue_repinned"], {"from": old, "to": tip})

    def test_requeue_with_unchanged_branch_keeps_the_pin_and_the_prompt(self):
        import subprocess
        repo = self.root / "repo"; repo.mkdir()
        def git(*a):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *a], capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q", "-b", "feat"); (repo / "a").write_text("1"); git("add", "."); git("commit", "-q", "-m", "one"); tip = git("rev-parse", "HEAD")
        self._expired_order({**TASK, "repo": str(repo), "ref": "feat", "ref_sha": tip})
        seen = []
        web_order.sweep_expired(self.root, lambda raw: seen.append(raw) or "jx-000000000024")
        self.assertEqual(seen[0]["ref_sha"], tip)
        self.assertEqual(seen[0]["prompt"], TASK["prompt"])

    def test_prefer_queue_refuses_explicit_defer(self):
        ok, reason = web_order.defer_decision(self.root, TASK, defer_ok=True, prefer_queue=True)
        self.assertFalse(ok); self.assertIn("preferred queue", reason)

    def test_expiry_without_original_task_skips_requeue(self):
        rec = web_order.create(self.root, {
            "ticket": TASK["ticket"], "role": TASK["role"], "title": TASK["title"],
            "instructions": TASK["prompt"], "result_format": "doc",
        })
        web_order.ready(self.root, rec["order_id"])
        delivered = web_order.get(self.root, rec["order_id"])
        delivered["last_seen_utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        web_order._write(web_order._path(self.root, rec["order_id"]), delivered)

        expired = web_order.sweep_expired(
            self.root, lambda raw: self.fail("manual order must not be requeued"))

        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["status"], "EXPIRED")
        self.assertEqual(expired[0]["requeue_skipped"],
                         "no original_task (order was created directly)")
        self.assertNotIn("requeued_job_id", expired[0])

    def test_defer_create_failure_leaves_job_queued(self):
        web_order.from_job(self.root, TASK, "jx-000000000010")
        jobs = self.root / "jobs"
        jobs.mkdir()
        jid = "jx-000000000011"
        folder = jobs / jid
        folder.mkdir()
        (folder / "spec.json").write_text(json.dumps({**TASK, "job_id": jid}), encoding="utf-8")
        (folder / "prompt.txt").write_text(TASK["prompt"], encoding="utf-8")
        (folder / "status.json").write_text(
            json.dumps({"job_id": jid, "state": "QUEUED"}), encoding="utf-8")

        with self.assertRaisesRegex(web_order.WebOrderError, "DUPLICATE_ORDER"):
            executor.defer_queued_job(self.root, jid)

        self.assertEqual(executor.job_status(self.root, jid)["state"], "QUEUED")

    def test_heartbeat_calibration_survives_bare_submit(self):
        rec = web_order.from_job(self.root, TASK, "jx-000000000003")
        web_order.progress(self.root, rec["order_id"], "working", 12,
                           chat_model_setting="Astra", effort="pro",
                           started_at="2026-10-23T18:00:00+00:00",
                           chat_url="https://chat.example.invalid/session")

        submitted = web_order.submit(self.root, rec["order_id"], "", "", "done", [])

        self.assertEqual(submitted["chat_model_setting"], "Astra")
        self.assertEqual(submitted["effort"], "pro")
        self.assertEqual(submitted["started_at"], "2026-10-23T18:00:00+00:00")
        self.assertEqual(submitted["chat_url"], "https://chat.example.invalid/session")
        self.assertEqual(submitted["tool_calls_total"], 12)
        self.assertEqual(submitted["receipt"]["tool_calls_total"], 12)

    def test_defer_ok_does_not_change_stdio_client(self):
        class FakeMCPServer:
            def __init__(self, *args, **kwargs):
                pass

            def tool(self, **kwargs):
                return lambda func: func

        mcp_module = types.ModuleType("mcp")
        server_module = types.ModuleType("mcp.server")
        mcpserver_module = types.ModuleType("mcp.server.mcpserver")
        types_module = types.ModuleType("mcp.types")
        mcp_module.__path__ = []
        server_module.__path__ = []
        mcpserver_module.MCPServer = FakeMCPServer
        mcp_module.server = server_module
        server_module.mcpserver = mcpserver_module
        types_module.ToolAnnotations = lambda **kwargs: kwargs
        mcp_module.types = types_module
        captured = {}

        def refuse_after_capture(root, spec):
            captured.update(spec)
            raise ValueError("stop after capture")

        modules = {"mcp": mcp_module, "mcp.server": server_module,
                   "mcp.server.mcpserver": mcpserver_module, "mcp.types": types_module}
        with mock.patch.dict(sys.modules, modules), mock.patch.object(executor, "submit", refuse_after_capture):
            sys.modules.pop("mcp_server", None)
            server = importlib.import_module("mcp_server")
            result = server.executor_submit(TASK["prompt"], ticket=TASK["ticket"],
                                            role=TASK["role"], defer_ok=True)

        self.assertFalse(result["ok"])
        self.assertEqual(captured["client"], "HESTIA")

        saved = {"agent": "auto", "model": "", "model_tier": None,
                 "role": TASK["role"], "ticket": TASK["ticket"]}
        with (mock.patch.object(executor, "submit", return_value="jx-000000000025"),
              mock.patch.object(executor, "maybe_defer", side_effect=ValueError("duplicate order")),
              mock.patch.object(executor, "json_read", return_value=saved),
              mock.patch.object(executor, "job_dir", return_value=self.root / "jobs" / "jx-000000000025"),
              mock.patch.object(executor, "start_daemon", return_value=123),
              mock.patch.object(server, "_jobs", return_value=[])):
            queued = server.executor_submit(TASK["prompt"], ticket=TASK["ticket"],
                                            role=TASK["role"], defer_ok=True)
        self.assertTrue(queued["ok"])
        self.assertEqual(queued["state"], "QUEUED")
        sys.modules.pop("mcp_server", None)

    def test_empty_queue_eta_excludes_triggering_job(self):
        folder = self.root / "jobs" / "jx-000000000030"
        folder.mkdir(parents=True)
        (folder / "status.json").write_text(
            json.dumps({"job_id": folder.name, "state": "QUEUED"}), encoding="utf-8")

        self.assertEqual(web_order.queue_eta_s(self.root, exclude_job_id=folder.name), 0)
        self.write_policy(enabled=True)
        eligible, reason = web_order.defer_decision(
            self.root, TASK, exclude_job_id=folder.name)
        self.assertFalse(eligible)
        self.assertIn("queue ETA 0s", reason)

    def test_expiry_sweep_is_throttled_to_thirty_seconds(self):
        with mock.patch.object(web_order, "sweep_expired", return_value=[]) as sweep:
            stamp = executor.sweep_web_orders_if_due(
                self.root, lambda raw: None, float("-inf"), now=100.0)
            self.assertEqual(stamp, 100.0)
            self.assertEqual(executor.sweep_web_orders_if_due(
                self.root, lambda raw: None, stamp, now=129.9), stamp)
            self.assertEqual(executor.sweep_web_orders_if_due(
                self.root, lambda raw: None, stamp, now=130.0), 130.0)
        self.assertEqual(sweep.call_count, 2)

    def test_expiry_requeue_drops_owner_approval(self):
        task = {**TASK, "owner_approved": "approved for original job"}
        rec = web_order.from_job(self.root, task, "jx-000000000040")
        rec["last_seen_utc"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        web_order._write(web_order._path(self.root, rec["order_id"]), rec)
        submitted = []

        expired = web_order.sweep_expired(
            self.root, lambda raw: submitted.append(raw) or "jx-000000000041")

        self.assertEqual(len(expired), 1)
        self.assertEqual(len(submitted), 1)
        self.assertNotIn("owner_approved", submitted[0])
        self.assertTrue(submitted[0]["_hub_coding_child"])

    def test_mcp_get_can_read_submitted_order_without_redelivery(self):
        class FakeMCPServer:
            def __init__(self, *args, **kwargs):
                pass

            def tool(self, **kwargs):
                return lambda func: func

        mcp_module = types.ModuleType("mcp")
        server_module = types.ModuleType("mcp.server")
        mcpserver_module = types.ModuleType("mcp.server.mcpserver")
        types_module = types.ModuleType("mcp.types")
        mcp_module.__path__ = []
        server_module.__path__ = []
        mcpserver_module.MCPServer = FakeMCPServer
        mcp_module.server = server_module
        server_module.mcpserver = mcpserver_module
        types_module.ToolAnnotations = lambda **kwargs: kwargs
        mcp_module.types = types_module
        modules = {"mcp": mcp_module, "mcp.server": server_module,
                   "mcp.server.mcpserver": mcpserver_module, "mcp.types": types_module}
        with mock.patch.dict(sys.modules, modules):
            sys.modules.pop("mcp_server", None)
            server = importlib.import_module("mcp_server")
            rec = web_order.create(self.root, {
                "ticket": TASK["ticket"], "role": TASK["role"], "title": TASK["title"],
                "instructions": TASK["prompt"] + " submitted read", "result_format": "doc",
            })
            web_order.ready(self.root, rec["order_id"])
            web_order.get(self.root, rec["order_id"])
            web_order.submit(self.root, rec["order_id"], "", "", "done", [])
            with mock.patch.object(server, "ROOT", self.root):
                result = server.executor_web_order_get(rec["order_id"], deliver=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["order"]["status"], "SUBMITTED")
        sys.modules.pop("mcp_server", None)


if __name__ == "__main__":
    unittest.main()
