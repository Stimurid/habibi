"""The 5% reserve counted with the jobs already running (owner 2026-12-02; codex2 hit 100% on 2026-12-01)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inflight_reserve as ir  # noqa: E402

NOW = time.time()
RESERVE = lambda provider, window: 0.05  # noqa: E731


def iso(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat()


def windows(used, window=300):
    return lambda provider: [{"window_minutes": window, "used_fraction": used}, {"window_minutes": 10080, "used_fraction": 0.5}]


def codex2(**extra):
    return {"agent": "codex2", **extra}


class InflightReserveTests(unittest.TestCase):
    def test_an_idle_provider_far_from_the_line_starts(self):
        self.assertIsNone(ir.verdict(codex2(), [], windows(0.40), RESERVE, NOW))

    def test_the_two_jobs_of_2026_12_01_would_not_both_have_started(self):
        # 22:25: observed 0.71, the first fix job is not running yet -> it fits (0.71 + 0.13 = 0.84 <= 0.95) ...
        self.assertIsNone(ir.verdict(codex2(), [], windows(0.71), RESERVE, NOW))
        # ... but with it just started the second one does not: 0.71 + 0.13 still owed + 0.13 = 0.97 > 0.95
        running = [(iso(5), codex2())]
        wait = ir.verdict(codex2(), running, windows(0.71), RESERVE, NOW)
        self.assertIsNotNone(wait)
        self.assertIn("BUDGET_INFLIGHT_WAIT", wait["wait"])
        self.assertAlmostEqual(wait["projected"], 0.71 + 0.13 * (1 - 5 / 600) + 0.13, places=3)

    def test_a_job_that_has_nearly_finished_drawing_owes_little(self):
        running = [(iso(590), codex2())]
        self.assertIsNone(ir.verdict(codex2(), running, windows(0.75), RESERVE, NOW))     # 0.75 + ~0 + 0.13 = 0.88

    def test_more_headroom_lets_more_jobs_run_at_once(self):
        fits = []
        for used in (0.10, 0.40, 0.70):
            running, n = [], 0
            while ir.verdict(codex2(), running, windows(used), RESERVE, NOW) is None and n < 20:
                running.append((iso(1), codex2()))
                n += 1
            fits.append(n)
        self.assertEqual(fits, sorted(fits, reverse=True))
        self.assertGreater(fits[0], fits[2])
        self.assertLessEqual(fits[0] * 0.13 + 0.10, 0.95 + 0.13)      # never plans past the line by more than one job's draw

    def test_other_providers_jobs_do_not_count(self):
        running = [(iso(5), {"agent": "codex"}), (iso(5), {"agent": "cursor"})]
        self.assertIsNone(ir.verdict(codex2(), running, windows(0.71), RESERVE, NOW))

    def test_the_minimax_plan_is_gated_by_model_and_its_jobs_draw_over_half_an_hour(self):
        mm = {"agent": "opencode", "model": "minimax/MiniMax-M3"}
        local_qwen = {"agent": "opencode", "model": "local/qwen4-35b-a3b"}
        # 2026-12-03: window at 83%, three MiniMax jobs running for 5-20 minutes: the new one must wait (it died of quota at 100%)
        running = [(iso(300), mm), (iso(900), mm), (iso(1200), mm)]
        wait = ir.verdict(mm, running, windows(0.83), RESERVE, NOW)
        self.assertIsNotNone(wait)
        self.assertIn("opencode", wait["wait"])
        # the local Qwen model is not on that plan: neither gated nor counted
        self.assertIsNone(ir.verdict(local_qwen, running, windows(0.83), RESERVE, NOW))
        self.assertIsNone(ir.verdict(mm, [(iso(300), local_qwen)] * 3, windows(0.83), RESERVE, NOW))
        # an idle plan far from the line starts
        self.assertIsNone(ir.verdict(mm, [], windows(0.40), RESERVE, NOW))

    def test_unwatched_provider_remote_host_and_missing_reading_are_left_alone(self):
        self.assertIsNone(ir.verdict({"agent": "cursor"}, [], windows(0.99), RESERVE, NOW))
        self.assertIsNone(ir.verdict(codex2(host="lenovo"), [], windows(0.99), RESERVE, NOW))
        self.assertIsNone(ir.verdict(codex2(), [], lambda p: [], RESERVE, NOW))
        self.assertIsNone(ir.verdict(codex2(), [], lambda p: (_ for _ in ()).throw(RuntimeError("no ledger")), RESERVE, NOW))
        self.assertIsNone(ir.verdict(codex2(), [], windows(0.99, window=10080), RESERVE, NOW))   # no 5h reading: weekly is not this gate's window

    def test_unknown_start_time_counts_as_just_started(self):
        running = [(None, codex2())]
        self.assertIsNotNone(ir.verdict(codex2(), running, windows(0.71), RESERVE, NOW))

    def test_the_reserve_of_the_provider_moves_the_line(self):
        self.assertIsNotNone(ir.verdict(codex2(), [], windows(0.80), lambda p, w: 0.30, NOW))   # line 0.70
        self.assertIsNone(ir.verdict(codex2(), [], windows(0.80), RESERVE, NOW))                # line 0.95

    def test_config_file_overrides_draw_and_kill_switch(self):
        with mock.patch.object(ir, "CONFIG_PATH", Path(__file__).with_name("does-not-exist.json")):
            self.assertEqual(ir.config()["providers"]["codex2"]["draw"], 0.13)
        with mock.patch.dict(os.environ, {"AIYE_INFLIGHT_RESERVE": "off"}):
            self.assertIsNone(ir.verdict(codex2(), [(iso(1), codex2())], windows(0.90), RESERVE, NOW))


if __name__ == "__main__":
    unittest.main()
