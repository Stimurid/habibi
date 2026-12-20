"""Who is calling the hub: project/chat_label from the ChatGPT facade -> spec.caller and callers.jsonl. Optional fields, no secrets."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import callerinfo as ci  # noqa: E402
import remote_dispatch as rd  # noqa: E402


class PullCallerTests(unittest.TestCase):
    def test_top_level_and_arguments_and_order_are_removed(self):
        cmd = {"op": "call", "tool": "executor_order", "project": "TRM", "arguments": {"order": {"goal": "g", "chat_label": "чат 2", "ticket": "TRM-1"}}}
        self.assertEqual(rd.pull_caller(cmd), ("TRM", "чат 2"))
        self.assertEqual(cmd["arguments"]["order"], {"goal": "g", "ticket": "TRM-1"})

    def test_inside_arguments(self):
        cmd = {"arguments": {"ticket": "HELM-3", "project": "HELM", "chat_label": "w"}}
        self.assertEqual(rd.pull_caller(cmd), ("HELM", "w"))
        self.assertEqual(cmd["arguments"], {"ticket": "HELM-3"})

    def test_nothing_given_is_empty_and_existing_calls_unchanged(self):
        cmd = {"arguments": {"order": {"goal": "g"}}}
        self.assertEqual(rd.pull_caller(cmd), ("", ""))
        self.assertEqual(cmd, {"arguments": {"order": {"goal": "g"}}})
        self.assertEqual(rd.pull_caller({}), ("", ""))


class JournalTests(unittest.TestCase):
    def test_record_and_aggregate(self):
        with tempfile.TemporaryDirectory() as d:
            ci.record_call(d, client="CHATGPT", project="TRM", chat_label="a", ticket="TRM-1", channel="chatgpt", tool="executor_order", now=1000)
            ci.record_call(d, client="CHATGPT", project="TRM", chat_label="a", ticket="TRM-2", channel="chatgpt", tool="executor_report", now=2000)
            ci.record_call(d, client="CHATGPT", project="", chat_label="", now=3000)
            rows = ci.callers(d)
            self.assertEqual(len(rows), 2)
            trm = next(r for r in rows if r["project"] == "TRM")
            self.assertEqual((trm["calls"], trm["tickets"], trm["channel"]), (2, ["TRM-1", "TRM-2"], "chatgpt"))
            self.assertEqual(ci.callers(d, since_ts=2500)[0]["project"], "")

    def test_missing_dir_is_harmless(self):
        self.assertEqual(ci.callers("Z:/does/not/exist"), [])
        ci.record_call("Z:/does/not/exist", client="X")  # must not raise

    def test_no_secret_fields(self):
        with tempfile.TemporaryDirectory() as d:
            row = ci.record_call(d, client="CHATGPT", project="p", chat_label="l")
            self.assertEqual(set(row), {"at", "client", "project", "chat_label", "ticket", "channel", "tool"})


class CaptureAndNoteTests(unittest.TestCase):
    def test_capture_reads_project_and_channel(self):
        c = ci.capture({"AIYE_CALLER_PROJECT": "PROJECTD", "AIYE_CALLER_LABEL": "лекции", "AIYE_CALLER_CHANNEL": "chatgpt"}, cwd="C:/w")
        self.assertEqual((c["project"], c["label"], c["channel"]), ("PROJECTD", "лекции", "chatgpt"))
        self.assertEqual(ci.clean(c)["project"], "PROJECTD")

    def test_note_caller_sets_env_and_writes_journal(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=False):
            m = SimpleNamespace(ROOT=d, CLIENT="CHATGPT")
            cmd = {"arguments": {"ticket": "VAZUF-9"}}
            rd.note_caller(m, "executor_submit", cmd, "VAZUF", "основной")
            self.assertEqual(os.environ["AIYE_CALLER_PROJECT"], "VAZUF")
            self.assertEqual(ci.capture(cwd="C:/w")["label"], "основной")
            self.assertEqual(ci.callers(d)[0]["tickets"], ["VAZUF-9"])
            for k in ("AIYE_CALLER_PROJECT", "AIYE_CALLER_LABEL", "AIYE_CALLER_CHANNEL"):
                os.environ.pop(k, None)

    def test_read_first_asks_chats_to_introduce_themselves(self):
        self.assertIn("chat_label", rd.READ_FIRST)


if __name__ == "__main__":
    unittest.main()
