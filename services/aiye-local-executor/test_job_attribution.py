"""Hermetic usage attribution tests: no account stores or running processes."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import job_attribution as ja


BASE = datetime(2026, 10, 18, tzinfo=timezone.utc)


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.claude = self.root / "claude"
        self.claude.mkdir()
        self.db = self.root / "opencode.db"
        con = sqlite3.connect(self.db)
        con.execute("create table session (id text, data text)")
        con.execute("create table message (id text, session_id text, time_created integer, data text)")
        con.commit()
        con.close()

    def job(self, jid, agent, start=0, end=60, workspace=None):
        folder = self.root / "jobs" / jid
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({"agent": agent, "ticket": "HUB-6"}))
        (folder / "receipt.json").write_text(json.dumps({"job_id": jid, "agent": agent,
            "started_at": (BASE + timedelta(seconds=start)).isoformat(),
            "ended_at": (BASE + timedelta(seconds=end)).isoformat(), "workspace": workspace}))

    def claude_record(self, at, cwd=None, amount=100, uuid="one", output=20, creation=5, read=7):
        row = {"type": "assistant", "timestamp": (BASE + timedelta(seconds=at)).isoformat(),
               "cwd": cwd, "uuid": uuid, "message": {"usage": {"input_tokens": amount,
               "output_tokens": output, "cache_creation_input_tokens": creation, "cache_read_input_tokens": read}}}
        with (self.claude / "session.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def opencode_record(self, at, workspace, mid="m1", *, input=30, output=10, reasoning=3, write=2, read=9):
        con = sqlite3.connect(self.db)
        sid = f"session-{mid}"
        con.execute("insert into session values (?, ?)", (sid, json.dumps({"directory": workspace})))
        con.execute("insert into message values (?, ?, ?, ?)", (mid, sid, int((BASE + timedelta(seconds=at)).timestamp() * 1000),
                    json.dumps({"role": "assistant", "tokens": {"input": input, "output": output,
                                "reasoning": reasoning, "cache": {"write": write, "read": read}}})))
        con.commit()
        con.close()

    def usage(self, cursor=None, cursor_window=None):
        return ja.usage_by_job(self.root, 1, now=BASE + timedelta(hours=1), claude_dir=self.claude,
                               opencode_db=self.db, cursor_total=cursor, cursor_window=cursor_window)

    def window(self):
        end = BASE + timedelta(hours=1)
        return {"start": (end - timedelta(days=1)).isoformat(), "end": end.isoformat()}

    def test_measured_by_workspace_and_reconciliation(self):
        self.job("jx-a", "claude", workspace="C:/work/a")
        self.claude_record(10, cwd="C:/work/a")
        result = self.usage(cursor=50, cursor_window=self.window())
        token = result["jobs"][0]["tokens"]
        self.assertEqual((token["input"], token["output"], token["cache"], token["source"]),
                         (105, 20, 7, "measured"))
        self.assertEqual(result["unattributed"], {"claude": 0, "opencode": 0, "cursor": 50})

    def test_estimated_when_only_one_window_matches(self):
        self.job("jx-a", "claude")
        self.claude_record(10)
        self.assertEqual(self.usage()["jobs"][0]["tokens"]["source"], "estimated")

    def test_overlaps_split_once_by_duration(self):
        self.job("jx-a", "claude", start=0, end=60)
        self.job("jx-b", "claude", start=0, end=30)
        self.claude_record(10)
        result = self.usage()
        amounts = [r["tokens"]["input"] + r["tokens"]["output"] for r in result["jobs"]]
        self.assertEqual(sum(amounts), 125)
        self.assertEqual(sorted(amounts), [42, 83])
        self.assertTrue(all(r["tokens"]["source"] == "estimated" for r in result["jobs"]))

    def test_float_counts_round_half_even_and_split_without_loss(self):
        jobs = [{"job_id": jid, "agent": "claude", "start": BASE,
                 "end": BASE + timedelta(seconds=duration)}
                for jid, duration in (("jx-a", 60), ("jx-b", 30))]
        record = {"agent": "claude", "at": BASE + timedelta(seconds=10),
                  "input": 10.5, "output": 5.5, "cache": 2.5, "provenance": "float-row"}
        result = ja.attribute(jobs, [record], {"claude": 20.5})
        tokens = {row["job_id"]: row["tokens"] for row in result["jobs"]}
        self.assertEqual([(tokens[jid]["input"], tokens[jid]["output"], tokens[jid]["cache"])
                          for jid in ("jx-a", "jx-b")], [(7, 4, 1), (3, 2, 1)])
        self.assertEqual(result["account_totals"]["claude"], 20)
        self.assertEqual(result["unattributed"]["claude"], 4)

    def test_fractional_source_counts_survive_ingestion(self):
        self.job("jx-claude", "claude", workspace="C:/work/claude")
        self.job("jx-open", "opencode", workspace="C:/work/open")
        self.claude_record(10, cwd="C:/work/claude", amount=2.25, output=2.5,
                           creation=1.25, read=1.5)
        self.opencode_record(10, "C:/work/open", input=2.25, output=1.25,
                             reasoning=1.25, write=1.25, read=1.5)
        result = self.usage()
        tokens = {row["agent"]: row["tokens"] for row in result["jobs"]}
        for agent in ("claude", "opencode"):
            self.assertEqual((tokens[agent]["input"], tokens[agent]["output"], tokens[agent]["cache"]),
                             (4, 2, 2))
            self.assertEqual(tokens[agent]["source"], "measured")
        self.assertEqual(result["unattributed"], {"claude": 0, "opencode": 0})

    def test_unknown_and_unattributed(self):
        self.job("jx-a", "claude", start=0, end=5)
        self.claude_record(10)
        result = self.usage()
        self.assertEqual(result["jobs"][0]["tokens"]["source"], "unknown")
        self.assertEqual(result["unattributed"]["claude"], 125)

    def test_opencode_session_measured(self):
        self.job("jx-a", "opencode", workspace="C:/work/a")
        self.opencode_record(10, "C:/work/a")
        token = self.usage()["jobs"][0]["tokens"]
        self.assertEqual((token["input"], token["output"], token["cache"], token["source"]),
                         (32, 13, 9, "measured"))

    def test_opencode_backed_agents_in_report_and_completion(self):
        for index, agent in enumerate(("openrouter", "tyumgu", "anthropic")):
            self.job(f"jx-{agent}", agent, start=index * 120, end=index * 120 + 60,
                     workspace=f"C:/work/{agent}")
            self.opencode_record(index * 120 + 10, f"C:/work/{agent}", mid=f"m-{agent}")
        result = self.usage()
        self.assertEqual(result["unattributed"]["opencode"], 0)
        start_by_agent = {agent: index * 120 for index, agent in
                          enumerate(("openrouter", "tyumgu", "anthropic"))}
        for row in result["jobs"]:
            self.assertEqual((row["tokens"]["input"], row["tokens"]["output"],
                              row["tokens"]["source"]), (32, 13, "measured"))
            job_id = row["job_id"]
            recent = (BASE + timedelta(seconds=start_by_agent[row["agent"]] + 30)).timestamp()
            os.utime(self.db, (recent, recent))
            completion = ja.usage_for_job(self.root, job_id, claude_dir=self.claude,
                                           opencode_db=self.db)
            self.assertEqual((completion["input"], completion["output"], completion["source"]),
                             (32, 13, "measured"))

    def test_conflicting_job_id_and_workspace_remains_unattributed(self):
        self.job("jx-a", "claude", workspace="C:/work/a")
        self.job("jx-b", "claude", workspace="C:/work/b")
        record = {"agent": "claude", "at": BASE + timedelta(seconds=10), "input": 30,
                  "output": 2, "provenance": "conflict", "job_id": "jx-a", "workspace": "C:/work/b"}
        result = ja.attribute(ja.load_jobs(self.root, BASE - timedelta(seconds=1)), [record])
        self.assertTrue(all(row["tokens"]["source"] == "unknown" for row in result["jobs"]))
        self.assertEqual(result["unattributed"]["claude"], 32)
        self.assertEqual(ja.attribute([ja.load_jobs(self.root, BASE)[0]], [record])["jobs"][0]["tokens"]["source"], "unknown")

    def test_cursor_is_explicitly_unknown(self):
        self.job("jx-c", "cursor")
        result = self.usage(cursor=50, cursor_window=self.window())
        self.assertEqual(result["jobs"][0]["tokens"]["provenance"],
                         ["cursor: account totals only, no per-job store"])
        self.assertEqual(result["unattributed"]["cursor"], 50)

    def test_snapshot_without_exact_window_reports_mismatch(self):
        self.job("jx-c", "cursor")
        result = self.usage(cursor=50)
        self.assertEqual(result["reconciliation"], "window mismatch")
        self.assertNotIn("cursor", result["unattributed"])

    def test_jobs_after_snapshot_end_are_excluded(self):
        self.job("jx-later", "cursor", start=3700, end=3800)
        result = self.usage(cursor=50, cursor_window=self.window())
        self.assertEqual(result["jobs"], [])
        self.assertEqual(result["unattributed"]["cursor"], 50)

    def test_completion_skips_old_claude_file(self):
        self.job("jx-a", "claude", workspace="C:/work/a")
        self.claude_record(10, cwd="C:/work/a")
        path = self.claude / "session.jsonl"
        old = (BASE - timedelta(days=3)).timestamp()
        os.utime(path, (old, old))
        with patch.object(ja, "_cached_claude", side_effect=AssertionError("old file opened")):
            tokens = ja.usage_for_job(self.root, "jx-a", claude_dir=self.claude,
                                      opencode_db=self.root / "absent.db")
        self.assertEqual(tokens["source"], "unknown")

    def test_completion_reads_recent_file_and_caches_parse(self):
        self.job("jx-a", "claude", workspace="C:/work/a")
        self.claude_record(10, cwd="C:/work/a")
        path = self.claude / "session.jsonl"
        recent = (BASE + timedelta(seconds=30)).timestamp()
        os.utime(path, (recent, recent))
        first = ja.usage_for_job(self.root, "jx-a", claude_dir=self.claude, opencode_db=self.root / "absent.db")
        original_open = Path.open
        with patch.object(Path, "open", autospec=True, side_effect=lambda file, *args, **kwargs:
                          (_ for _ in ()).throw(AssertionError("cache missed")) if file == path else
                          original_open(file, *args, **kwargs)):
            second = ja.usage_for_job(self.root, "jx-a", claude_dir=self.claude, opencode_db=self.root / "absent.db")
        self.assertEqual(first, second)
        self.assertEqual(first["source"], "measured")

    def test_kill_switch_avoids_reading_any_store(self):
        with patch.dict(os.environ, {"AIYE_JOB_ATTRIBUTION": "off"}), patch.object(ja, "claude_records", side_effect=AssertionError):
            self.assertTrue(self.usage()["disabled"])


if __name__ == "__main__":
    unittest.main()
