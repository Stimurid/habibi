"""Docs contract for the bug-report section of CALLER_PROTOCOL.md (SW-HUB-009).

That section is the only place where a client learns how to file a bug report, what the
hub fills in and who works it. It must stay in step with the code: the field names it
names must be the ones bugreports.py really writes, the shapes it promises must be the
shapes the code returns, and the doctor it points at must really be an owner CLI
command (no MCP tool may start it).
"""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import bugreports as b  # noqa: E402

PROTOCOL = HERE / "CALLER_PROTOCOL.md"
SECTION_HEAD = "## Bug reports about the hub itself"


def _section() -> str:
    text = PROTOCOL.read_text(encoding="utf-8")
    return text[text.index(SECTION_HEAD):]


class CallerProtocolBugReports(unittest.TestCase):
    def setUp(self):
        self.doc = _section()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_section_names_both_tools(self):
        self.assertIn("executor_report_bug", self.doc)
        self.assertIn("executor_bug_status", self.doc)

    def test_hub_filled_fields_are_the_ones_the_code_writes(self):
        bug = b.report_bug(self.root, kind="hang", title="job stuck", body="it hangs",
                           call_id="hx-ec4afb4d13", job_id="jx-abc123", ticket="HUB-X-1",
                           last_seen_at="2026-12-18T10:00:00+03:00", severity="high",
                           requested_action="look at the queue", caller={"client": "TEST"},
                           snapshot_fn=lambda: {"now": "x", "running": 1},
                           call_log_fn=lambda cid: {"ok": True, "calls": []}, version="abc1234")
        for field in bug:
            self.assertIn("`" + field + "`", self.doc, field)
        for field in ("context.call_log", "context.job"):
            self.assertIn(field, self.doc)

    def test_documented_shapes_are_the_real_ones(self):
        out = b.intake(self.root, kind="hang", title="job stuck", body="it hangs",
                       snapshot_fn=lambda: {"now": "x"}, version="abc1234")
        self.assertEqual(set(out), {"ok", "id", "viewer_url", "status", "context_attached"})
        self.assertEqual(set(b.status(self.root, out["id"])), {"ok", "id", "status", "viewer_url"})

    def test_kinds_severities_and_statuses_match_the_code(self):
        for value in b.BUG_KINDS:
            self.assertIn(value, self.doc, value)
        for value in b.SEVERITIES:
            self.assertIn(value, self.doc, value)
        for value in b.STATUSES:
            self.assertIn(value, self.doc, value)

    def test_doctor_is_the_owner_cli_only(self):
        self.assertIn("aiye-exec doctor review <bug_id>", self.doc)
        self.assertIn("doctor review <bug_id>", (HERE / "executor.py").read_text(encoding="utf-8"))
        self.assertNotIn("def executor_doctor", (HERE / "mcp_server.py").read_text(encoding="utf-8"))

    def test_status_is_readable_through_the_remote_facade(self):
        self.assertIn("executor_bug_status", (HERE / "mcp_remote.py").read_text(encoding="utf-8"))

    def test_every_linked_module_exists(self):
        for token in self.doc.split():
            path = token.strip("`(),.;")
            if path.startswith("services/aiye-local-executor/") and path.endswith(".py"):
                self.assertTrue((HERE.parent.parent / path).exists(), path)


if __name__ == "__main__":
    unittest.main()
