"""Hermetic token_totals tests: no account stores or running processes.

The two reports (token_totals.opencode_tokens_by_provider and token_totals.opencode_totals) must agree
for the same messages, applying the same per-job attribution rounding rule: keep floats through
accumulation, round once at the end. The previous int()-per-field truncation lost fractional tokens
even when the per-job attribution kept them, so the two reports disagreed.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
import token_totals as tt


class TokenTotalsAgreementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "opencode.db"
        con = sqlite3.connect(self.db)
        con.execute("create table session (id text, data text)")
        con.execute("create table message (id text, session_id text, time_created integer, data text)")
        con.commit()
        con.close()
        self._original_db = tt.OPENCODE_DB
        tt.OPENCODE_DB = self.db

    def tearDown(self):
        tt.OPENCODE_DB = self._original_db

    def _insert(self, mid, provider, *, inp=0, out=0, reasoning=0, write=0, read=0, cost=0.0, age_seconds=60):
        now_ms = int(time.time() * 1000)
        created = now_ms - age_seconds * 1000
        con = sqlite3.connect(self.db)
        con.execute("insert into message values (?, ?, ?, ?)",
                    (mid, None, created,
                     json.dumps({"role": "assistant", "providerID": provider, "cost": cost,
                                 "time": {"created": created},
                                 "tokens": {"input": inp, "output": out, "reasoning": reasoning,
                                            "cache": {"write": write, "read": read}}})))
        con.commit()
        con.close()

    def test_both_paths_agree_on_fractional_values(self):
        # m1: 2.25+1.25+1.25+1.25 = 6.0 -> round = 6; read = 1.5
        # m2: 3.75+0.75+0.5+2.0 = 7.0 -> round = 7; read = 2.5
        self._insert("m1", "openrouter", inp=2.25, out=1.25, reasoning=1.25, write=1.25, read=1.5, age_seconds=120)
        self._insert("m2", "openrouter", inp=3.75, out=0.75, reasoning=0.5, write=2.0, read=2.5, age_seconds=60)
        per_provider = tt.opencode_tokens_by_provider()
        windows = tt.opencode_totals()
        # All messages within 1 day, so day == week and per-provider == day for "openrouter"
        self.assertEqual(per_provider, {"openrouter": windows["day"]["tokens"]})
        self.assertEqual(windows["day"], windows["week"])
        self.assertEqual(per_provider["openrouter"], 13)
        self.assertEqual(windows["day"]["cache_read"], 4)

    def test_per_provider_returns_int_for_fractional_data(self):
        self._insert("m1", "openrouter", inp=2.25, out=1.25, reasoning=1.25, write=1.25, read=1.5)
        per_provider = tt.opencode_tokens_by_provider()
        self.assertIsInstance(per_provider["openrouter"], int)
        # 2.25+1.25+1.25+1.25 = 6.0 -> round = 6
        self.assertEqual(per_provider["openrouter"], 6)

    def test_int_values_still_match(self):
        self._insert("m1", "openrouter", inp=10, out=5, reasoning=1, write=0, read=3)
        self._insert("m2", "openrouter", inp=20, out=7, reasoning=2, write=1, read=5)
        per_provider = tt.opencode_tokens_by_provider()
        windows = tt.opencode_totals()
        self.assertEqual(per_provider, {"openrouter": windows["day"]["tokens"]})
        # 10+5+1+0 = 16; 20+7+2+1 = 30; sum = 46
        self.assertEqual(per_provider["openrouter"], 46)
        self.assertEqual(windows["day"]["cache_read"], 8)
        self.assertEqual(windows["day"]["tokens"], 46)
        self.assertEqual(windows["day"]["messages"], 2)

    def test_string_fractional_field_parsed_as_float(self):
        # json.loads can hand us strings for token fields; per-job attribution parses these as floats.
        now_ms = int(time.time() * 1000)
        created = now_ms - 60000
        con = sqlite3.connect(self.db)
        con.execute("insert into message values (?, ?, ?, ?)",
                    ("m1", None, created,
                     json.dumps({"role": "assistant", "providerID": "openrouter", "cost": 0.0,
                                 "time": {"created": created},
                                 "tokens": {"input": "2.25", "output": "1.25", "reasoning": "1.25",
                                            "cache": {"write": "1.25", "read": "1.5"}}})))
        con.commit()
        con.close()
        per_provider = tt.opencode_tokens_by_provider()
        windows = tt.opencode_totals()
        # Sum = 2.25+1.25+1.25+1.25 = 6.0 -> round = 6
        self.assertEqual(per_provider, {"openrouter": windows["day"]["tokens"]})
        self.assertEqual(per_provider["openrouter"], 6)

    def test_sum_of_fractions_can_round_up_where_truncation_cannot(self):
        # Each field alone would truncate to 0 under the old int()-per-field path; the summed
        # total round to 3 (0.7*4 = 2.8) only when the per-field fraction is preserved.
        self._insert("m1", "openrouter", inp=0.7, out=0.7, reasoning=0.7, write=0.7, read=0.5)
        per_provider = tt.opencode_tokens_by_provider()
        windows = tt.opencode_totals()
        self.assertEqual(per_provider["openrouter"], 3)
        self.assertEqual(windows["day"]["tokens"], 3)
        self.assertEqual(per_provider["openrouter"], windows["day"]["tokens"])
        self.assertEqual(windows["day"]["cache_read"], 0)  # int(0.5) == 0; the sum is < 1, so round-down

    def test_multiple_providers_each_aggregated(self):
        self._insert("m1", "openrouter", inp=1.5, out=2.5, reasoning=0.5, write=0.5, read=3.5)
        self._insert("m2", "anthropic", inp=2.25, out=1.25, reasoning=0.25, write=0.25, read=1.5)
        per_provider = tt.opencode_tokens_by_provider()
        windows = tt.opencode_totals()
        # Both providers, all messages within the day window
        # openrouter: 1.5+2.5+0.5+0.5 = 5.0 -> 5
        # anthropic: 2.25+1.25+0.25+0.25 = 4.0 -> 4
        self.assertEqual(per_provider, {"openrouter": 5, "anthropic": 4})
        self.assertEqual(windows["day"]["tokens"], 9)
        self.assertEqual(windows["day"]["cache_read"], 5)
        # day == week because all messages are within the day window
        self.assertEqual(windows["day"]["tokens"], windows["week"]["tokens"])


if __name__ == "__main__":
    unittest.main()

class LocalTokens(unittest.TestCase):
    def test_local_receipts_counted_others_ignored(self):
        import tempfile, json
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
        import token_totals
        with tempfile.TemporaryDirectory() as d:
            for name, rec in (("jx-a", {"agent": "local", "tokens": {"input": 10, "output": 5, "cache": 999}}),
                              ("jx-b", {"agent": "local", "usage_tokens": 7}),
                              ("jx-c", {"agent": "codex", "tokens": {"input": 100, "output": 100}})):
                (Path(d) / "jobs" / name).mkdir(parents=True)
                (Path(d) / "jobs" / name / "receipt.json").write_text(json.dumps(rec, indent=2), encoding="utf-8")
            self.assertEqual(token_totals.local_tokens(Path(d)), 22)
