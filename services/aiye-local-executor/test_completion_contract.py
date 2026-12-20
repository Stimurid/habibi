"""Hermetic tests for the caller-declared extras: reasoning effort (--effort) and required artifacts/sections (the judge step)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import completion_contract as cc
import executor as ex
from test_executor import ExecBase, patch_agent_args


class EffortArgvTests(unittest.TestCase):
    def build(self, agent, effort=None, mode="audit"):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ex, "tool_path", return_value="CLI"):
            ws = Path(tmp) / "ws"
            ws.mkdir()
            prompt = Path(tmp) / "prompt.txt"
            prompt.write_text("do it", encoding="utf-8")
            spec = {"effort": effort} if effort else {}
            argv, _ = ex.agent_args(agent, mode, 10, ws, prompt, "m", spec)
            note = Path(tmp) / "effort.json"
            return argv, (ex.json_read(note) if note.exists() else None)

    def test_codex_gets_config_override(self):
        argv, note = self.build("codex", "high")
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertEqual(argv[argv.index('model_reasoning_effort="high"') - 1], "-c")
        self.assertEqual((note["requested"], note["applied"]), ("high", "high"))

    def test_codex2_and_max_is_sent_as_xhigh(self):
        argv, note = self.build("codex2", "max", mode="code")
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        self.assertEqual((note["requested"], note["applied"]), ("max", "xhigh"))
        self.assertIn("xhigh", note["reason"])

    def test_claude_gets_effort_flag(self):
        argv, note = self.build("claude", "xhigh")
        self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
        self.assertEqual(note["applied"], "xhigh")

    def test_no_effort_changes_nothing(self):
        for agent in ("claude", "codex"):
            argv, note = self.build(agent)
            self.assertNotIn("--effort", argv)
            self.assertFalse(any("model_reasoning_effort" in a for a in argv))
            self.assertIsNone(note)

    def test_agents_without_a_switch_are_recorded_not_applied(self):
        for agent in ("cursor", "kimi", "opencode"):
            argv, note = self.build(agent, "high")
            self.assertFalse(any("effort" in a.lower() for a in argv), agent)
            self.assertIsNone(note["applied"])
            self.assertIn("no reasoning-effort switch", note["reason"])

    def test_bad_value_is_refused(self):
        with self.assertRaises(ValueError):
            cc.normalize_effort("turbo")
        self.assertEqual(cc.normalize_effort(" HIGH "), "high")
        self.assertIsNone(cc.normalize_effort(""))


class EffortSubmitTests(ExecBase):
    def test_effort_is_in_spec_advice_and_receipt(self):
        jid = ex.submit(self.root, self.spec(effort="high", prompt="think hard"))
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(spec["effort"], "high")
        self.assertIn("effort_costs_more", [a["code"] for a in spec["advice"]])
        real = ex.agent_args

        def wrapped(*a, **k):
            real(*a, **k)       # records effort.json next to the prompt
            import sys as _s
            return [_s.executable, "-c", "print('ok')"], None
        with patch.object(ex, "tool_path", return_value="CLI"), patch.object(ex, "agent_args", side_effect=wrapped):
            ex.execute(self.root, jid)
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertEqual(receipt["effort_requested"], "high")
        self.assertIs(receipt["effort_applied"], spec["agent"] in ("claude", "codex", "codex2"))

    def test_without_effort_no_receipt_fields(self):
        jid = ex.submit(self.root, self.spec(prompt="plain"))
        with patch_agent_args([sys.executable, "-c", "print('ok')"]):
            ex.execute(self.root, jid)
        receipt = ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")
        self.assertNotIn("effort_requested", receipt)
        self.assertNotIn("effort_costs_more", [a["code"] for a in (ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["advice"])])

    def test_bad_effort_refused_at_submit(self):
        with self.assertRaises(ValueError):
            ex.submit(self.root, self.spec(effort="turbo", prompt="x"))

    def test_retry_keeps_effort_and_requirements(self):
        self.assertTrue({"effort", "required_artifacts", "required_sections"} <= set(ex.RETRY_CHAIN_FIELDS))


class JudgeUnitTests(unittest.TestCase):
    def test_sections_need_text_under_the_heading(self):
        text = "# Итог\nГотово.\n\n## Риски\n\n## Тесты\nпрошли\n"
        self.assertTrue(cc._section_present(text, "Итог"))
        self.assertTrue(cc._section_present(text, "## тесты"))
        self.assertFalse(cc._section_present(text, "Риски"))      # heading without content
        self.assertFalse(cc._section_present(text, "Выводы"))
        self.assertTrue(cc._section_present("**Вывод**\nда\n", "Вывод"))
        self.assertTrue(cc._section_present("Вывод:\nда\n", "Вывод"))

    def test_path_traversal_is_refused(self):
        with self.assertRaises(ValueError):
            cc.normalize_list(["../x.md"], "required_artifacts", paths=True)
        self.assertEqual(cc.normalize_list("a.md", "required_artifacts", paths=True), ["a.md"])
        self.assertIsNone(cc.normalize_list(None, "x"))


class JudgeJobTests(ExecBase):
    def run_job(self, body, **extra):
        jid = ex.submit(self.root, self.spec(prompt="write the report", **extra))
        with patch_agent_args([sys.executable, "-c", body]):
            ex.execute(self.root, jid)
        return jid, ex.job_status(self.root, jid), ex.json_read(ex.job_dir(self.root, jid) / "receipt.json")

    def test_all_present_succeeds(self):
        body = "from pathlib import Path\nPath('report.md').write_text('# Итог\\nготово\\n', encoding='utf-8')\nprint('## Выводы\\nвсё сделано')"
        _, status, receipt = self.run_job(body, required_artifacts=["report.md"], required_sections=["Выводы", "Итог"])
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertIsNone(receipt["missing_required"])
        self.assertEqual(receipt["required_artifacts"], ["report.md"])

    def test_missing_artifact_and_section_fail_the_job(self):
        _, status, receipt = self.run_job("print('done, no files')", required_artifacts=["report.md", "out/*.json"],
                                          required_sections=["Выводы"])
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("REQUIRED_ARTIFACT_MISSING", status["reason"])
        self.assertEqual(receipt["error_class"], "REQUIRED_ARTIFACT_MISSING")
        self.assertEqual(receipt["missing_required"], ["artifact:report.md", "artifact:out/*.json", "section:Выводы"])
        report = (Path(receipt["report_path"])).read_text(encoding="utf-8")
        self.assertIn("REQUIRED_ARTIFACT_MISSING", report)
        self.assertIn("artifact:report.md", report)

    def test_empty_file_counts_as_missing(self):
        body = "from pathlib import Path\nPath('report.md').write_text('', encoding='utf-8')"
        _, status, receipt = self.run_job(body, required_artifacts=["report.md"])
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("(empty)", receipt["missing_required"][0])

    def test_why_names_the_missing_items(self):
        jid, _, _ = self.run_job("print('x')", required_artifacts=["report.md"])
        import io
        import contextlib
        out = ex.why(self.root, jid) if hasattr(ex, "why") else None
        text = str(out)
        self.assertIn("required_artifact_missing", text)
        self.assertIn("artifact:report.md", text)

    def test_dependent_after_is_cancelled(self):
        jid, _, _ = self.run_job("print('x')", required_artifacts=["report.md"])
        self.assertEqual(ex.resolve_dependency(self.root, jid), ("FAILED", None))

    def test_without_requirements_nothing_changes(self):
        _, status, receipt = self.run_job("print('x')")
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertNotIn("missing_required", receipt)

    def test_kill_switch(self):
        with patch.dict("os.environ", {"AIYE_REQUIRE_ARTIFACTS": "off"}):
            _, status, _ = self.run_job("print('x')", required_artifacts=["report.md"])
        self.assertEqual(status["state"], "SUCCEEDED")


if __name__ == "__main__":
    unittest.main()
