"""Mandatory ticket (owner 2026-10-13)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
from unittest import mock

import ticket_gate
from test_executor import ExecBase


class TicketGateTests(ExecBase):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"AIYE_TICKET_REQUIRED": "1", "AIYE_EXEC_JOB_ID": ""})
        p.start()
        self.addCleanup(p.stop)

    def test_explicit_wins(self):
        self.assertEqual(ticket_gate.find("HUB-X-01", "see ABC-123"), "HUB-X-01")

    def test_inferred_from_text(self):
        self.assertEqual(ticket_gate.find(None, "", "fix for HYDRA-CHAT-001 please"), "HYDRA-CHAT-001")

    def test_missing_is_refused_with_help(self):
        with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED.*Nothing was queued"):
            ticket_gate.check(None, "no key here", "none either")

    def test_kill_switch(self):
        with mock.patch.dict(os.environ, {"AIYE_TICKET_REQUIRED": "0"}):
            ticket_gate.check(None, "no key here")

    def test_submit_refuses_without_ticket_and_accepts_with(self):
        import executor as ex
        with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
            ex.submit(self.root, {"agent": "claude", "prompt": "do a thing", "kind": "unknown"})
        jid = ex.submit(self.root, {"agent": "claude", "prompt": "do a thing", "kind": "unknown", "ticket": "TEST-GATE-01"})
        self.assertTrue(jid.startswith("jx-"))
        child = ex.submit(self.root, {"agent": "claude", "prompt": "next", "kind": "unknown", "after": jid})
        self.assertEqual(ex.json_read(ex.job_dir(self.root, child) / "spec.json")["ticket"], "TEST-GATE-01")  # inherited from the parent

    def test_order_and_plan_refuse_without_ticket(self):
        import pipeline, plan
        order = {"goal": "a goal that is long enough to pass the length check", "author": {"prompt": "do"}}
        with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
            pipeline.create_order(None, order, lambda *a: "x", lambda *a: {})
        with self.assertRaisesRegex(ValueError, "TICKET_REQUIRED"):
            plan.create_plan(None, {"goal": "a goal that is long enough to pass the length check"}, lambda *a: "x", RuntimeError)


if __name__ == "__main__":
    unittest.main()
