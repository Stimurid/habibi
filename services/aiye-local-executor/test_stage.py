"""executor_stage: long text in small calls, joined by "@stage:<id>" (chats lose their session on big tool calls)."""
import test_support  # noqa: F401
import io
import json
import sys
import tempfile
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

import stage as S


class StageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(S, "STAGE_DIR", Path(self.tmp.name) / "stage")
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_parts_join_exactly_and_resolve(self):
        self.assertEqual(S.put("x1", 2, "мир\r\n", total=2)["missing"], [1])
        r = S.put("x1", 1, "привет ", total=2)
        self.assertTrue(r["complete"])
        val, used = S.resolve({"order": {"goal": "@stage:x1", "n": 3, "l": ["@stage:x1", "keep"]}})
        self.assertEqual(val["order"]["goal"], "привет мир\r\n")
        self.assertEqual(val["order"]["l"], ["привет мир\r\n", "keep"])
        self.assertEqual(used, ["x1", "x1"])

    def test_resend_is_replayed_and_incomplete_refuses(self):
        S.put("x2", 1, "a", total=3)
        self.assertEqual(S.put("x2", 1, "a")["status"], "REPLAYED")
        S.put("x2", 3, "c")
        with self.assertRaises(S.StageError) as cm:
            S.resolve({"goal": "@stage:x2"})
        self.assertIn("[2]", str(cm.exception))
        with self.assertRaises(S.StageError):
            S.resolve({"goal": "@stage:nothing"})

    def test_bad_args(self):
        self.assertFalse(S.put("bad id", 1, "a")["ok"])
        self.assertFalse(S.put("x3", 0, "a")["ok"])
        self.assertFalse(S.put("x3", 1, "a" * (S.MAX_PART_CHARS + 1))["ok"])

    @unittest.skipIf(importlib.util.find_spec("mcp") is None, "mcp package not installed in this interpreter (remote_dispatch imports mcp_server)")
    def test_dispatch_substitutes_before_the_tool_runs(self):
        import remote_dispatch as RD
        S.put("x4", 1, "hello ", total=2)
        S.put("x4", 2, "world", total=2)
        cmd = {"op": "call", "tool": "executor_stage", "arguments": {"stage_id": "echo", "part": 1, "text": "@stage:x4"}}
        out = self._run(RD, cmd)
        self.assertTrue(out["ok"], out)
        self.assertEqual(S.text_of("echo"), "hello world")
        cmd["arguments"]["text"] = "@stage:missing"
        out = self._run(RD, cmd)
        self.assertIn("STAGE_UNKNOWN", out["error"])

    def _run(self, RD, cmd):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(RD, "CALLS_LOG", Path(d) / "c.jsonl"), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(cmd))), mock.patch.object(sys, "stdout", buf):
            RD.main()
        return json.loads(buf.getvalue())

    def test_read_first_has_the_size_rule(self):
        import remote_dispatch as RD
        self.assertIn("executor_stage", RD.READ_FIRST)
        self.assertIn("@stage:", RD.READ_FIRST)


if __name__ == "__main__":
    unittest.main()
