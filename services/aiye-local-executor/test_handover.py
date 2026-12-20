"""Non-blocking supervisor restart (backlog A.1): lock handover, ownership of running jobs, orphan recovery."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

import executor as ex


class HandoverTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.root = Path(self._d.name)
        ex.root_init(self.root)
        self.addCleanup(self._d.cleanup)

    def job(self, jid, state, owner=None, agent="claude"):
        f = ex.job_dir(self.root, jid)
        f.mkdir(parents=True)
        ex.json_write(f / "spec.json", {"job_id": jid, "agent": agent, "mode": "audit", "prompt": "x"})
        st = {"job_id": jid, "state": state}
        if owner is not None:
            st["supervisor_pid"] = owner
        ex.json_write(f / "status.json", st)

    def test_lock_is_exclusive_and_releasable_early(self):
        a, b = ex.SupervisorLock(self.root), ex.SupervisorLock(self.root)
        a.acquire()
        with self.assertRaises(RuntimeError):
            b.acquire()
        a.release()                     # a predecessor frees the lock before its process ends
        b.acquire()
        b.release()

    def test_takeover_waits_for_the_predecessor_to_free_the_lock(self):
        old = ex.SupervisorLock(self.root)
        old.acquire()

        def predecessor():              # what the draining supervisor does when it sees handover.request
            for _ in range(100):
                if (self.root / "handover.request").exists():
                    old.release()
                    return
                time.sleep(0.05)
        t = threading.Thread(target=predecessor)
        t.start()
        with ex.daemon_lock(self.root, takeover=True):
            self.assertFalse((self.root / "handover.request").exists())
            with self.assertRaises(RuntimeError):
                ex.SupervisorLock(self.root).acquire()
        t.join()

    def test_without_takeover_a_busy_lock_still_fails(self):
        old = ex.SupervisorLock(self.root)
        old.acquire()
        self.addCleanup(old.release)
        with self.assertRaises(RuntimeError):
            with ex.daemon_lock(self.root):
                pass

    def test_pid_alive(self):
        self.assertTrue(ex.pid_alive(os.getpid()))
        self.assertFalse(ex.pid_alive(0))
        self.assertFalse(ex.pid_alive("nope"))
        self.assertFalse(ex.pid_alive(4_000_000))

    def test_foreign_running_counts_only_jobs_of_another_live_supervisor(self):
        other = os.getppid()            # a live process that is not us
        self.job("jx-aaaaaaaaaaaa", "RUNNING", owner=other)
        self.job("jx-bbbbbbbbbbbb", "RUNNING", owner=os.getpid())
        self.job("jx-cccccccccccc", "RUNNING", owner=4_000_000)
        self.job("jx-dddddddddddd", "QUEUED")
        got = ex.foreign_running(self.root, set())
        self.assertEqual([s["job_id"] for s in got], ["jx-aaaaaaaaaaaa"])
        self.assertEqual(ex.foreign_running(self.root, {"jx-aaaaaaaaaaaa"}), [])

    def test_startup_interrupts_orphans_but_leaves_a_draining_predecessors_jobs(self):
        self.job("jx-aaaaaaaaaaaa", "RUNNING", owner=os.getppid())      # drained by a live predecessor
        self.job("jx-bbbbbbbbbbbb", "RUNNING", owner=4_000_000)         # owner is dead
        self.job("jx-cccccccccccc", "RUNNING")                          # legacy status without an owner
        ex.interrupt_orphans(self.root)
        state = lambda j: ex.json_read(ex.job_dir(self.root, j) / "status.json")["state"]
        self.assertEqual(state("jx-aaaaaaaaaaaa"), "RUNNING")
        self.assertEqual(state("jx-bbbbbbbbbbbb"), "INTERRUPTED")
        self.assertEqual(state("jx-cccccccccccc"), "INTERRUPTED")

    def test_scheduler_counts_inherited_jobs_against_the_slots(self):
        cfg = ex.slot_config(self.root)
        cap = int(cfg["per_agent"].get("claude", 1))
        inherited = [{"agent": "claude", "mode": "audit", "model": "m", "repo": None}] * cap
        spec = {"agent": "claude", "mode": "audit", "model": "m", "repo": None}
        self.assertFalse(ex.can_start(spec, inherited, {**cfg, "effective_total": 99}))


if __name__ == "__main__":
    unittest.main()
