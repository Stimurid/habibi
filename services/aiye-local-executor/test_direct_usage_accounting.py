"""HUB-MAI-EXPAND-001 milestone 1: count DIRECT tokens from direct_usage.jsonl.

Matching is by job id only. A row without a matching job stays unknown; time overlap
never becomes a guess. Ledger and receipt writes are idempotent.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import dashboard
import direct_usage as du
import executor as ex
import job_attribution as ja
import token_totals as tt

BASE = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)


def _row(job, agent="mai", model="mai/qwen3.8-flash-next", inp=107, out=98, at=None, **extra):
    rec = {"at_ms": int((at or BASE).timestamp() * 1000), "agent": agent, "model": model,
           "job": job, "seconds": 1.2, "cost_usd": 0.0, "input": inp, "output": out,
           "cache_read": 0, "cache_write": 0}
    rec.update(extra)
    return rec


class DirectUsageAttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()

    def _job(self, jid, agent="mai", start=0, end=60):
        folder = self.root / "jobs" / jid
        folder.mkdir()
        (folder / "spec.json").write_text(json.dumps({"agent": agent, "ticket": "HUB-MAI-EXPAND-001"}))
        (folder / "receipt.json").write_text(json.dumps({
            "job_id": jid, "agent": agent,
            "started_at": (BASE + timedelta(seconds=start)).isoformat(),
            "ended_at": (BASE + timedelta(seconds=end)).isoformat(),
        }))
        return folder

    def _ledger(self, *rows):
        (self.root / "direct_usage.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_measured_receipt_tokens_match_the_job_id_row(self):
        self._job("jx-mai-1")
        self._ledger(_row("jx-mai-1", inp=10774, out=9824))
        tokens = ja.usage_for_job(self.root, "jx-mai-1", claude_dir=self.root / "no-claude",
                                  opencode_db=self.root / "absent.db")
        self.assertEqual((tokens["input"], tokens["output"], tokens["source"]),
                         (10774, 9824, "measured"))
        self.assertEqual(tokens["provenance"], ["direct_usage:jx-mai-1"])

    def test_a_job_without_a_matching_row_stays_unknown_even_when_time_overlaps(self):
        self._job("jx-orphan", start=0, end=120)
        other_at = BASE + timedelta(seconds=30)
        self._ledger(_row("jx-someone-else", inp=999, out=111, at=other_at))
        tokens = ja.usage_for_job(self.root, "jx-orphan", claude_dir=self.root / "no-claude",
                                  opencode_db=self.root / "absent.db")
        self.assertEqual(tokens["source"], "unknown")
        self.assertEqual((tokens["input"], tokens["output"]), (0, 0))

    def test_openrouter_and_anthropic_direct_rows_are_measured_the_same_way(self):
        for agent, jid, inp, out in (("openrouter", "jx-or-1", 12, 8),
                                     ("anthropic", "jx-an-1", 40, 15)):
            self._job(jid, agent=agent)
            self._ledger(_row(jid, agent=agent, model=f"{agent}/x", inp=inp, out=out))
            tokens = ja.usage_for_job(self.root, jid, claude_dir=self.root / "no-claude",
                                      opencode_db=self.root / "absent.db")
            self.assertEqual((tokens["input"], tokens["output"], tokens["source"], tokens["provenance"]),
                             (inp, out, "measured", [f"direct_usage:{jid}"]))
            (self.root / "direct_usage.jsonl").unlink()


class DirectUsageLedgerTests(ExecBase):
    def _write_job(self, jid, agent="mai", model="mai/qwen3.8-flash-next"):
        folder = self.root / "jobs" / jid
        folder.mkdir(parents=True)
        spec = {"job_id": jid, "agent": agent, "model": model, "mode": "audit", "kind": "classification"}
        (folder / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        (folder / "receipt.json").write_text(json.dumps({
            "job_id": jid, "agent": agent, "started_at": BASE.isoformat(),
            "ended_at": (BASE + timedelta(seconds=20)).isoformat(),
        }), encoding="utf-8")
        (folder / "stdout.log").write_text("ok\n", encoding="utf-8")
        (folder / "stderr.log").write_text("", encoding="utf-8")
        return folder, spec

    def test_finalize_records_direct_tokens_once(self):
        folder, spec = self._write_job("jx-mai-acc")
        (self.root / "direct_usage.jsonl").write_text(
            json.dumps(_row("jx-mai-acc", inp=12, out=10)) + "\n", encoding="utf-8")
        ex.finalize_accounting(folder, spec, "SUCCEEDED", 0, 1.5)
        first = [e for e in ex.budget.events("mai") if e.get("type") == "usage" and e.get("ref") == "jx-mai-acc"]
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["tokens"], 22)
        self.assertEqual(first[0]["source"], "direct_usage")
        ex.finalize_accounting(folder, spec, "SUCCEEDED", 0, 1.5)
        again = [e for e in ex.budget.events("mai") if e.get("type") == "usage" and e.get("ref") == "jx-mai-acc"]
        self.assertEqual(len(again), 1)

    def test_backfill_is_idempotent_and_covers_openrouter_and_anthropic(self):
        rows = [
            _row("jx-mai-b", inp=5, out=7),
            _row("jx-or-b", agent="openrouter", model="openrouter/x", inp=3, out=1),
            _row("jx-an-b", agent="anthropic", model="anthropic/claude-sonnet-5-5", inp=9, out=2),
            _row(None, inp=100, out=100),  # no job id: ignored
        ]
        (self.root / "direct_usage.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        for jid, agent in (("jx-mai-b", "mai"), ("jx-or-b", "openrouter"), ("jx-an-b", "anthropic")):
            self._write_job(jid, agent=agent)
        first = du.backfill(self.root)
        second = du.backfill(self.root)
        self.assertGreaterEqual(first["receipts"], 3)
        self.assertEqual(second["receipts"], 0)
        self.assertEqual(second["ledger"], 0)
        rec = json.loads((self.root / "jobs" / "jx-mai-b" / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["tokens"]["source"], "measured")
        self.assertEqual(rec["tokens"]["provenance"], ["direct_usage:jx-mai-b"])
        self.assertEqual(len([e for e in ex.budget.events("mai") if e.get("ref") == "jx-mai-b"]), 1)
        self.assertEqual(len([e for e in ex.budget.events("openrouter") if e.get("ref") == "jx-or-b"]), 1)
        self.assertEqual(len([e for e in ex.budget.events("anthropic") if e.get("ref") == "jx-an-b"]), 1)

    def test_panel_tokens_mai_and_qwen_mai_cycle_row_match_direct_usage(self):
        now = datetime.now(timezone.utc)
        (self.root / "direct_usage.jsonl").write_text(
            json.dumps(_row("jx-mai-panel", inp=40, out=10, at=now - timedelta(hours=1))) + "\n",
            encoding="utf-8")
        self._write_job("jx-mai-panel")
        du.backfill(self.root)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
        import limits_collect
        with patch.object(tt, "opencode_tokens_by_provider", return_value={}):
            cycles = limits_collect.collect_cycles(self.root / "direct_usage.jsonl")
        self.assertEqual(cycles["qwen_mai"], 50)
        data = dashboard.data(self.root)
        self.assertEqual(data["tokens"]["mai"]["day"], 50)
        row = next(l for l in data["limits"] if l["provider"] == "qwen_mai")
        self.assertEqual(row["name"], "Qwen МАИ")
        self.assertEqual(row["windows"][0]["cum"], 50)
        self.assertGreater(row["windows"][0]["used_fraction"], 0)


class DirectTokensHelperTests(unittest.TestCase):
    def test_direct_tokens_by_agent_sums_input_output_and_cache_write(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ledger = Path(tmp.name) / "direct_usage.jsonl"
        now_ms = int(time.time() * 1000)
        ledger.write_text(
            json.dumps({"at_ms": now_ms, "agent": "mai", "input": 10, "output": 5, "cache_write": 2}) + "\n"
            + json.dumps({"at_ms": now_ms, "agent": "mai", "input": 1, "output": 1, "cache_write": 0}) + "\n"
            + json.dumps({"at_ms": now_ms, "agent": "openrouter", "input": 3, "output": 0, "cache_write": 0}) + "\n",
            encoding="utf-8")
        self.assertEqual(tt.direct_tokens_by_agent(ledger), {"mai": 19, "openrouter": 3})


if __name__ == "__main__":
    unittest.main()
