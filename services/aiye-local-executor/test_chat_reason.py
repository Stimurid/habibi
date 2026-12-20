"""Soft 'why does this go to the hub' accounting: reason/source recorded, small-order hint, NO refusals."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from unittest import mock

import chat_reason as cr
import executor as ex
import jobstats
from test_executor import ExecBase


class NormalizeTests(unittest.TestCase):
    def test_known_reason_kept_unknown_becomes_other_with_original_in_note(self):
        self.assertEqual(cr.normalize_reason("Independent-Judge", " x "), ("independent_judge", "x"))
        reason, note = cr.normalize_reason("because", None)
        self.assertEqual(reason, "other")
        self.assertIn("because", note)
        self.assertEqual(cr.normalize_reason("", None), (None, None))

    def test_source_derived_from_client_unless_explicit(self):
        self.assertEqual(cr.source_of({"client": "CHATGPT"}), "chatgpt_facade")
        self.assertEqual(cr.source_of({"client": "HESTIA"}), "hestia")
        self.assertEqual(cr.source_of({"client": "CHATGPT", "order_source": "Cli"}), "cli")


class SubmitTests(ExecBase):
    def chat(self, **kw):
        return self.spec(**{"client": "CHATGPT", "agent": "claude", "prompt": "Summarise: a b c.", **kw})

    def codes(self, clean):
        return [a.get("code") for a in clean["advice"]]

    def test_reason_recorded_in_spec_and_no_hint(self):
        clean = ex.validate(self.chat(reason="parallelize", reason_note="three at once"), self.root)
        self.assertEqual((clean["order_reason"], clean["order_reason_note"], clean["order_source"]), ("parallelize", "three at once", "chatgpt_facade"))
        self.assertNotIn(cr.HINT_CODE, self.codes(clean))

    def test_small_paid_chat_order_without_reason_is_hinted_but_accepted(self):
        clean = ex.validate(self.chat(), self.root)
        self.assertIn(cr.HINT_CODE, self.codes(clean))
        jid = ex.submit(self.root, self.chat(ticket="T-1"))          # accepted, queued: no refusal
        spec = ex.json_read(ex.job_dir(self.root, jid) / "spec.json")
        self.assertEqual(spec["order_source"], "chatgpt_facade")
        self.assertIn(cr.HINT_CODE, [a.get("code") for a in spec["advice"]])

    def test_no_hint_for_other_sources_free_providers_big_or_code_orders(self):
        self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.spec(client="HESTIA", prompt="short"), self.root)))
        with mock.patch.object(ex.block, "agents", return_value=set()):
            self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.chat(agent="tyumgu"), self.root)))
        big = self.spec(client="CHATGPT", prompt="x" * 5000)
        self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(big, self.root)))
        self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.chat(kind="code"), self.root)))
        self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.chat(role="review"), self.root)))
        repo = self.chat(repo=str(self.init_repo()))
        self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(repo, self.root)))
        self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.chat(experiment="why"), self.root)))

    def test_kill_switch_and_threshold_config(self):
        with mock.patch.dict("os.environ", {"AIYE_CHAT_REASON_HINT": "off"}):
            self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.chat(), self.root)))
        with mock.patch.object(cr, "config", return_value={**cr.DEFAULTS, "small_max_prompt_chars": 5}):
            self.assertNotIn(cr.HINT_CODE, self.codes(ex.validate(self.chat(), self.root)))


class StatsTests(unittest.TestCase):
    def test_summarize_by_reason_counts_paid_and_hinted(self):
        recs = [{"agent": "claude", "client": "CHATGPT", "source": "chatgpt_facade", "reason": None, "hinted": True},
                {"agent": "tyumgu", "client": "CHATGPT", "source": "chatgpt_facade", "reason": None, "hinted": False},
                {"agent": "codex", "client": "CHATGPT", "source": None, "reason": "parallelize", "hinted": False},
                {"agent": "claude", "client": "HESTIA", "reason": None, "hinted": False}]
        rows = {(r["source"], r["reason"]): r for r in jobstats.summarize_by_reason(recs)}
        self.assertEqual(rows[("chatgpt_facade", "(none)")]["n"], 2)
        self.assertEqual(rows[("chatgpt_facade", "(none)")]["paid"], 1)
        self.assertEqual(rows[("chatgpt_facade", "(none)")]["hinted"], 1)
        self.assertEqual(rows[("chatgpt_facade", "parallelize")]["paid"], 1)   # source derived from client
        self.assertIn(("hestia", "(none)"), rows)
        self.assertIn("hinted", jobstats.format_reason_table(list(rows.values())))


if __name__ == "__main__":
    unittest.main()
