"""Intake must survive what Windows PowerShell 5.1 writes (a BOM) and must answer failures with typed JSON, never a bare traceback
(2026-10-12: `aiye-exec submit` crashed on a BOM-prefixed acceptance-criteria file; ChatGPT/Hephaestus could not start #20 and #21)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
from test_executor import ExecBase

BOM = bytes([0xEF, 0xBB, 0xBF])


class IntakeTests(ExecBase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(ex, "start_daemon", return_value=4242), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                ex.main(["--root", str(self.root), *argv])
            except SystemExit as exc:
                code = exc.code or 0
        return code, out.getvalue().strip(), err.getvalue()

    def files(self, criteria_bytes):
        prompt = self.root / "prompt.txt"
        prompt.write_bytes(BOM + b"Reply with the word CHECK.")          # prompt files with a BOM already worked
        crit = self.root / "criteria.json"
        crit.write_bytes(criteria_bytes)
        return prompt, crit

    def test_acceptance_criteria_file_with_a_bom_is_accepted_and_a_job_is_queued(self):
        criteria = [{"id": "c1", "description": "it answers CHECK", "required_output_fragments": ["CHECK"]}]
        prompt, crit = self.files(BOM + json.dumps(criteria).encode("utf-8"))              # the caller's real shape: a list, with a BOM
        code, out, _ = self.run_cli("submit", "--agent", "claude", "--prompt-file", str(prompt),
                                    "--acceptance-criteria-file", str(crit), "--max-seconds", "60", "--max-turns", "1")
        self.assertEqual(code, 0, out)
        answer = json.loads(out)
        self.assertEqual(answer["state"], "QUEUED")
        spec = ex.json_read(ex.job_dir(self.root, answer["job_id"]) / "spec.json")
        self.assertEqual([c["id"] for c in spec["acceptance_criteria"]], ["c1"])

    def test_submit_json_with_a_bom_is_accepted(self):
        spec_file = self.root / "spec.json"
        spec_file.write_bytes(BOM + json.dumps(self.spec()).encode("utf-8"))
        code, out, _ = self.run_cli("submit-json", str(spec_file))
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["job_id"].startswith("jx-"))

    def test_invalid_json_gets_a_typed_answer_a_full_receipt_and_creates_no_job(self):
        prompt, crit = self.files(b"{ this is not json")
        code, out, err = self.run_cli("submit", "--agent", "claude", "--prompt-file", str(prompt),
                                      "--acceptance-criteria-file", str(crit))
        self.assertEqual(code, 2)
        answer = json.loads(out)                                          # stdout is ONE JSON object, not a traceback
        self.assertEqual((answer["ok"], answer["job_id"], answer["error_class"], answer["kind"]),
                         (False, None, "JSONDecodeError", "BAD_INPUT"))
        self.assertIn("not valid JSON", answer["hint"])
        self.assertIn("JSONDecodeError", err)
        receipt = ex.json_read(Path(answer["receipt_path"]))
        self.assertIn("Traceback", receipt["traceback"])                  # the complete traceback is preserved
        self.assertFalse(list((self.root / "jobs").glob("jx-*")))         # nothing half-created

    def test_a_refusal_from_validation_is_typed_as_refused(self):
        prompt, _ = self.files(b"{}")
        code, out, _ = self.run_cli("submit", "--agent", "claude", "--mode", "code", "--prompt-file", str(prompt))
        answer = json.loads(out)
        self.assertEqual((code, answer["kind"]), (2, "REFUSED"))
        self.assertIn("allow_edits", answer["message"])


if __name__ == "__main__":
    unittest.main()


class CodexWorkspaceTests(ExecBase):
    def test_a_repo_less_codex_job_is_not_refused_as_an_untrusted_directory(self):
        folder = self.root / "ws"
        folder.mkdir()
        (self.root / "p.txt").write_text("hello", encoding="utf-8")
        try:
            args, _ = ex.agent_args("codex", "audit", 1, folder, self.root / "p.txt", "gpt-6-luna")
        except RuntimeError:
            self.skipTest("codex CLI not installed")
        self.assertIn("--skip-git-repo-check", args)
        self.assertEqual(args[-1], "-")                       # still reads the prompt from stdin
        (folder / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
        args2, _ = ex.agent_args("codex", "audit", 1, folder, self.root / "p.txt", "gpt-6-luna")
        self.assertNotIn("--skip-git-repo-check", args2)      # a real worktree is trusted as before
