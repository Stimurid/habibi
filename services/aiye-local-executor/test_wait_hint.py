import test_support  # noqa: F401  (hermetic env first)
import unittest
from unittest import mock

import mcp_server as m


class WaitHintTests(unittest.TestCase):
    def test_unfinished_work_tells_the_chat_not_to_wait(self):
        out = m._with_wait_hint({"ok": True}, True)
        self.assertIn("НЕ ждите", out["caller_hint"])

    def test_finished_work_has_no_hint(self):
        self.assertNotIn("caller_hint", m._with_wait_hint({"ok": True}, False))

    def test_order_status_hint_follows_the_verdict_and_steps(self):
        def status(verdict, steps):
            with mock.patch("pipeline.order_status", return_value={"verdict": verdict, "steps": steps}):
                return m.executor_order_status("od-x")
        self.assertIn("caller_hint", status("RUNNING", {}))
        self.assertIn("caller_hint", status("NEEDS_ATTENTION", {"fix-1": {"state": "RUNNING"}}))
        self.assertNotIn("caller_hint", status("READY_FOR_HUMAN_ACCEPTANCE", {"author": {"state": "SUCCEEDED"}}))


if __name__ == "__main__":
    unittest.main()
