"""A provider that failed for its own reasons rests: routing skips it, a named agent is not silently replaced (2026-12-18)."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import time
from test_executor import ExecBase
import executor as ex
import provider_cooldown as pc

NET = {"class": "agent_error", "autorepair": "retry_next_provider", "outcome": "recoverable_technical",
       "evidence": "upstream timeout after 120.0s: URLError"}


class CooldownTests(ExecBase):
    def test_mark_expire_clear_and_atomic_file(self):
        pc.mark(self.root, "mai", "network: x", "jx-1", 60, now=1000)
        self.assertIn("mai", pc.active(self.root, now=1030))
        self.assertNotIn("mai", pc.active(self.root, now=1061))
        pc.mark(self.root, "tyumgu", "auth", "jx-2", None, now=1000)
        self.assertIn("tyumgu", pc.active(self.root, now=10 ** 10))     # until cleared
        self.assertTrue(pc.clear(self.root, "tyumgu"))
        self.assertFalse(pc.clear(self.root, "tyumgu"))
        self.assertEqual(list((self.root / "state").glob("*.tmp")), [])

    def test_trigger_only_for_provider_failures(self):
        self.assertEqual(pc.trigger(NET)[0], pc.NETWORK_SECONDS)
        self.assertIsNone(pc.trigger(NET | {"evidence": "AssertionError in test_x"}))
        self.assertIsNone(pc.trigger({"class": "timeout", "evidence": "hit the 900s wall-clock limit, URLError in log"}))
        self.assertIsNone(pc.trigger({"class": "agent_error", "evidence": "HTTP 401 Unauthorized"})[0])

    def test_cooldown_makes_provider_not_ready_until_it_expires(self):
        self.assertNotIn("mai", ex.not_ready_providers(self.root))
        pc.mark(self.root, "mai", "network", "jx-1", 600)
        self.assertIn("mai", ex.not_ready_providers(self.root))
        pc.mark(self.root, "mai", "network", "jx-1", 600, now=time.time() - 1200)    # an old mark has expired
        self.assertNotIn("mai", ex.not_ready_providers(self.root))

    def test_route_skips_provider_in_cooldown(self):
        pc.mark(self.root, "opencode", "network", "jx-1", 600)
        r = ex.route({"kind": "code", "mode": "audit", "role": "analyze", "prompt_chars": 100}, self.root)
        self.assertNotEqual(r["agent"], "opencode")
        self.assertIn("opencode", r["skipped_not_ready"])

    def test_named_agent_failure_is_not_retried_elsewhere(self):
        jid = ex.submit(self.root, self.spec(agent="codex", kind="unknown"))
        folder = ex.job_dir(self.root, jid)
        spec = {**ex.json_read(folder / "spec.json"), "agent_locked": True}
        self.assertIsNone(ex.autorepair(self.root, jid, folder, spec, NET))
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), 1)

    def test_auto_job_retry_avoids_failed_provider(self):
        jid = ex.submit(self.root, self.spec(agent="auto", kind="unknown"))
        folder = ex.job_dir(self.root, jid)
        spec = ex.json_read(folder / "spec.json")
        failed = spec["agent"]
        pc.mark(self.root, failed, "network", jid, 600)
        child = ex.autorepair(self.root, jid, folder, {**spec, "agent_locked": False}, NET)
        self.assertTrue(child)
        self.assertNotEqual(ex.json_read(ex.job_dir(self.root, child) / "spec.json")["agent"], failed)

    def test_dashboard_data_carries_cooldown(self):
        import dashboard
        pc.mark(self.root, "mai", "network", "jx-1", 600)
        self.assertIn("mai", dashboard.provider_cooldown.view(self.root))


if __name__ == "__main__":
    import unittest
    unittest.main()
