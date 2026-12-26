"""A provider whose server does not answer is NOT READY until it answers again (owner 2026-10-14)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os as _os
import tempfile
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import evolution_cycle
import executor as ex
import reachability as rc
from test_executor import isolate_budget


class ReachabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        ex.root_init(self.root)
        isolate_budget(self, self.root)
        # These tests are about REACHABILITY, not about the owner's gate: they must not read the real C:\\AI\\llm\\provider-gates.json (with the gate
        # closed on this machine the submit raised BLOCKED_BY_OWNER before PROVIDER_UNREACHABLE and the suite failed). A temporary gates file with
        # the gate OPEN isolates them from the machine's state.
        import json
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from aorus_llm import gates as _gates
        gates_file = self.root / "provider-gates.json"
        gates_file.write_text(json.dumps({"tyumgu": {"open": True, "expires_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")}}),
                              encoding="utf-8")
        patcher = patch.object(_gates, "GATES_FILE", gates_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.flips = []
        self.on_change = lambda name, ok, detail: self.flips.append((name, ok))

    def test_lapsed_plan_is_ignored_and_rechecked_hourly(self):
        """Owner 2026-11-09: Cursor fell to the Free tier -> no work for it; the hourly probe puts it back when it is paid again."""
        tier = {"ok": False}
        calls = []
        def probe():
            calls.append(1)
            return tier["ok"], "cursor subscription tier: " + ("Pro" if tier["ok"] else "Free")
        with patch.object(rc, "plan_probes", return_value={"cursor": probe}), patch.object(rc, "endpoints", return_value={}):
            t0 = time.time()
            rc.refresh(self.root, on_change=self.on_change, now=t0)
            self.assertIn("cursor", rc.unreachable(self.root, now=t0 + 5))
            self.assertIn("cursor", ex.not_ready_providers(self.root))
            rc.refresh(self.root, on_change=self.on_change, now=t0 + 1800)       # inside the hour: no new probe
            self.assertEqual(len(calls), 1)
            self.assertIn("cursor", rc.unreachable(self.root, now=t0 + 1800))    # a 30-minute-old reading still counts (not the 15-minute one)
            tier["ok"] = True
            rc.refresh(self.root, on_change=self.on_change, now=t0 + 3700)       # the hour is up: probe again, provider is back
            self.assertEqual(len(calls), 2)
            self.assertNotIn("cursor", rc.unreachable(self.root, now=t0 + 3705))

    def test_plan_failure_message_marks_provider_unavailable(self):
        self.assertTrue(rc.PLAN_FAILURE.search("ActionRequiredError: Model unavailable on Free Free includes Grok 4.7"))
        rc.mark_plan_unavailable(self.root, "cursor", "Model unavailable on Free", on_change=self.on_change)
        self.assertIn("cursor", rc.unreachable(self.root))
        self.assertTrue(rc.read(self.root)["providers"]["cursor"]["plan"])

    def down(self, url):
        return False, "did not answer"

    def up(self, url):
        return True, "answered"

    def test_tcp_listener_closed_port_cache_and_kill_switch(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            url = f"http://127.0.0.1:{port}/v1"
            self.assertTrue(rc.probe(url, timeout=0.2)[0])
        self.assertFalse(rc.probe(url, timeout=0.2)[0])
        with patch.object(rc, "endpoints", return_value={"tyumgu": url}):
            data = rc.refresh(self.root, force=True)
            self.assertFalse(data["providers"]["tyumgu"]["ok"])
            self.assertIn("tyumgu", ex.not_ready_providers(self.root))
            rc.refresh(self.root, probe_fn=lambda _: (_ for _ in ()).throw(AssertionError("cache should avoid probe")),
                       now=time.time() + 30)
            with patch.dict(_os.environ, {"AIYE_REACHABILITY": "off"}):
                self.assertNotIn("tyumgu", ex.not_ready_providers(self.root))
                self.assertEqual(rc.health(self.root, "tyumgu"), [])

    def test_blocked_dns_resolution_does_not_block_probe_caller(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked_resolver(*args, **kwargs):
            entered.set()
            release.wait(2)
            raise socket.gaierror("test resolver released")

        try:
            with patch.object(socket, "getaddrinfo", side_effect=blocked_resolver):
                started = time.monotonic()
                ok, detail = rc.probe("https://unresolved.example", timeout=0.05)
                elapsed = time.monotonic() - started
                self.assertTrue(entered.wait(0.5))
                self.assertFalse(ok)
                self.assertIn("timed out", detail)
                self.assertLess(elapsed, 0.5)
        finally:
            release.set()

    def test_slow_refresh_failure_cannot_replace_newer_check_now_success(self):
        entered = threading.Event()
        release = threading.Event()
        recovered = threading.Event()

        def slow_failure(_):
            entered.set()
            self.assertTrue(release.wait(2))
            return False, "old failure"

        def on_change(name, ok, detail):
            self.on_change(name, ok, detail)
            if name == "tyumgu" and ok:
                recovered.set()

        with patch.object(rc, "endpoints", return_value={"tyumgu": "https://example.test"}):
            rc.refresh(self.root, probe_fn=self.down, force=True)
            worker = threading.Thread(target=lambda: rc.refresh(self.root, probe_fn=slow_failure, force=True,
                                                                 on_change=on_change))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                rc.check_now(self.root, "tyumgu", probe_fn=self.up, on_change=on_change)
                self.assertTrue(recovered.wait(2))
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(rc.read(self.root)["providers"]["tyumgu"]["ok"])
        self.assertEqual(self.flips, [("tyumgu", True)])

    def test_a_dead_server_makes_the_provider_not_ready_and_a_live_one_ready_again(self):
        rc.refresh(self.root, probe_fn=self.down, force=True, on_change=self.on_change)
        self.assertIn("tyumgu", rc.unreachable(self.root))
        self.assertIn("tyumgu", ex.not_ready_providers(self.root))
        t = time.time() + 400                                              # the next phone call, 5+ minutes later
        rc.refresh(self.root, probe_fn=self.up, on_change=self.on_change, now=t)
        self.assertNotIn("tyumgu", rc.unreachable(self.root, now=t))
        self.assertIn(("tyumgu", True), self.flips)

    def test_a_healthy_server_is_probed_every_half_hour_a_dead_one_every_five_minutes(self):
        calls = []
        up = {"v": True}
        def counting(url):
            calls.append(url)
            return up["v"], "ok" if up["v"] else "down"
        rc.refresh(self.root, probe_fn=counting, force=True)
        n = len(calls)
        rc.refresh(self.root, probe_fn=counting, now=time.time() + 1700)
        self.assertEqual(len(calls), n)                                   # healthy: not asked again before 30 min
        up["v"] = False
        rc.refresh(self.root, probe_fn=counting, now=time.time() + 1810)
        self.assertEqual(len(calls), 2 * n)
        rc.refresh(self.root, probe_fn=counting, now=time.time() + 1810 + 200)
        self.assertEqual(len(calls), 2 * n)                               # dead: not before 5 min
        rc.refresh(self.root, probe_fn=counting, now=time.time() + 1810 + 320)
        self.assertEqual(len(calls), 3 * n)

    def test_probing_is_cached_between_probes(self):
        calls = []
        def counting(url):
            calls.append(url)
            return True, "ok"
        rc.refresh(self.root, probe_fn=counting, force=True)
        n = len(calls)
        rc.refresh(self.root, probe_fn=counting, now=time.time() + 30)
        self.assertEqual(len(calls), n)
        rc.refresh(self.root, probe_fn=counting, now=time.time() + 1810)
        self.assertEqual(len(calls), 2 * n)

    def test_the_dashboard_says_the_gate_is_broken(self):
        rc.refresh(self.root, probe_fn=self.down, force=True)
        h = rc.health(self.root, "tyumgu")
        self.assertEqual(h[0]["code"], "unreachable")
        self.assertTrue(h[0]["text"].startswith("unreachable"))
        self.assertEqual(rc.health(self.root, "claude"), [])

    def test_an_explicit_submit_to_a_dead_server_is_refused_and_auto_routing_skips_it(self):
        rc.refresh(self.root, probe_fn=self.down, force=True)
        # The real owner gate may be closed on this host. Isolate reachability
        # so that its error is checked without changing gate policy.
        with patch.object(ex.block, "closed_gates", return_value=set()):
            with self.assertRaisesRegex(ValueError, "PROVIDER_UNREACHABLE"):
                ex.validate({"agent": "tyumgu", "prompt": "x", "kind": "reasoning", "mode": "audit"}, self.root)
        blocked = ex.not_ready_providers(self.root)
        self.assertIn("tyumgu", blocked)

    def test_an_old_reading_is_not_trusted(self):
        rc.refresh(self.root, probe_fn=self.down, force=True)
        self.assertEqual(rc.unreachable(self.root, now=time.time() + rc.STALE_AFTER + 10), {})   # the supervisor that wrote it is gone

    def test_recovery_forgives_the_cases_that_were_told_to_avoid_the_provider(self):
        source = {"job_id": "jx-s", "ticket": "HUB-T", "agent": "codex", "model": "m", "role": "implement", "repo": str(self.root / "r"), "prompt": "x"}
        cid = evolution_cycle.observe(self.root, "jx-s", source, {"class": "agent_error", "evidence": "x"})
        case = evolution_cycle.read(evolution_cycle.case_path(self.root, cid))
        case["avoid"] = ["tyumgu", "opencode"]
        evolution_cycle.write(evolution_cycle.case_path(self.root, cid), case)
        ex.provider_change(self.root)("tyumgu", True, "answered")
        self.assertEqual(evolution_cycle.read(evolution_cycle.case_path(self.root, cid))["avoid"], ["opencode"])


if __name__ == "__main__":
    unittest.main()
