"""Read-only card of one hub job: who, what it belongs to, why this model, links, result; sensitive jobs show no prompt or logs."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import job_card as jc  # noqa: E402


class JobCardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        jc._children_cache = (0.0, {})

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, jid, spec=None, receipt=None, files=None):
        d = self.root / "jobs" / jid
        d.mkdir(parents=True)
        (d / "spec.json").write_text(json.dumps({"job_id": jid, "client": "AIYE", "agent": "codex2", "role": "plan", **(spec or {})}), encoding="utf-8")
        if receipt is not None:
            (d / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        for name, text in (files or {}).items():
            (d / name).write_text(text, encoding="utf-8")

    def test_bad_or_unknown_id_is_refused_without_touching_the_disk(self):
        for bad in ("../x", "jx-zz", "", "jx-1/../../etc"):
            with self.assertRaises(ValueError):
                jc.card(self.root, bad)
        with self.assertRaises(FileNotFoundError):
            jc.card(self.root, "jx-abcdef123456")

    def test_card_links_job_to_its_plan_children_and_explains_the_model(self):
        (self.root / "plans").mkdir()
        (self.root / "plans" / "pl-aaaaaa111111.json").write_text(json.dumps({"state": "PLANNING", "goal": "draft it", "jobs": {"planner": "jx-aaaaaa111111"}}), encoding="utf-8")
        self.job("jx-aaaaaa111111", {"order_id": "pl-aaaaaa111111", "step_id": "planner", "model": "m1", "model_tier": "standard",
                                     "model_source": "role+urgency", "urgency": "whenever", "ticket": "T-1"},
                 {"state": "SUCCEEDED", "quality": "ADVISORY", "outcome": {"evidence": "ANSWER_ONLY"}},
                 {"report.md": "**Итог:** текст ответа\n**Дальше:** оценить\n", "stdout.log": "hello out"})
        self.job("jx-bbbbbb222222", {"after": "jx-aaaaaa111111"})
        c = jc.card(self.root, "jx-aaaaaa111111")
        self.assertEqual((c["belongs"]["id"], c["belongs"]["goal"], c["belongs"]["step"]), ("pl-aaaaaa111111", "draft it", "planner"))
        self.assertEqual(c["links"]["children"], ["jx-bbbbbb222222"])
        self.assertTrue(any("срочность" in w for w in c["model"]["why"]))
        self.assertEqual(c["result"]["summary"]["Итог"], "текст ответа")
        self.assertIn("hello out", c["stdout_tail"])
        self.assertFalse(c["who"]["chat_recorded"])

    def test_card_shows_turns_and_loop_badge_fields(self):
        self.job("jx-eeeeee555555", {"max_turns": 90},
                 {"state": "FAILED", "turns_used": 90, "max_turns": 90, "loop_suspect": True,
                  "tool_counts": {"Read": 90}, "edits_count": 0, "tests_run_count": 0})
        c = jc.card(self.root, "jx-eeeeee555555")
        self.assertEqual(c["turns"], {"used": 90, "max": 90, "loop_suspect": True})

    def test_sensitive_job_shows_no_prompt_or_logs(self):
        self.job("jx-cccccc333333", {"sensitive": True}, {"state": "FAILED"}, {"prompt.txt": "secret brief", "stdout.log": "secret out", "stderr.log": "secret err"})
        c = jc.card(self.root, "jx-cccccc333333")
        self.assertEqual((c["prompt_head"], c["stdout_tail"], c["stderr_tail"]), ("", "", ""))

    def test_model_reasons_cover_explicit_and_unknown_sources(self):
        self.assertIn("прямо в запросе", jc.why_model({"model_source": "explicit_model"})[0])
        self.assertIn("не записан", jc.why_model({})[0])
        self.assertIn("future_thing", jc.why_model({"model_source": "future_thing"})[0])   # an unknown source is shown, not hidden

    def test_plan_card_shows_assembly_breakdown_from_plan_loops(self):
        (self.root / "plans").mkdir()
        (self.root / "plans" / "pl-bbbbbb222222.json").write_text(
            json.dumps({"state": "ACCEPTED", "goal": "ship flag", "jobs": {"m3": "jx-dddddd444444"}}), encoding="utf-8")
        (self.root / "state" / "plan_loops").mkdir(parents=True)
        (self.root / "state" / "plan_loops" / "pl-bbbbbb222222.json").write_text(json.dumps({
            "schema": "AIYE_PLAN_REPAIR_v2", "plan_id": "pl-bbbbbb222222", "moves": {},
            "assembly": {"pass": 3, "fail": 0, "criteria": {"A": "PASS", "B": "PASS", "C": "PASS"}},
        }), encoding="utf-8")
        self.job("jx-dddddd444444", {"order_id": "pl-bbbbbb222222", "step_id": "m3", "role": "review"},
                 {"state": "SUCCEEDED"})
        c = jc.card(self.root, "jx-dddddd444444")
        self.assertEqual(c["belongs"]["assembly"], {"pass": 3, "fail": 0, "criteria": {"A": "PASS", "B": "PASS", "C": "PASS"}})


class AssemblyParseTests(unittest.TestCase):
    def test_parse_assembly_criteria_last_line_wins(self):
        import verdicts
        text = "CRITERION A: FAIL\nCRITERION A: PASS\nCRITERION B: FAIL\nREVIEW_VERDICT: PASS\n"
        self.assertEqual(verdicts.parse_assembly_criteria(text), {"A": "PASS", "B": "FAIL"})
        self.assertEqual(verdicts.assembly_counts(["A", "B", "C"], {"A": "PASS", "B": "FAIL"}),
                         {"pass": 1, "fail": 1, "criteria": {"A": "PASS", "B": "FAIL", "C": "MISSING"}})


if __name__ == "__main__":
    unittest.main()
