"""Bugreport sweep 2026-12-20: host_read cap, host_find partial result, local model not flagged gone, Drive prefetch for
agents without MCP tools, automatic-fix scope, Qwen XML tool calls."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drive_prefetch
import host_relay_hub_tools as H
import models_check as mc
import pipeline
import tyumgu_agent as ta


class HostRelayTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(H, "_audit"); p.start(); self.addCleanup(p.stop)

    def test_read_passes_requested_size_as_output_cap_and_reports_truncation(self):
        body = "x" * 50000
        with mock.patch.object(H, "_exec", return_value=(0, body)) as ex:
            r = H.host_read("aorustim", r"C:\projects\a.py", 200000)
        self.assertEqual(ex.call_args.kwargs["max_out"], 200100)
        self.assertEqual(len(r["content"]), 50000)
        self.assertFalse(r["truncated"])
        with mock.patch.object(H, "_exec", return_value=(0, "y" * 1000)):
            r = H.host_read("aorustim", r"C:\projects\a.py", 1000)
        self.assertTrue(r["truncated"])
        self.assertIn("executor_host_fetch", r["next"])

    def test_find_timeout_returns_partial_matches_and_advice(self):
        row = json.dumps({"path": r"C:\projects\a\agentapi.py", "name": "agentapi.py", "size": 1, "modified": "x"})
        with mock.patch.object(H, "_exec", return_value=(124, "timeout after 30s (process tree killed; output so far:)\n" + row)):
            r = H.host_find("aorustim", "agentapi")
        self.assertTrue(r["ok"])
        self.assertTrue(r["partial"])
        self.assertEqual(r["count"], 1)
        self.assertIn("Narrow", r["advice"])

    def test_find_timeout_without_output_is_still_an_answer_not_an_empty_error(self):
        with mock.patch.object(H, "_exec", return_value=(124, "timeout after 30s")):
            r = H.host_find("aorustim", "agentapi")
        self.assertTrue(r["ok"] and r["partial"] and r["count"] == 0)


class LocalModelNotGoneTests(unittest.TestCase):
    def test_local_prefix_is_not_checked_against_the_opencode_catalogue(self):
        models = {"tiers": {"opencode": {"cheap": "minimax/MiniMax-M3"}},
                  "coding_ceiling": {"opencode": {"models": ["minimax/MiniMax-M3", "local/qwen4-35b-a3b"]}}}
        self.assertNotIn("local/qwen4-35b-a3b", mc.configured_ids(models, {}))
        self.assertIn("minimax/MiniMax-M3", mc.configured_ids(models, {}))


class DrivePrefetchTests(unittest.TestCase):
    DOC = "1ExampleDocIdExampleDocIdExampleDocId0000000"

    def test_mai_job_with_drive_link_needs_prefetch_but_claude_does_not(self):
        text = f"audit https://docs.google.com/document/d/{self.DOC}/edit please"
        self.assertEqual(drive_prefetch.needed({"agent": "mai"}, text), [self.DOC])
        self.assertEqual(drive_prefetch.needed({"agent": "claude"}, text), [])
        self.assertEqual(drive_prefetch.needed({"agent": "mai", "drive_tools": False}, text), [])
        self.assertEqual(drive_prefetch.needed({"agent": "mai"}, "no links here"), [])

    def test_block_inlines_text_and_names_unreadable_files(self):
        def fetch(fid):
            return (True, "# Title\nbody") if fid == self.DOC else (False, "403 forbidden")
        other = "A" * 25
        pre, rep = drive_prefetch.block([self.DOC, other], fetch)
        self.assertIn("# Title", pre)
        self.assertIn("NOT READ", pre)
        self.assertEqual([r["ok"] for r in rep], [True, False])


class FixScopeTests(unittest.TestCase):
    def test_scope_is_the_directories_the_step_touched(self):
        self.assertEqual(pipeline.fix_scope_from(["services/sl_comm/a.py", "services/sl_comm/t/b.py", "README.md"]),
                         ["services/sl_comm", "services/sl_comm/t", "README.md"])

    def test_prompt_tells_the_agent_baseline_failures_are_not_its_own(self):
        rec = {"goal": "g", "prompt": "p"}
        with mock.patch.object(pipeline, "_brief", return_value="BRIEF"):
            out = pipeline.fix_prompt(rec, {"commands": []}, "jx-1", 1, 1, ["services/sl_comm"])
        self.assertIn("EDIT SCOPE", out)
        self.assertIn("services/sl_comm", out)
        self.assertIn("already red", out)
        with mock.patch.object(pipeline, "_brief", return_value="BRIEF"):
            self.assertNotIn("EDIT SCOPE", pipeline.fix_prompt(rec, {"commands": []}, "jx-1", 1, 1))


class XmlToolCallTests(unittest.TestCase):
    def test_qwen_xml_write_file_is_parsed(self):
        txt = ("<tool_call>\n<function=write_file>\n<parameter=path>\nservices/a.py\n</parameter>\n"
               "<parameter=content>\nline1\n  line2\n</parameter>\n</function>\n</tool_call>")
        calls = ta._extract_tool_calls({"content": txt})
        self.assertEqual(calls[0]["name"], "write_file")
        self.assertEqual(calls[0]["arguments"], {"path": "services/a.py", "content": "line1\n  line2"})

    def test_cut_xml_call_is_dropped_not_half_written(self):
        txt = "<tool_call><function=write_file><parameter=path>\na.py\n</parameter><parameter=content>\nhalf"
        self.assertEqual(ta._extract_tool_calls({"content": txt}), [])

    def test_json_text_protocol_still_works(self):
        calls = ta._extract_tool_calls({"content": '<tool_call>{"name":"done","arguments":{"summary":"ok"}}</tool_call>'})
        self.assertEqual(calls[0]["name"], "done")


if __name__ == "__main__":
    unittest.main()
