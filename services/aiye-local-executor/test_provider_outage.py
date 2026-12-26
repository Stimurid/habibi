"""Outage watch: close on a burst of 'unreachable' deaths (found by an event, not by polling), probe once a day, reopen when the server answers."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import provider_outage as po  # noqa: E402


def job(root: Path, jid: str, agent: str, state="FAILED", evidence="mai mini-agent: stop=unreachable"):
    d = root / "jobs" / jid
    d.mkdir(parents=True)
    (d / "status.json").write_text(json.dumps({"agent": agent, "state": state, "job_id": jid}), encoding="utf-8")
    (d / "receipt.json").write_text(json.dumps({"diagnosis": {"evidence": evidence}}), encoding="utf-8")


class Gate:
    def __init__(self, open_=True):
        self.open = open_
        self.log = []

    def is_open(self, p):
        return self.open

    def close(self, p, actor):
        self.open = False
        self.log.append(("close", p))

    def reopen(self, p, reason):
        self.open = True
        self.log.append(("reopen", p))


class Watch(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        po._probing.clear()
        po._suspect.clear()
        self.g = Gate()

    def tearDown(self):
        self._t.cleanup()

    def tick(self, now, probe_fn=lambda p: (False, "down"), scan=True):
        return po.tick(self.root, now, probe_fn=probe_fn, reopen_fn=self.g.reopen, is_open_fn=self.g.is_open, close_fn=self.g.close, sync=True, scan=scan)

    def test_two_deaths_do_not_close(self):
        for i in range(2):
            job(self.root, f"jx-{i}", "mai")
        self.assertEqual(self.tick(time.time())["closed"], [])
        self.assertTrue(self.g.open)

    def test_three_unreachable_deaths_close_the_gate(self):
        for i in range(3):
            job(self.root, f"jx-{i}", "mai")
        self.assertEqual(self.tick(time.time())["closed"], ["mai"])
        self.assertFalse(self.g.open)
        self.assertIn("mai", po.status(self.root))

    def test_other_failures_do_not_close(self):
        for i in range(3):
            job(self.root, f"jx-{i}", "mai", evidence="syntax error in the task")
        self.assertEqual(self.tick(time.time())["closed"], [])

    def test_probe_schedule_once_a_day_then_reopen(self):
        t0 = 1_800_000_000.0
        po.adopt(self.root, "mai", t0, "test")
        self.g.open = False
        self.assertEqual(self.tick(t0 + 3 * 3600 + 1)["probing"], [])        # not due: the old 1 h / 3 h probes are gone
        self.assertEqual(self.tick(t0 + 86401)["probing"], ["mai"])          # first probe a day after the closing: still down
        ent = po.status(self.root)["mai"]
        self.assertGreater(ent["next_probe_ts"], time.time() + 24 * 3600 - 60)  # next one a day after the (real) probe time
        ent["next_probe_ts"] = t0 + 1
        (self.root / po.FILE).write_text(json.dumps({"mai": ent}), encoding="utf-8")
        self.tick(t0 + 5, probe_fn=lambda p: (True, "HTTP 200"))             # back
        self.assertTrue(self.g.open)
        self.assertEqual(self.g.log[-1], ("reopen", "mai"))
        self.assertNotIn("mai", po.status(self.root))

    def test_no_event_no_walk_of_the_job_folders(self):
        for i in range(3):
            job(self.root, f"jx-{i}", "mai")
        calls = []
        real = po.unreachable_failures
        po.unreachable_failures = lambda root, now: calls.append(1) or real(root, now)
        try:
            for _ in range(20):                                  # a supervisor that ticks without any job having died: it never looks
                self.assertEqual(self.tick(time.time(), scan=None)["closed"], [])
            self.assertEqual(calls, [])
            self.assertTrue(po.note_job_end("mai", {"evidence": "mai mini-agent: stop=unreachable"}))
            self.assertEqual(self.tick(time.time(), scan=None)["closed"], ["mai"])   # the death is the event that makes it look
            self.assertEqual(len(calls), 1)
        finally:
            po.unreachable_failures = real

    def test_note_job_end_ignores_other_providers_and_other_causes(self):
        self.assertFalse(po.note_job_end("codex", {"evidence": "unreachable"}))
        self.assertFalse(po.note_job_end("mai", {"evidence": "syntax error in the task"}))
        self.assertEqual(po._suspect, {})

    def test_old_suspicion_stops_the_walk(self):
        po.note_job_end("mai", {"evidence": "unreachable"}, now=1_800_000_000.0)
        for i in range(3):
            job(self.root, f"jx-{i}", "mai")
        self.assertEqual(self.tick(1_800_000_000.0 + po.FAIL_WINDOW_S + 5, scan=None)["closed"], [])

    def test_owner_reopen_drops_the_watch(self):
        po.adopt(self.root, "mai", 1_800_000_000.0, "test")
        self.g.open = True                                                     # the owner opened it by hand
        r = self.tick(1_800_000_100.0)
        self.assertEqual(r["released"], ["mai"])
        self.assertNotIn("mai", po.status(self.root))


if __name__ == "__main__":
    unittest.main()
