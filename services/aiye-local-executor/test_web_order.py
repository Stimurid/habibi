"""Offline contract tests for the hub's web-order facade."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import web_order
import executor
import dupgate


def sample(**overrides):
    value = {
        "ticket": "HUB-WEB-ORACLE-001",
        "role": "implement",
        "title": "Trivial result",
        "instructions": "Create a trivial result and return evidence through the Hub.",
        "result_format": "diff",
        "repo": "C:/projects/example",
        "ref": "main",
        "stop_conditions": ["Stop if the repository is unavailable."],
    }
    value.update(overrides)
    return value


class WebOrderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            executor.main(["--root", str(self.root), "web-order", *args])
        return json.loads(stdout.getvalue())

    def test_state_machine_get_is_idempotent_and_submit_writes_receipt(self):
        created = web_order.create(self.root, sample())
        self.assertEqual(created["status"], "DRAFT")
        ready = web_order.ready(self.root, created["order_id"])
        self.assertEqual(ready["status"], "READY")
        first = web_order.get(self.root, created["order_id"])
        second = web_order.get(self.root, created["order_id"])
        self.assertEqual(first["status"], "DELIVERED")
        self.assertEqual(first["delivered_utc"], second["delivered_utc"])
        submitted = web_order.submit(self.root, created["order_id"],
                                     created["deliver_to"]["git_branch"], "", "done", ["unittest"])
        self.assertEqual(submitted["status"], "SUBMITTED")
        self.assertEqual(submitted["receipt"]["caller"], "CHATGPT")
        self.assertEqual(len(submitted["receipt"]["prompt_sha256"]), 64)
        self.assertEqual(submitted["submitted"]["claimed_tests"], ["unittest"])

    def test_refuses_illegal_transitions(self):
        rec = web_order.create(self.root, sample())
        with self.assertRaisesRegex(web_order.WebOrderError, "DELIVERED"):
            web_order.submit(self.root, rec["order_id"], rec["deliver_to"]["git_branch"], "", "x", [])
        with self.assertRaisesRegex(web_order.WebOrderError, "READY or DELIVERED"):
            web_order.get(self.root, rec["order_id"])
        web_order.ready(self.root, rec["order_id"])
        with self.assertRaisesRegex(web_order.WebOrderError, "DRAFT"):
            web_order.ready(self.root, rec["order_id"])

    def test_ticket_required(self):
        with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
            web_order.create(self.root, sample(ticket=""))

    def test_next_cli_is_only_json_and_empty_shape(self):
        self.assertEqual(self.cli("next", "--json"), {"order": None})
        rec = web_order.create(self.root, sample())
        web_order.ready(self.root, rec["order_id"])
        body = self.cli("next", "--json")
        self.assertEqual(body["order"]["order_id"], rec["order_id"])
        self.assertEqual(body["order"]["status"], "READY")

    def test_next_cli_error_keeps_stable_json_shape(self):
        with mock.patch.object(web_order, "next_ready", side_effect=OSError("broken store")):
            body = self.cli("next", "--json")
        self.assertIsNone(body["order"])
        self.assertIn("OSError: broken store", body["error"])

    def test_brief_requires_heartbeat_before_policy_deadline(self):
        store = self.root / "web-orders"
        store.mkdir()
        (store / "defer_policy.json").write_text(
            json.dumps({"expire_after_s": 42}), encoding="utf-8")
        rec = web_order.create(self.root, sample())
        text = web_order.brief(rec)
        self.assertIn("executor_web_order_progress", text)
        self.assertIn("before 42s of silence", text)

    def test_caller_protocol_names_runtime_policy_and_hydra_console_contract(self):
        protocol = (HERE / "CALLER_PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn(r"C:\AI\llm\aiye-executor\web-orders\defer_policy.json", protocol)
        self.assertIn("`expire_after_s=1500`", protocol)
        self.assertIn("HYDRA native host", protocol)
        self.assertIn("`CREATE_NO_WINDOW`", protocol)

    def test_cli_create_ready_get_submit_list_verify_end_to_end(self):
        made = self.cli("create", "--ticket", "HUB-WEB-ORACLE-002", "--role", "analyze",
                        "--title", "CLI smoke", "--instructions", "Deliver a small Drive document.",
                        "--result-format", "doc")
        order_id = made["order_id"]
        self.assertEqual(made["status"], "DRAFT")
        self.assertEqual(self.cli("ready", order_id)["status"], "READY")
        pulled = self.cli("get", order_id)
        self.assertEqual(pulled["order"]["status"], "DELIVERED")
        self.assertIn("executor_web_order_submit", pulled["brief"])
        submitted = self.cli("submit", order_id, "--drive-url", "https://drive.example/cli-result",
                             "--summary", "CLI result", "--claimed-test", "manual review")
        self.assertEqual(submitted["order"]["status"], "SUBMITTED")
        listed = self.cli("list", "--status", "SUBMITTED")
        self.assertEqual([order_id], [x["order_id"] for x in listed["orders"]])
        checked = self.cli("verify", order_id)
        self.assertEqual(checked["verification"]["verdict"], "NEEDS_HUMAN")

    def test_ingest_and_doc_verification_needs_human(self):
        rec = web_order.create(self.root, sample(result_format="doc", repo=None))
        web_order.ready(self.root, rec["order_id"])
        web_order.get(self.root, rec["order_id"])
        result = self.root / "RESULT.json"
        result.write_text(json.dumps({"branch": "", "drive_url": "https://drive.example/result",
                                      "summary": "document delivered", "claimed_tests": []}), encoding="utf-8")
        submitted = web_order.ingest(self.root, rec["order_id"], result)
        self.assertEqual(submitted["receipt"]["caller"], "CHATGPT_DRIVE_INGEST")
        checked = web_order.verify(self.root, rec["order_id"])
        self.assertEqual(checked["status"], "SUBMITTED")
        self.assertEqual(checked["verification"]["verdict"], "NEEDS_HUMAN")

    def test_synthetic_completion_is_not_a_duplicate_candidate(self):
        rec = web_order.create(self.root, sample(result_format="doc"))
        web_order.ready(self.root, rec["order_id"])
        web_order.get(self.root, rec["order_id"])
        done = web_order.submit(self.root, rec["order_id"], "", "", "done", [])
        folder = self.root / "jobs" / done["completion_job_id"]
        spec = json.loads((folder / "spec.json").read_text(encoding="utf-8"))
        self.assertTrue(spec["synthetic_web_order_completion"])

        def read_json(path):
            try:
                return json.loads(Path(path).read_text(encoding="utf-8"))
            except OSError:
                return {}

        candidate = {"client": "HESTIA", "repo": rec["repo"], "ticket": rec["ticket"],
                     "role": rec["role"], "created_at": web_order.utc()}
        self.assertIsNone(dupgate.find_duplicate(
            self.root, candidate, rec["instructions"], read_json))

    def test_duplicate_active_order_is_refused(self):
        web_order.create(self.root, sample())
        with self.assertRaisesRegex(web_order.WebOrderError, "DUPLICATE_ORDER"):
            web_order.create(self.root, sample())

    def test_diff_verification_fetches_local_origin_and_runs_test(self):
        source = self.root / "source"
        source.mkdir()
        def git(*args, cwd=source):
            return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                                  encoding="utf-8", check=True)
        git("init")
        git("config", "user.email", "web-order-test@example.invalid")
        git("config", "user.name", "Web Order Test")
        (source / "result.txt").write_text("ok\n", encoding="utf-8")
        git("add", "result.txt")
        git("commit", "-m", "base")

        rec = web_order.create(self.root, sample(repo=str(source), test_cmd=["cmd", "/c", "exit", "0"]))
        branch = rec["deliver_to"]["git_branch"]
        git("branch", branch)
        origin = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", str(source), str(origin)], capture_output=True,
                       text=True, encoding="utf-8", check=True)
        git("remote", "add", "origin", str(origin))
        # clone --bare copied every local branch, so verification only fetches; it never pushes.
        web_order.ready(self.root, rec["order_id"])
        web_order.get(self.root, rec["order_id"])
        web_order.submit(self.root, rec["order_id"], branch, "", "local branch ready", ["cmd exit 0"])
        checked = web_order.verify(self.root, rec["order_id"])
        self.assertEqual(checked["status"], "VERIFIED")
        self.assertEqual(checked["verification"]["verdict"], "VERIFIED")
        self.assertTrue(Path(checked["verification"]["report_ref"]).is_file())


if __name__ == "__main__":
    unittest.main()
