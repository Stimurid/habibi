"""The second hub entrance writes its own per-call journal (remote-ru/calls.jsonl) in the main facade's row format, without secrets."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mcp_remote_ru
import remote_dispatch

FIELDS = {"t", "op", "tool", "project", "chat_label", "session", "arg_bytes", "s", "ok", "result_ok", "status", "key", "call_id", "t0", "t1"}


class RuCallsJournal(unittest.TestCase):
    def test_env_points_the_journal_into_the_ru_state_dir(self):
        self.assertEqual(mcp_remote_ru.CALLS_LOG, mcp_remote_ru.STATE / "calls.jsonl")
        self.assertIn('os.environ.setdefault("AIYE_REMOTE_CALLS_LOG", str(CALLS_LOG))', Path(mcp_remote_ru.__file__).read_text("utf-8"))
        self.assertIn("AccessLog(", Path(mcp_remote_ru.__file__).read_text("utf-8"))

    def test_row_has_main_facade_fields_and_no_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "calls.jsonl"
            cmd = {"op": "call", "tool": "executor_status", "project": "p", "chat_label": "c", "session": "abc123",
                   "arguments": {"idempotency_key": "k1", "authorization": "Bearer SECRET-TOKEN"}, "headers": {"Authorization": "Bearer SECRET-TOKEN"}}
            out = {"ok": True, "result": {"ok": True, "status": "DONE", "call_id": "cid1"}}
            with mock.patch.object(remote_dispatch, "CALLS_LOG", log):
                remote_dispatch.log_call(cmd, out, remote_dispatch.time.time() - 0.5)
            text = log.read_text("utf-8")
            row = json.loads(text.strip())
            self.assertTrue(FIELDS <= set(row), FIELDS - set(row))
            self.assertEqual((row["tool"], row["key"], row["call_id"], row["status"]), ("executor_status", "k1", "cid1", "DONE"))
            self.assertGreaterEqual(row["s"], 0.4)
            self.assertNotIn("SECRET-TOKEN", text)

    def test_log_call_writes_to_an_explicit_path_not_the_hub_file(self):
        with tempfile.TemporaryDirectory() as d:
            own, hub = Path(d) / "ru.jsonl", Path(d) / "hub.jsonl"
            with mock.patch.object(remote_dispatch, "CALLS_LOG", hub):
                remote_dispatch.log_call({"op": "call", "tool": "t", "arguments": {}}, {"ok": True, "result": {}}, remote_dispatch.time.time(), warm=True, path=own)
            self.assertTrue(own.exists())
            self.assertFalse(hub.exists())
            self.assertTrue(json.loads(own.read_text("utf-8"))["warm"])

    def test_ru_facade_wraps_the_warm_dispatch(self):
        self.assertIn("mcp_remote._dispatch_warm = _warm_logged", Path(mcp_remote_ru.__file__).read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
