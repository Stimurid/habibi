"""Owner's pin: one executor gets priority by a dashboard checkbox; slider all / not_top."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import pin
from test_executor import ExecBase


class PinTests(ExecBase):
    def pinned(self, mode="all"):
        pin.set_pin(self.root, "opencode", mode, ex.PROVIDERS)

    def v(self, **kw):
        return ex.validate(self.spec(**kw), self.root)

    def test_no_pin_changes_nothing(self):
        self.assertEqual(self.v(agent="cursor")["agent"], "cursor")

    def test_strict_pin_takes_auto_jobs_and_tells_the_caller(self):
        self.pinned()
        clean = self.v(agent="auto", kind="code", role="implement")
        self.assertEqual(clean["agent"], "opencode")
        self.assertEqual(clean["routing"]["decision"], "PINNED")
        self.assertIn("pinned_by_owner", [a["code"] for a in clean["advice"]])

    def test_named_agent_lock_is_persisted_when_the_caller_omits_it(self):
        named = self.v(agent="cursor", role="implement")
        self.assertTrue(named["agent_locked"])
        auto = self.v(agent="auto", kind="code", role="implement")
        self.assertFalse(auto["agent_locked"])
        unlocked = self.v(agent="cursor", role="implement", agent_locked=False)
        self.assertFalse(unlocked["agent_locked"])

    def test_explicit_agent_requests_are_locked_against_the_pin_by_default(self):
        # owner 2026-10-21, HUB-CODING-FLOOR-001: the pin only redirects work the
        # caller left to the router (agent=auto); a caller's own named choice is
        # left alone unless it opts out with agent_locked=false.
        self.pinned()
        for agent in ("cursor", "codex"):
            with self.subTest(agent=agent):
                clean = self.v(agent=agent, role="implement")
                self.assertEqual(clean["agent"], agent)
                self.assertIsNone(clean["routing"])
        clean = self.v(agent="cursor", role="implement", agent_locked=False)
        self.assertEqual(clean["agent"], "opencode")
        self.assertEqual(clean["routing"]["decision"], "PINNED")

    def test_strict_pin_also_takes_top_tier_work(self):
        self.pinned("all")
        clean = self.v(agent="claude", role="review", agent_locked=False, owner_approved="Pin routing fixture")
        self.assertEqual(clean["agent"], "opencode")

    def test_not_top_slider_leaves_top_tier_work_to_the_normal_algorithm(self):
        self.pinned("not_top")
        # Claude's default reviewer is still Opus; not_top leaves resolved premium work alone.
        # agent_locked=false opts each explicit request back into the pin's own
        # needs_top logic, instead of being left alone by the new default lock.
        self.assertEqual(self.v(agent="claude", role="review", agent_locked=False, owner_approved="Pin slider fixture")["agent"], "claude")
        self.assertEqual(self.v(agent="claude", role="review", model_tier="premium", agent_locked=False, owner_approved="Pin slider fixture")["agent"], "claude")
        # Codex review now defaults to Sol on the premium rung, so not_top
        # leaves it to the normal algorithm too.
        self.assertEqual(self.v(agent="codex", role="review", agent_locked=False, owner_approved="Pin slider fixture")["agent"], "codex")
        self.assertEqual(self.v(agent="claude", role="implement", model_tier="premium", agent_locked=False, owner_approved="owner trial")["agent"], "claude")
        self.assertEqual(self.v(agent="claude", role="implement", agent_locked=False, escalation_reason="jx-1: failed")["agent"], "claude")
        self.assertEqual(self.v(agent="claude", role="implement", agent_locked=False)["agent"], "opencode")         # everything else is taken

    def test_pin_ledger_error_treats_the_pinned_executor_as_exhausted(self):
        self.pinned()
        def assess(key, now=None):
            if key == "opencode":
                raise RuntimeError("ledger down")
            return ex.budget.Assessment(key, ex.budget.GREEN, "observed", .1)
        with patch.object(ex.budget, "assess", side_effect=assess):
            clean = self.v(agent="cursor", role="implement", agent_locked=False)
        self.assertEqual(clean["agent"], "cursor")

    def test_pin_never_overrides_locked_sensitive_avoid_not_ready_or_exhausted(self):
        self.pinned()
        self.assertEqual(self.v(agent="cursor", agent_locked=True)["agent"], "cursor")
        self.assertEqual(self.v(agent="cursor", agent_locked=False, avoid=["opencode"])["agent"], "cursor")
        self.assertEqual(self.v(agent="cursor", agent_locked=False, sensitive=True)["agent"], "cursor")
        self.readiness(opencode="NO_CREDENTIALS")
        self.assertEqual(self.v(agent="cursor", agent_locked=False)["agent"], "cursor")                              # pinned executor not ready: no wall
        self.readiness(opencode="PASS")
        ex.budget.record_limit_hit("opencode", "usage limit")
        self.assertEqual(self.v(agent="cursor", agent_locked=False)["agent"], "cursor")                              # exhausted: normal algorithm

    def test_a_models_name_belongs_to_the_agent_the_caller_chose(self):
        self.pinned()
        clean = self.v(agent="cursor", model="composer-2.5", role="implement", agent_locked=False)
        self.assertEqual((clean["agent"], clean["model"]), ("opencode", "minimax/MiniMax-M3.1-Flash"))

    def test_clearing_the_pin_restores_the_normal_algorithm(self):
        self.pinned()
        pin.set_pin(self.root, None, "all", ex.PROVIDERS)
        self.assertEqual(self.v(agent="cursor")["agent"], "cursor")

    def test_bad_values_are_refused(self):
        with self.assertRaises(ValueError):
            pin.set_pin(self.root, "grok", "all", ex.PROVIDERS)
        with self.assertRaises(ValueError):
            pin.set_pin(self.root, "opencode", "half", ex.PROVIDERS)



class TwoPinnedTests(PinTests):
    def two(self, mode="all"):
        pin.set_pin(self.root, ["opencode", "codex2"], mode, ex.PROVIDERS)

    def test_a_tie_goes_to_the_first_ticked_and_a_busier_one_yields(self):
        self.two()
        self.assertEqual(self.v(agent="cursor", role="implement", agent_locked=False)["agent"], "opencode")        # both empty: the first ticked
        for _ in range(2):                                                                      # opencode (cap 3) gets busy: 2 queued
            ex.submit(self.root, self.spec(agent="opencode", role="implement", agent_locked=True))
        self.assertEqual(self.v(agent="cursor", role="implement", agent_locked=False)["agent"], "codex2")           # codex2 (cap 2) has more room now

    def test_if_one_is_not_ready_or_avoided_the_other_takes_the_job(self):
        self.two()
        self.readiness(opencode="NO_CREDENTIALS", codex2="PASS")
        self.assertEqual(self.v(agent="cursor", role="implement", agent_locked=False)["agent"], "codex2")
        self.readiness(opencode="PASS", codex2="PASS")
        self.assertEqual(self.v(agent="cursor", role="implement", agent_locked=False, avoid=["opencode"])["agent"], "codex2")
        self.assertEqual(self.v(agent="cursor", role="implement", agent_locked=False, avoid=["opencode", "codex2"])["agent"], "cursor")   # neither usable: normal algorithm

    def test_a_caller_naming_one_of_the_pinned_executors_is_left_alone(self):
        self.two()
        self.assertEqual(self.v(agent="codex2", role="implement", agent_locked=False)["agent"], "codex2")

    def test_the_slider_is_shared_and_at_most_two_may_be_pinned(self):
        self.two("not_top")
        # Claude still resolves review to premium Opus; both pins share not_top.
        self.assertEqual(self.v(agent="claude", role="review", agent_locked=False, owner_approved="Shared slider fixture")["agent"], "claude")
        self.assertEqual(self.v(agent="claude", role="review", model_tier="premium", agent_locked=False, owner_approved="Shared slider fixture")["agent"], "claude")
        self.assertEqual(self.v(agent="claude", role="implement", agent_locked=False)["agent"], "opencode")
        with self.assertRaisesRegex(ValueError, "at most 2"):
            pin.set_pin(self.root, ["opencode", "codex2", "cursor"], "all", ex.PROVIDERS)

    def test_the_old_single_agent_file_still_reads(self):
        (self.root / "pin.json").write_text('{"agent": "opencode", "mode": "all"}', encoding="utf-8")
        self.assertEqual(pin.get(self.root)["agents"], ["opencode"])



class CursorAutoPinTests(PinTests):
    def test_pinning_the_auto_pool_sends_work_to_cursor_on_the_cheap_rung(self):
        pin.set_pin(self.root, ["cursor_auto"], "all", ex.PROVIDERS)
        clean = self.v(agent="codex", role="implement", model_tier="premium", agent_locked=False)
        self.assertEqual(clean["agent"], "cursor")
        self.assertEqual(clean["model_tier"], "cheap")                                            # composer's rung, but never Composer itself
        self.assertEqual(clean["model"], "auto")                                                  # the coding floor raises Composer 2.5 to Auto
        self.assertEqual(clean["routing"]["decision"], "PINNED")

    def test_a_caller_naming_cursor_is_left_alone_and_unknown_entries_are_refused(self):
        pin.set_pin(self.root, ["cursor_auto"], "all", ex.PROVIDERS)
        self.assertEqual(self.v(agent="cursor", role="review", owner_approved="Cursor auto pin fixture")["agent"], "cursor")
        with self.assertRaises(ValueError):
            pin.set_pin(self.root, ["grok_auto"], "all", ex.PROVIDERS)

    def test_a_blocked_cursor_auto_pool_is_not_pinned_to(self):
        import block
        pin.set_pin(self.root, ["cursor_auto"], "all", ex.PROVIDERS)
        block.set_blocked(self.root, ["cursor"], ex.PROVIDERS, "test")
        self.assertNotEqual(self.v(agent="codex", role="implement", agent_locked=False)["agent"], "cursor")


if __name__ == "__main__":
    unittest.main()
