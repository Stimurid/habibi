import test_support  # noqa: F401  (first import: isolates the hub's state dirs)

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import answer_budget
import warm_dispatch


class BudgetTable(unittest.TestCase):
    def test_receipts_get_the_short_budget(self):
        for tool in ("executor_host_exec_recent", "executor_chat_resume", "executor_proc_read", "executor_status"):
            self.assertEqual(answer_budget.budget_s({"tool": tool}), answer_budget.READ_BUDGET_S)
        self.assertEqual(answer_budget.budget_s({"tool": "executor_submit"}), answer_budget.CALL_BUDGET_S)
        self.assertLess(answer_budget.READ_BUDGET_S, answer_budget.CALL_BUDGET_S)
        self.assertLessEqual(answer_budget.CALL_BUDGET_S, 15)   # owner 2026-12-20: no facade call holds a chat past ~15 s (the chat cuts at ~28 s)

    def test_late_host_exec_names_the_receipt_and_proc_start(self):
        out = answer_budget.late_answer({"tool": "executor_host_exec",
                                         "arguments": {"host": "aorustim", "command": "x", "idempotency_key": "k1"}}, 25)
        self.assertIsNone(out["ok"])
        self.assertFalse(out["terminal"])
        self.assertEqual(out["status"], "RUNNING")
        self.assertTrue(out["call_id"].startswith("hk-"))
        self.assertIn("executor_host_exec_recent", out["message"])
        self.assertIn("executor_proc_start", out["message"])

    def test_late_receipt_read_is_unknown_not_error(self):
        out = answer_budget.late_answer({"tool": "executor_host_exec_recent", "arguments": {}}, 10)
        self.assertEqual(out["status"], "UNKNOWN")
        self.assertIsNone(out["ok"])


def _serve_slow(port_holder, delay):
    """A fake warm worker: accepts the run, then answers only after `delay` seconds."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port_holder.append(srv.getsockname()[1])

    def run():
        conn, _ = srv.accept()
        warm_dispatch.recv_frame(conn)
        warm_dispatch.send_frame(conn, {"state": "ACCEPTED"})
        time.sleep(delay)
        try:
            warm_dispatch.send_frame(conn, {"out": {"ok": True, "late": True}})
        except OSError:
            pass
        conn.close()
        srv.close()
    threading.Thread(target=run, daemon=True).start()


class WarmCallBudget(unittest.TestCase):
    def test_slow_worker_gets_an_explicit_answer_at_the_budget(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ports: list[int] = []
            _serve_slow(ports, 6)
            while not ports:
                time.sleep(0.01)
            old_slots, old_read = warm_dispatch.SLOTS, answer_budget.READ_BUDGET_S
            warm_dispatch.SLOTS = 1
            answer_budget.READ_BUDGET_S = 1.0
            try:
                warm_dispatch.write_slot(root, 0, {"port": ports[0], "token": "t", "pid": os.getpid()})
                t = time.time()
                out = warm_dispatch.call(root, {"op": "call", "tool": "executor_host_exec_recent", "arguments": {}}, time.time())
                took = time.time() - t
            finally:
                warm_dispatch.SLOTS, answer_budget.READ_BUDGET_S = old_slots, old_read
            self.assertLess(took, 3.0)
            self.assertEqual(out["status"], "UNKNOWN")
            self.assertEqual(out["answered_by"], "facade_budget")

    def test_no_facade_path_holds_a_chat_past_15_s(self):
        import host_relay_hub_tools
        self.assertLessEqual(host_relay_hub_tools.DISPATCH_BUDGET_S, 15)
        self.assertLessEqual(answer_budget.READ_BUDGET_S, 15)
        self.assertLessEqual(answer_budget.CALL_BUDGET_S, 15)


if __name__ == "__main__":
    unittest.main()
