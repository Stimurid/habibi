import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import job_token_cap as cap


class JobTokenCapTests(unittest.TestCase):
    def test_ceiling_off_by_default_spec_override_and_role(self):
        self.assertIsNone(cap.ceiling(cap.DEFAULTS, {"role": "implement"}))
        self.assertEqual(cap.ceiling(cap.DEFAULTS, {"max_job_tokens": 5000}), 5000)
        cfg = {**cap.DEFAULTS, "enabled": True, "max_tokens": 150000, "by_role": {"review": 80000}}
        self.assertEqual(cap.ceiling(cfg, {"role": "review"}), 80000)
        self.assertEqual(cap.ceiling(cfg, {"role": "implement"}), 150000)

    def test_only_metered_agents_are_exact(self):
        self.assertEqual(cap.metering("opencode"), "EXACT")
        self.assertEqual(cap.metering("claude"), "BOUNDED_ESTIMATE")

    def test_spend_counts_only_this_worktree(self):
        rows = [{"input": 100, "output": 50, "workspace": r"C:\wt\a"}, {"input": 999, "output": 1, "workspace": r"C:\wt\b"}]
        self.assertEqual(cap.spent(rows, r"C:\wt\a"), 150)

    def test_watch_writes_request_and_reason(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            rows = [{"input": 600, "output": 500, "workspace": r"C:\wt\a"}]
            cap.watch(folder, {}, r"C:\wt\a", datetime.now(timezone.utc), 1000, threading.Event(), every_s=0.01,
                      records=lambda since, until: rows)
            self.assertTrue((folder / cap.REQUEST).exists())
            self.assertIn("1100", cap.reason(folder))


def _growing(step: int, workspace: str = r"C:\wt\a"):
    """records() whose job spend grows by `step` on every call, like a model that keeps talking."""
    calls = {"n": 0}

    def records(since, until):
        calls["n"] += 1
        return [{"input": step * calls["n"], "output": 0, "workspace": workspace}]
    return records


class StallTests(unittest.TestCase):
    """Owner 2026-12-09: a job is STUCK when its spend grows by stall_tokens while its worktree does not change."""

    def test_stall_fires_when_spend_grows_and_worktree_is_still(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            cap.watch(folder, {}, r"C:\wt\a", datetime.now(timezone.utc), None, threading.Event(), every_s=0.001,
                      records=_growing(100_000), stall=300_000, fingerprint=lambda wt: "same")
            req = json.loads((folder / cap.REQUEST).read_text(encoding="utf-8"))
            self.assertEqual(req["kind"], "stall")
            self.assertEqual(req["used"], 300_000)
            self.assertIn("worktree unchanged", cap.reason(folder))

    def test_worktree_change_resets_the_stall_count(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            stop = threading.Event()
            ticks = {"n": 0}

            def changing(wt):
                ticks["n"] += 1
                if ticks["n"] > 12:
                    stop.set()
                return f"fp{ticks['n']}"
            cap.watch(folder, {}, r"C:\wt\a", datetime.now(timezone.utc), None, stop, every_s=0.001,
                      records=_growing(100_000), stall=300_000, fingerprint=changing)
            self.assertFalse((folder / cap.REQUEST).exists())

    def test_ceiling_still_fires_while_the_worktree_changes(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            n = {"i": 0}

            def changing(wt):
                n["i"] += 1
                return str(n["i"])
            cap.watch(folder, {}, r"C:\wt\a", datetime.now(timezone.utc), 1_500_000, threading.Event(), every_s=0.001,
                      records=_growing(500_000), stall=300_000, fingerprint=changing)
            req = json.loads((folder / cap.REQUEST).read_text(encoding="utf-8"))
            self.assertEqual(req["kind"], "ceiling")
            self.assertIn("1500000", cap.reason(folder))

    def test_stall_rule_skips_audit_and_reading_roles(self):
        cfg = {**cap.DEFAULTS, "enabled": True, "stall_tokens": 400_000}
        self.assertEqual(cap.stall_limit(cfg, {"mode": "code", "role": "implement"}), 400_000)
        self.assertEqual(cap.stall_limit(cfg, {"mode": "code", "role": "fix"}), 400_000)
        for spec in ({"mode": "audit", "role": "implement"}, {"mode": "code", "role": "review"},
                     {"mode": "code", "role": "analyze"}, {"mode": "code", "role": "plan"}):
            self.assertIsNone(cap.stall_limit(cfg, spec), spec)
        self.assertIsNone(cap.stall_limit({**cfg, "enabled": False}, {"mode": "code", "role": "implement"}))

    def test_start_watches_with_stall_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "job_token_cap.json").write_text(json.dumps({"enabled": True, "stall_tokens": 400_000}), encoding="utf-8")
            stop = cap.start(root, root, {"agent": "opencode", "mode": "code", "role": "implement"}, d)
            self.assertIsNotNone(stop)
            stop.set()


class FingerprintTests(unittest.TestCase):
    def test_fingerprint_follows_tracked_and_untracked_edits(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True)
            git("init", "-q")
            git("config", "user.email", "t@t")
            git("config", "user.name", "t")
            (Path(d) / "a.txt").write_text("1", encoding="utf-8")
            git("add", "a.txt")
            git("commit", "-qm", "x")
            fps = [cap.fingerprint(d)]
            self.assertEqual(cap.fingerprint(d), fps[0])
            (Path(d) / "a.txt").write_text("2", encoding="utf-8")
            fps.append(cap.fingerprint(d))
            (Path(d) / "new.txt").write_text("n", encoding="utf-8")
            fps.append(cap.fingerprint(d))
            (Path(d) / "new.txt").write_text("nn", encoding="utf-8")
            fps.append(cap.fingerprint(d))
            git("add", "-A")
            git("commit", "-qm", "y")
            fps.append(cap.fingerprint(d))
            self.assertEqual(len(set(fps)), len(fps), fps)


if __name__ == "__main__":
    unittest.main()
