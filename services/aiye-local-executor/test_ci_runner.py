"""ci_runner tests: SSH and GitHub are faked; nothing touches Mint or the network."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_runner as cr

TOKEN = "AABBCCDDEEFF1122334455667788"


def probe_text(rows):
    lines = [f"RUNNER {s} {act} {mem} {int(busy)} {idle} {up}" for s, act, mem, busy, idle, up in rows]
    return "\n".join(lines + ["SLICE 1900000000 2147483648 3221225472 infinity", "MEMAVAIL 5000"]) + "\n"


class Fake:
    def __init__(self, rows, github=None, queued=None, repos_of=None):
        self.rows, self.github, self.queued = rows, github or {}, queued or {}
        self.repos_of = repos_of or {}
        self.ssh_calls, self.gh_calls = [], []

    def ssh(self, script, timeout=120):
        self.ssh_calls.append(script)
        if "RUNNER" in script and "pgrep" in script:
            return 0, probe_text(self.rows), ""
        for s, repo in self.repos_of.items():
            if f"gh-runner-{s}.service | head" in script:
                return 0, f"{repo}\n", ""
        return 0, "OK\n", ""

    def gh(self, args, timeout=60):
        self.gh_calls.append(args)
        a = " ".join(args)
        if "registration-token" in a:
            return 0, TOKEN + "\n", ""
        repo = args[1].split("/actions")[0].removeprefix("repos/") if len(args) > 1 else ""
        if "status=queued" in a:
            return 0, json.dumps({"total_count": self.queued.get(repo, 0)}), ""
        if "actions/runners" in a:
            return 0, json.dumps({"runners": self.github.get(repo, [])}), ""
        return 1, "", "unexpected"

    def ctx(self):
        return cr.Ctx(self.ssh, self.gh)


GR = {"name": "mint-kairoskopion", "status": "online", "busy": False}
K = "OWNER/Kairoskopion"


class CiRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(cr, "LOG", Path(tmp.name) / "ci.log")
        p.start()
        self.addCleanup(p.stop)
        cap = patch.object(cr, "MAX_ACTIVE", 3)   # the slot logic is tested at 3; production is 6 (owner 2026-12-20)
        cap.start()
        self.addCleanup(cap.stop)

    def test_production_slot_cap_is_six(self):
        import re
        src = Path(cr.__file__).read_text(encoding="utf-8")
        self.assertRegex(src, re.compile(r'AIYE_CI_MAX_ACTIVE", "6"'))
        self.assertEqual(cr.SLICE_LIMITS["MemoryHigh"], "6G")

    def test_parse_repo(self):
        self.assertEqual(cr.parse_repo(K), ("OWNER", "Kairoskopion", "kairoskopion"))
        self.assertEqual(cr.parse_repo("OWNER/zarathustra-")[2], "zarathustra")
        for bad in ("nope", "Evil/x", "OWNER/a b", "OWNER/..", "", "OWNER/"):
            with self.assertRaises(cr.CiRunnerError):
                cr.parse_repo(bad)

    def test_status_read_only(self):
        f = Fake([("kairoskopion", "active", 120000000, 1, 30, 9000)], {K: [GR]}, {K: 2})
        st = cr.status(f.ctx(), K)
        self.assertTrue(st["github"]["registered"])
        self.assertTrue(st["mint"]["busy"])
        self.assertEqual(st["queued_runs"], 2)
        self.assertEqual(st["mint"]["mem_mb"], 114)
        self.assertFalse(any("systemctl start" in c or "systemctl stop" in c for c in f.ssh_calls))

    def test_ensure_ready_changes_nothing(self):
        f = Fake([("kairoskopion", "active", 1, 0, 5, 99)], {K: [GR]})
        self.assertEqual(cr.ensure(f.ctx(), K)["state"], "ready")
        self.assertEqual(len(f.ssh_calls), 1)

    def test_ensure_missing_with_create_false_changes_nothing(self):
        f = Fake([("kairoskopion", "active", 1, 0, 5, 99)])
        res = cr.ensure(f.ctx(), "OWNER/whatever", create=False)
        self.assertEqual(res["state"], "needs_creation")
        self.assertIn("5 minutes", res["message"])
        self.assertFalse(any("config.sh" in c for c in f.ssh_calls))
        self.assertFalse(any("registration-token" in " ".join(a) for a in f.gh_calls))

    def test_ensure_missing_creates_by_default_without_approval(self):
        f = Fake([("kairoskopion", "active", 1, 0, 5, 99)])
        res = cr.ensure(f.ctx(), "OWNER/whatever")
        self.assertEqual(res["state"], "creating")

    def test_create_token_only_in_ssh_stdin_and_never_logged(self):
        f = Fake([("kairoskopion", "active", 1, 0, 5, 99)])
        res = cr.ensure(f.ctx(), "OWNER/newrepo", create=True)
        self.assertEqual(res["state"], "creating")
        script = [c for c in f.ssh_calls if "config.sh" in c][0]
        self.assertIn(TOKEN, script)
        self.assertIn("self-hosted,Linux,X64,aorus-ci,mint", script)
        self.assertIn("MemoryMax=2G", script)
        self.assertIn("CPUQuota=200%", script)
        self.assertIn("Slice=gh-runners.slice", script)
        self.assertIn("rollback", script)
        self.assertNotIn(TOKEN, json.dumps(res))
        self.assertNotIn(TOKEN, cr.LOG.read_text(encoding="utf-8"))

    def test_create_copies_binaries_but_no_runner_state(self):
        # The template dir is a configured runner: its state files (incl. *_migrated written by newer
        # runner versions) must not be copied, or config.sh refuses with "already configured".
        f = Fake([("kairoskopion", "active", 1, 0, 5, 99)])
        cr.ensure(f.ctx(), "OWNER/newrepo", create=True)
        script = [c for c in f.ssh_calls if "config.sh" in c][0]
        tar = [line for line in script.splitlines() if "tar cf -" in line][0]
        for name in (".runner", ".runner_migrated", ".credentials", ".credentials_migrated", ".credentials_rsaparams",
                     ".credentials_rsaparams_migrated", ".env", ".path", ".service", "_work", "_diag"):
            self.assertIn(f"--exclude={name} ", tar)
    def test_create_failure_is_reported_and_redacted(self):
        f = Fake([("kairoskopion", "active", 1, 0, 5, 99)])
        orig = f.ssh

        def bad(script, timeout=120):
            if "config.sh" in script:
                return 1, "ROLLED_BACK\n", f"config failed token {TOKEN}"
            return orig(script, timeout)
        with self.assertRaises(cr.CiRunnerError) as cm:
            cr.ensure(cr.Ctx(bad, f.gh), "OWNER/newrepo", create=True)
        self.assertNotIn(TOKEN, str(cm.exception))
        self.assertIn("rolled back", str(cm.exception))
        self.assertNotIn(TOKEN, cr.LOG.read_text(encoding="utf-8"))

    def test_ensure_starts_stopped_runner(self):
        f = Fake([("kairoskopion", "inactive", 0, 0, 900, 0)], {K: [GR]})
        self.assertEqual(cr.ensure(f.ctx(), K)["state"], "starting")
        self.assertTrue(any("systemctl start gh-runner-kairoskopion" in c for c in f.ssh_calls))

    def test_cap_stops_longest_idle_never_busy(self):
        rows = [("a", "active", 1, 0, 100, 5000), ("b", "active", 1, 0, 9000, 5000), ("c", "active", 1, 1, 99999, 5000),
                ("kairoskopion", "inactive", 0, 0, 1, 0)]
        f = Fake(rows, {K: [GR]})
        res = cr.ensure(f.ctx(), K)
        self.assertEqual(res["state"], "starting")
        self.assertEqual(res["stopped_for_room"], ["b"])
        self.assertFalse(any("stop gh-runner-c" in c for c in f.ssh_calls))

    def test_all_busy_waits_for_slot(self):
        rows = [(s, "active", 1, 1, 10, 5000) for s in "abc"] + [("kairoskopion", "inactive", 0, 0, 1, 0)]
        f = Fake(rows, {K: [GR]})
        self.assertEqual(cr.ensure(f.ctx(), K)["state"], "waiting_for_slot")
        self.assertFalse(any("systemctl start" in c for c in f.ssh_calls))

    def test_stop_refuses_busy(self):
        f = Fake([("kairoskopion", "active", 1, 1, 5, 99)])
        res = cr.stop_service(f.ctx(), "kairoskopion")
        self.assertFalse(res["stopped"])
        self.assertIn("busy", res["reason"])
        self.assertFalse(any("systemctl stop" in c for c in f.ssh_calls))

    def test_sweep_stops_idle_and_wakes_queued(self):
        rows = [("kairoskopion", "active", 1, 0, 3600, 7200), ("whitecrow", "active", 1, 0, 10, 7200),
                ("dedalum", "inactive", 0, 0, 3600, 0)]
        f = Fake(rows, queued={"OWNER/dedalum": 1},
                 repos_of={"kairoskopion": K, "whitecrow": "OWNER/whitecrow", "dedalum": "OWNER/dedalum"})
        res = cr.sweep(f.ctx(), idle_minutes=15)
        self.assertEqual(res["stopped"], ["kairoskopion"])
        self.assertEqual(res["woke"], ["dedalum"])
        self.assertFalse(any("stop gh-runner-whitecrow" in c for c in f.ssh_calls))

    def test_sweep_keeps_queued_and_dry_run_changes_nothing(self):
        rows = [("kairoskopion", "active", 1, 0, 3600, 7200)]
        f = Fake(rows, queued={K: 3}, repos_of={"kairoskopion": K})
        self.assertEqual(cr.sweep(f.ctx())["stopped"], [])
        f2 = Fake(rows, repos_of={"kairoskopion": K})
        res = cr.sweep(f2.ctx(), dry_run=True)
        self.assertEqual(res["stopped"], ["kairoskopion"])
        self.assertFalse(any("systemctl stop" in c for c in f2.ssh_calls))

    def test_ssh_failure_is_an_error(self):
        ctx = cr.Ctx(lambda s, timeout=120: (255, "", "timeout"), lambda a, timeout=60: (0, "{}", ""))
        with self.assertRaises(cr.CiRunnerError):
            cr.status(ctx)

    def test_redact(self):
        self.assertNotIn("ghp_" + "a" * 30, cr.redact("x ghp_" + "a" * 30))
        self.assertNotIn(TOKEN, cr.redact(f"token {TOKEN}"))


class SweepTickTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = patch.object(cr, "LOG", self.root / "ci.log")
        p.start()
        self.addCleanup(p.stop)
        self.rows = [("kairoskopion", "active", 1, 0, 3600, 7200), ("whitecrow", "active", 1, 1, 3600, 7200)]
        self.f = Fake(self.rows, repos_of={"kairoskopion": K, "whitecrow": "OWNER/whitecrow"})

    def test_hourly_due_logic_and_busy_runner_untouched(self):
        rec = cr.tick(self.root, now=1000.0, ctx=self.f.ctx())
        self.assertEqual(rec["stopped"], ["kairoskopion"])
        self.assertFalse(any("stop gh-runner-whitecrow" in c for c in self.f.ssh_calls))
        self.assertIsNone(cr.tick(self.root, now=1000.0 + 59 * 60, ctx=self.f.ctx()))
        self.assertIsNotNone(cr.tick(self.root, now=1000.0 + 61 * 60, ctx=self.f.ctx()))
        self.assertTrue(list((self.root / "state" / "ci-runner").glob("journal-*.jsonl")))

    def test_disabled_switch(self):
        cr.set_config(self.root, "enabled", False)
        self.assertIsNone(cr.tick(self.root, now=1.0, ctx=self.f.ctx()))
        self.assertEqual(self.f.ssh_calls, [])
        self.assertIsNotNone(cr.tick(self.root, now=1.0, ctx=self.f.ctx(), force=True))
        with self.assertRaises(ValueError):
            cr.set_config(self.root, "bogus", 1)

    def test_mint_failure_is_a_record_not_an_exception(self):
        ctx = cr.Ctx(lambda s, timeout=120: (255, "", "unreachable"), self.f.gh)
        rec = cr.tick(self.root, now=5.0, ctx=ctx)
        self.assertIn("error", rec)

    def test_worker_survives_and_stops(self):
        import threading
        stop = threading.Event()
        events = []
        with patch.object(cr, "tick", side_effect=RuntimeError("boom")):
            stop.set()
            cr.worker(self.root, stop, lambda k, **kw: events.append(k))
        self.assertEqual(events, [])
        stop2 = threading.Event()
        calls = []

        def boom(root):
            calls.append(1)
            stop2.set()
            raise RuntimeError("boom")
        with patch.object(cr, "tick", side_effect=boom):
            cr.worker(self.root, stop2, lambda k, **kw: events.append(k), check_every=0)
        self.assertEqual(events, ["CI_RUNNER_SWEEP_ERROR"])


if __name__ == "__main__":
    unittest.main()
