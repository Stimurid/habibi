"""Intake gate against duplicate work (backlog B22): the same job from ANOTHER caller is refused with the other job's number."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dupgate
import executor as ex
from test_executor import ExecBase

LONG = ("Implement the loop engine for the hub: declarative loops with trigger, step, check, feed, stop, climb and escalate; stop rules, rung climb, escalation to the owner, "
        "review rework loop, verifier adapter and a backlog pull command; keep B18 untouched and cover every rule with a deterministic unit test. " * 3)
A = {"kind": "explicit", "session_id": "sess-a"}
B = {"kind": "explicit", "session_id": "sess-b"}


class DupGateTests(ExecBase):
    def go(self, prompt=LONG, caller=B, **extra):
        return ex.submit(self.root, self.spec(prompt=prompt, agent="codex", caller=caller, **extra))

    def test_the_same_work_from_another_session_is_refused_with_the_other_jobs_number(self):
        first = self.go(caller=A, ticket="HUB-LOOPS-20")
        with self.assertRaises(ValueError) as cm:
            self.go(caller=B, ticket="HUB-LOOP-020")
        self.assertIn("DUPLICATE_JOB", str(cm.exception))
        self.assertIn(first, str(cm.exception))
        self.assertIn("duplicate_ok", str(cm.exception))

    def test_the_same_session_and_the_same_order_are_never_duplicates(self):
        self.go(caller=A)
        self.go(caller=A)                                                        # one session following its own work
        other = ("Export the monthly invoices of every customer into a spreadsheet, group them by currency and country, mark the overdue ones in red, and send the totals "
                 "to the accounting mailbox every first working day of the month. " * 3)
        self.go(prompt=other, caller=A, order_id="od-aaaaaaaaaaaa")
        self.go(prompt=other, caller=B, order_id="od-aaaaaaaaaaaa")              # steps of one order

    def test_one_line_gets_past_the_gate_and_chained_or_experimental_jobs_are_exempt(self):
        first = self.go(caller=A)
        self.go(caller=B, duplicate_ok="a different repository layout")
        self.go(caller=B, supersedes=first)
        self.go(caller=B, experiment="measuring the gate")
        self.go(caller=B, after=first)

    def test_failed_or_cancelled_jobs_do_not_count(self):
        first = self.go(caller=A)
        ex.set_status(self.root, first, "FAILED", reason="x")
        self.go(caller=B)

    def test_short_prompts_collide_only_when_equal(self):
        self.go(prompt="Classify this sentence as billing, sales or support: the invoice is overdue", caller=A)
        self.go(prompt="Classify this sentence as billing, sales or support: my login does not work", caller=B)
        with self.assertRaises(ValueError):
            self.go(prompt="Classify this sentence as billing, sales or support: the invoice is overdue", caller=B)

    def test_advice_mode_queues_with_a_warning_and_off_does_not_look(self):
        first = self.go(caller=A)
        dupgate.set_mode(self.root, "advice", "test")
        jid = self.go(caller=B)
        advice = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")["advice"]
        self.assertIn("possible_duplicate", [a["code"] for a in advice])
        self.assertIn(first, [a["message"] for a in advice if a["code"] == "possible_duplicate"][0])
        dupgate.set_mode(self.root, "off", "test")
        self.go(caller=B)
        with self.assertRaises(ValueError):
            dupgate.set_mode(self.root, "maybe")

    def test_the_hub_itself_is_exempt(self):
        self.go(caller=A)
        ex.submit(self.root, self.spec(prompt=LONG, agent="codex", caller=B), internal=True)


class StoppedCountTests(ExecBase):
    def test_counts_only_recent_refusals(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        log = self.root / "logs"
        log.mkdir(parents=True, exist_ok=True)
        rows = [{"at": (now - timedelta(hours=1)).isoformat(), "kind": "DUPLICATE_REFUSED"},
                {"at": (now - timedelta(hours=30)).isoformat(), "kind": "DUPLICATE_REFUSED"},
                {"at": now.isoformat(), "kind": "JOB_STARTED"}]
        import json
        (log / "events.jsonl").write_text(chr(10).join(json.dumps(r) for r in rows) + chr(10), encoding="utf-8")
        self.assertEqual(dupgate.stopped_count(self.root), 1)
        self.assertEqual(dupgate.stopped_count(None), 0)


if __name__ == "__main__":
    unittest.main()
