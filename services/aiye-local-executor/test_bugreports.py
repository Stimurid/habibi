"""Bug-report inbox: intake with/without context, index atomicity, panel block, doctor limits and loop cut."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

import bugreports as b


def _intake(root, **kw):
    base = dict(kind="hang", title="job stuck", body="it hangs", caller={"project": "TRM", "label": "chat 1"},
                snapshot_fn=lambda: {"now": "x", "running": 1, "counts": {"FAILED": 2}, "big": {"a": 1}},
                call_log_fn=lambda cid: {"ok": True, "calls": [{"call_id": cid, "status": "DONE"}]}, version="abc1234")
    base.update(kw)
    return b.report_bug(root, **base)


class Intake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        b._VIEW_CACHE.update(key=None, value=None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_plain_report_roles_and_files(self):
        bug = _intake(self.root, severity="high", requested_action="look at the queue", ticket="HUB-X-1", last_seen_at="2026-12-18T10:00:00+03:00")
        self.assertRegex(bug["id"], b.BUG_ID_RE.pattern)
        self.assertEqual((bug["status"], bug["severity"], bug["from"]["project"], bug["hub_version"]), ("open", "high", "TRM", "abc1234"))
        self.assertEqual(bug["requested_action"], "look at the queue")
        self.assertNotIn("context", bug)
        f = self.root / "bugreports" / bug["received_at"][:10] / f"{bug['id']}.json"
        self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["id"], bug["id"])
        rows = [json.loads(x) for x in (self.root / "bugreports" / "index.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["id"], r["kind"], r["status"], r["severity"]) for r in rows], [(bug["id"], "hang", "open", "high")])
        self.assertEqual(bug["panel"]["running"], 1)
        self.assertEqual(list(f.parent.glob("*.tmp")), [])

    def test_call_id_attaches_call_log(self):
        bug = _intake(self.root, call_id="hx-ec4afb4d13")
        self.assertEqual(bug["context"]["call_log"]["calls"][0]["call_id"], "hx-ec4afb4d13")
        self.assertNotIn("job", bug["context"])

    def test_job_id_attaches_receipt_diagnosis_and_stderr_tail(self):
        j = self.root / "jobs" / "jx-abc123"
        j.mkdir(parents=True)
        (j / "receipt.json").write_text('{"state": "FAILED"}', encoding="utf-8")
        (j / "diagnosis.json").write_text('{"class": "agent_error"}', encoding="utf-8")
        (j / "stderr.log").write_text("x" * 10000 + "TAIL", encoding="utf-8")
        bug = _intake(self.root, job_id="jx-abc123", call_id="hx-aaaaaa11")
        job = bug["context"]["job"]
        self.assertEqual((job["receipt"]["state"], job["diagnosis"]["class"]), ("FAILED", "agent_error"))
        self.assertTrue(job["stderr_tail"].endswith("TAIL"))
        self.assertLessEqual(len(job["stderr_tail"]), 4096)
        self.assertIn("call_log", bug["context"])            # both given -> both attached

    def test_unknown_job_is_recorded_not_fatal(self):
        bug = _intake(self.root, job_id="jx-nothere1")
        self.assertFalse(bug["context"]["job"]["found"])

    def test_call_log_failure_does_not_lose_the_report(self):
        def boom(_):
            raise RuntimeError("audit unreadable")
        bug = _intake(self.root, call_id="hx-bbbbbb22", call_log_fn=boom)
        self.assertFalse(bug["context"]["call_log"]["ok"])

    def test_validation(self):
        for kw in ({"kind": "nope"}, {"title": ""}, {"title": "x" * 121}, {"body": "  "}, {"severity": "urgent"},
                   {"call_id": "../../x"}, {"job_id": "jx-../../etc"}, {"last_seen_at": "yesterday"}):
            with self.assertRaises(b.BugError, msg=str(kw)):
                _intake(self.root, **kw)
        self.assertFalse((self.root / "bugreports" / "index.jsonl").exists())

    def test_intake_wrapper_returns_id_and_viewer_url(self):
        out = b.intake(self.root, kind="ux", title="t", body="b", snapshot_fn=lambda: {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["viewer_url"], f"http://127.0.0.1:8765/bug/{out['id']}")
        self.assertFalse(b.intake(self.root, kind="zzz", title="t", body="b")["ok"])

    def test_index_survives_concurrent_writers(self):
        def work():
            for _ in range(15):
                _intake(self.root)
        ts = [threading.Thread(target=work) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        lines = (self.root / "bugreports" / "index.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 90)
        ids = {json.loads(x)["id"] for x in lines}                 # every line is whole JSON, every id distinct
        self.assertEqual(len(ids), 90)

    def test_panel_view_counts_and_recent(self):
        ids = [_intake(self.root, kind=k, title=f"t{i}")["id"] for i, k in enumerate(["hang", "ux", "hang"] * 4)]
        b.set_status(self.root, ids[0], "taken")
        b.set_status(self.root, ids[1], "resolved")
        b.set_status(self.root, ids[2], "wont_fix")
        v = b.view(self.root)
        self.assertEqual((v["open"], v["taken"], v["resolved"], v["wont_fix"], v["total"]), (9, 1, 1, 1, 12))
        self.assertEqual(v["by_kind"], {"hang": 8, "ux": 4})
        self.assertEqual(len(v["recent"]), 10)
        self.assertEqual(v["recent"][0]["id"], max(ids))            # ULIDs sort by time
        self.assertEqual(v["doctor_spend"]["label"], "Доктор")

    def test_status_and_viewer(self):
        bug = _intake(self.root)
        st = b.status(self.root, bug["id"])
        self.assertEqual((st["ok"], st["status"]), (True, "open"))
        self.assertNotIn("doctor_review", st)
        self.assertFalse(b.status(self.root, "bug-NOPE")["ok"])
        body, kind = b.serve_bug(self.root, f"/bug/{bug['id']}", "text/html")
        self.assertIn("text/html", kind)
        body, kind = b.serve_bug(self.root, f"/bug/{bug['id']}.json")
        self.assertEqual(json.loads(body)["id"], bug["id"])
        body, kind = b.serve_bug(self.root, f"/api/bug?id={bug['id']}")
        self.assertEqual(json.loads(body)["title"], "job stuck")
        self.assertIsNone(b.serve_bug(self.root, "/bug/bug-00000000000000000000000000"))


class FakeHub:
    """submit + job folders: each submit writes a finished job whose report is the scripted answer."""

    def __init__(self, root: Path, answers: list[str], tokens: list[int]):
        self.root, self.answers, self.tokens, self.specs = root, answers, tokens, []

    def submit(self, spec):
        n = len(self.specs)
        self.specs.append(spec)
        jid = f"jx-doc{n}"
        j = self.root / "jobs" / jid
        j.mkdir(parents=True)
        (j / "status.json").write_text('{"state": "SUCCEEDED"}', encoding="utf-8")
        (j / "report.md").write_text(self.answers[n], encoding="utf-8")
        (j / "receipt.json").write_text(json.dumps({"tokens": {"input": self.tokens[n], "output": 0, "source": "measured"}}), encoding="utf-8")
        return jid


GOOD = 'text\n```json\n{"verdict": "hypothesis", "summary": "race in warm pool", "commits": [], "proposed_tasks": [{"title": "t", "why": "w"}]}\n```'


class Doctor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        b._VIEW_CACHE.update(key=None, value=None)
        os.environ.pop("AIYE_DOCTOR_RUN", None)
        self.bug = _intake(self.root)["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def run_doc(self, hub, bug_id=None, **kw):
        return b.run_doctor_review(self.root, self.bug if bug_id is None else bug_id, submit=hub.submit, sleep=lambda s: None, **kw)

    def test_refuses_without_explicit_single_id(self):
        hub = FakeHub(self.root, [GOOD], [10])
        for bad in ("", "all", "*", "bug-A,bug-B", "bug-123"):
            with self.assertRaises(b.BugError, msg=str(bad)):
                self.run_doc(hub, bad)
        self.assertEqual(hub.specs, [])                              # nothing was even submitted

    def test_unknown_bug_refused(self):
        hub = FakeHub(self.root, [GOOD], [10])
        with self.assertRaises(b.BugError):
            self.run_doc(hub, "bug-" + "0" * 26)

    def test_good_review_is_written_and_costs_one_line_in_spend(self):
        hub = FakeHub(self.root, [GOOD], [1234])
        out = self.run_doc(hub, max_tokens=500000)
        self.assertEqual((out["verdict"], out["tokens_total"], out["attempts"]), ("hypothesis", 1234, 1))
        bug = b.get(self.root, self.bug)
        self.assertEqual(bug["doctor_review"]["verdict"], "hypothesis")
        self.assertEqual(bug["status"], "taken")                      # hypothesis: taken, not resolved
        self.assertEqual(hub.specs[0]["client"], b.DOCTOR_CLIENT)
        self.assertEqual(hub.specs[0]["mode"], "audit")
        self.assertIn("500000", hub.specs[0]["prompt"])
        sp = b.view(self.root)["doctor_spend"]
        self.assertEqual((sp["tokens"], sp["runs"], sp["wasted_runs"]), (1234, 1, 0))
        self.assertEqual(b.status(self.root, self.bug)["doctor_review"]["verdict"], "hypothesis")

    def test_fixed_verdict_resolves(self):
        fixed = '```json\n{"verdict": "fixed", "summary": "s", "commits": ["abc1234"], "proposed_tasks": []}\n```'
        self.run_doc(FakeHub(self.root, [fixed], [5]), allow_edits=True)
        bug = b.get(self.root, self.bug)
        self.assertEqual((bug["status"], bug["doctor_review"]["commits"]), ("resolved", ["abc1234"]))

    def test_two_empty_attempts_end_in_human_and_are_marked_wasted(self):
        hub = FakeHub(self.root, ["", "ok"], [700, 800])
        out = self.run_doc(hub)
        self.assertEqual(len(hub.specs), 2)                           # never a third
        self.assertFalse(out["ok"])
        self.assertEqual((out["verdict"], out["attempts"], out["tokens_total"]), ("human_needed", 2, 1500))
        rv = b.get(self.root, self.bug)["doctor_review"]
        self.assertTrue(rv["human"])
        self.assertEqual(rv["quality"], "NO_CODE_DELIVERABLE")
        self.assertIn("HUMAN", rv["summary"])
        sp = b.view(self.root)["doctor_spend"]
        self.assertEqual((sp["runs"], sp["wasted_runs"], sp["tokens"]), (2, 2, 1500))
        diag = json.loads((self.root / "jobs" / "jx-doc0" / "diagnosis.json").read_text(encoding="utf-8"))
        self.assertEqual((diag["quality"], diag["doctor_wasted"]), ("NO_CODE_DELIVERABLE", True))
        self.assertEqual({sp["model_tier"] for sp in hub.specs}, {"premium"})   # never the router's cheapest pick

    def test_second_attempt_can_succeed(self):
        hub = FakeHub(self.root, ["no verdict here", GOOD], [10, 20])
        out = self.run_doc(hub)
        self.assertEqual((out["verdict"], out["attempts"], out["tokens_total"]), ("hypothesis", 2, 30))

    def test_token_cap_stops_before_attempt_two(self):
        hub = FakeHub(self.root, ["", GOOD], [600, 10])
        out = self.run_doc(hub, max_tokens=500)
        self.assertEqual(len(hub.specs), 1)
        self.assertEqual(out["verdict"], "human_needed")
        self.assertIn("лимит", b.get(self.root, self.bug)["doctor_review"]["summary"])

    def test_model_override_goes_to_the_job(self):
        hub = FakeHub(self.root, [GOOD], [1])
        self.run_doc(hub, model="some-model")
        self.assertEqual(hub.specs[0]["model"], "some-model")

    def test_doctor_never_reviews_a_doctor(self):
        jd = self.root / "jobs" / "jx-docjob1"
        jd.mkdir(parents=True)
        (jd / "spec.json").write_text(json.dumps({"client": b.DOCTOR_CLIENT}), encoding="utf-8")
        bug_about_doctor = _intake(self.root, job_id="jx-docjob1")["id"]
        hub = FakeHub(self.root, [GOOD], [1])
        with self.assertRaises(b.BugError) as cm:
            self.run_doc(hub, bug_about_doctor)
        self.assertIn("doctor_does_not_review_doctor", str(cm.exception))
        by_doctor = _intake(self.root, caller={"client": b.DOCTOR_CLIENT})["id"]
        with self.assertRaises(b.BugError):
            self.run_doc(hub, by_doctor)
        self.assertEqual(hub.specs, [])

    def test_doctor_process_cannot_start_doctor(self):
        os.environ["AIYE_DOCTOR_RUN"] = "1"
        try:
            with self.assertRaises(b.BugError):
                self.run_doc(FakeHub(self.root, [GOOD], [1]))
        finally:
            os.environ.pop("AIYE_DOCTOR_RUN", None)

    def test_pending_job_is_collected_lazily_without_starting_anything(self):
        hub = FakeHub(self.root, [GOOD], [42])
        jid = hub.submit({"x": 1})
        bug = b.get(self.root, self.bug)
        bug["doctor"] = {"pending": {"attempt": 1, "job_id": jid}, "runs": []}
        b.save(self.root, bug)
        st = b.status(self.root, self.bug)
        self.assertEqual(st["doctor_review"]["verdict"], "hypothesis")
        self.assertEqual(len(hub.specs), 1)                           # the read started no job

    def test_no_background_entry_points(self):
        """Doctor code has no scheduler / thread / loop of its own that could start a review (history: 25 M tokens)."""
        import ast
        tree = ast.parse(Path(b.__file__).read_text(encoding="utf-8"))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        for word in ("Thread", "Timer", "schedule", "Popen", "fork"):
            self.assertNotIn(word, names, word)
        # the only loops are bounded/polling ones inside run_doctor_review; no `while True`
        self.assertFalse([n for n in ast.walk(tree) if isinstance(n, ast.While) and isinstance(n.test, ast.Constant) and n.test.value is True])
        ex = (Path(b.__file__).parent / "executor.py").read_text(encoding="utf-8")
        self.assertEqual(ex.count("run_doctor_review("), 1)           # one caller: the CLI branch


if __name__ == "__main__":
    unittest.main()
