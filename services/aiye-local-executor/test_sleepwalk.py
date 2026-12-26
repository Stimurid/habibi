"""B5 sleepwalk: the owner-approved rule on the real window numbers of 2026-11-21, plus the run lifecycle."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

import sleepwalk as sw

NOW = datetime(2026, 11, 21, 19, 40, tzinfo=timezone.utc).timestamp()


def win(minutes, used, fc, resets, *, reserve=0.07, age=5, label=None):
    return {"window_minutes": minutes, "used_fraction": used, "forecast_fraction": fc, "reserve": reserve, "usable": round(1 - reserve, 4),
            "resets_at": resets, "observed_age_minutes": age, "window_label": label or str(minutes)}


# real numbers from /data.json, 2026-11-21 19:35 UTC
LIMITS = [
    {"provider": "claude", "health": [], "windows": [win(300, 0.28, 0.3927, "2026-11-21T20:59:59+00:00", reserve=0.3), win(10080, 0.12, 0.497, "2026-11-27T02:59:59+00:00", reserve=0.1)]},
    {"provider": "codex", "health": [], "windows": [win(10080, 0.04, 0.0411, "2026-11-22T00:02:02+00:00")]},
    {"provider": "codex2", "health": [], "windows": [win(300, 0.0, None, "2026-11-22T00:28:47+00:00"), win(10080, 0.0, None, "2026-11-28T12:21:25+00:00")]},
    {"provider": "cursor_auto", "health": [], "windows": [win(10080, 0.0472, 0.0772, "2026-11-24T12:54:16+00:00"),
                                                         win(43200, 0.0, None, "2026-11-07T00:16:06+00:00", age=25030)]},
    {"provider": "opencode", "health": [], "windows": [win(300, 0.01, 0.0132, "2026-11-21T20:46:51+00:00"), win(10080, 0.01, 0.0353, "2026-11-26T20:02:09+00:00")]},
]
PROJECT = {"id": "hub", "repo": "C:\\nowhere", "base": "master", "queue": "q.md", "ticket_key": "HUB-SLEEPWALK"}
ITEM = {"hub": {"id": "SW-HUB-001", "title": "t", "details": "", "done": False}}


def snap(**kw):
    base = {"limits": LIMITS, "queued": [], "running": [], "blocked_agents": [], "gated_closed": []}
    base.update(kw)
    return base


def decide(snapshot=None, state=None, cfg=None, now=NOW, items=None):
    cfg = cfg or {**sw.DEFAULT_CONFIG, "projects": [PROJECT]}
    return sw.decide(snapshot or snap(), state or {}, cfg, now, ITEM if items is None else items)


class RuleTests(unittest.TestCase):
    def prov(self, d, key):
        return next(p for p in d["providers"] if p["provider"] == key)

    def test_codex_weekly_4_percent_with_reset_within_24h_starts(self):
        d = decide()
        p = self.prov(d, "codex")
        self.assertTrue(p["ok"], p["reason"])
        self.assertAlmostEqual(p["headroom"], 0.93 - 0.0411, places=3)
        self.assertEqual(d["start"]["project"], "hub")

    def test_claude_is_excluded_by_default_even_with_headroom(self):
        d = decide(snap(limits=[LIMITS[0]]))
        self.assertIsNone(d["start"])
        cfg = {**sw.DEFAULT_CONFIG, "projects": [PROJECT]}
        self.assertTrue(all(p["provider"] != "claude" for p in decide(cfg=cfg)["providers"]))
        on = decide(snap(limits=[LIMITS[0]]), cfg={**cfg, "include_claude": True})
        self.assertIn("claude", [p["provider"] for p in on["providers"]])

    def test_reset_beyond_horizon_does_not_count(self):
        # codex2 weekly resets in 6.7 days: its 5 h window qualifies (reset 4.8 h), the weekly guard is fine
        d = decide(snap(limits=[{**LIMITS[2], "windows": [LIMITS[2]["windows"][1]]}]))
        self.assertFalse(self.prov(d, "codex2")["ok"])
        self.assertIn("reset in", self.prov(d, "codex2")["reason"])

    def test_short_window_alone_does_not_burn_the_weekly_quota(self):
        # owner 2026-12-25: MiniMax 5 h window qualified (reset in 0.8 h) while its weekly window resets in 5 days: the short one refills, only the weekly expires
        mm = {"provider": "opencode", "health": [], "windows": [win(300, 0.39, None, "2026-11-21T20:30:00+00:00"), win(10080, 0.22, None, "2026-11-26T20:02:09+00:00")]}
        d = decide(snap(limits=[mm]))
        p = self.prov(d, "opencode")
        self.assertFalse(p["ok"])
        self.assertIn("longest window", p["reason"])
        self.assertIsNone(d["start"])

    def test_five_hour_window_needs_reset_within_6h(self):
        far = win(300, 0.0, None, "2026-11-22T03:00:00+00:00")        # 7.3 h away
        d = decide(snap(limits=[{"provider": "codex2", "health": [], "windows": [far]}]))
        self.assertFalse(self.prov(d, "codex2")["ok"])
        near = win(300, 0.0, None, "2026-11-21T23:30:00+00:00")        # 3.8 h away
        d = decide(snap(limits=[{"provider": "codex2", "health": [], "windows": [near]}]))
        self.assertTrue(self.prov(d, "codex2")["ok"])

    def test_forecast_counts_when_higher_than_used(self):
        w = win(10080, 0.10, 0.80, "2026-11-22T00:00:00+00:00")        # usable 0.93, peak 0.80 -> headroom 0.13 < 0.25
        d = decide(snap(limits=[{"provider": "codex", "health": [], "windows": [w]}]))
        self.assertFalse(self.prov(d, "codex")["ok"])

    def test_reserve_is_not_touched(self):
        w = win(10080, 0.70, None, "2026-11-22T00:00:00+00:00")        # usable 0.93 - 0.70 = 0.23 < 0.25
        d = decide(snap(limits=[{"provider": "codex", "health": [], "windows": [w]}]))
        self.assertFalse(self.prov(d, "codex")["ok"])

    def test_stale_window_data_is_ignored_cursor_month(self):
        cur = self.prov(decide(), "cursor_auto")
        stale = [w for w in cur["windows"] if w["age_min"] == 25030][0]
        self.assertFalse(stale["qualifies"])
        self.assertFalse(stale["fresh"])

    def test_cursor_weekly_reset_beyond_24h_does_not_start(self):
        d = decide()
        self.assertFalse(self.prov(d, "cursor_auto")["ok"])

    def test_another_window_near_a_wall_vetoes(self):
        near_wall = win(10080, 0.88, None, "2026-11-27T00:00:00+00:00")
        ok_win = win(300, 0.0, None, "2026-11-21T23:00:00+00:00")
        d = decide(snap(limits=[{"provider": "codex2", "health": [], "windows": [ok_win, near_wall]}]))
        self.assertFalse(self.prov(d, "codex2")["ok"])
        self.assertTrue("wall" in self.prov(d, "codex2")["reason"] or "longest window" in self.prov(d, "codex2")["reason"])

    def test_owner_queue_or_running_on_provider_blocks_it(self):
        d = decide(snap(queued=[{"agent": "codex", "client": "chatgpt"}]))
        self.assertFalse(self.prov(d, "codex")["ok"])
        d = decide(snap(running=[{"agent": "auto", "client": "chatgpt"}]))
        self.assertIsNone(d["start"])
        d = decide(snap(queued=[{"agent": "codex", "client": sw.CLIENT}]))
        self.assertTrue(self.prov(d, "codex")["ok"])

    def test_blocked_and_gated_and_unauthenticated(self):
        self.assertFalse(self.prov(decide(snap(blocked_agents=["codex"])), "codex")["ok"])
        self.assertFalse(self.prov(decide(snap(gated_closed=["codex"])), "codex")["ok"])
        bad = [{**LIMITS[1], "health": [{"code": "no_auth"}]}]
        self.assertFalse(self.prov(decide(snap(limits=bad)), "codex")["ok"])

    def test_paid_and_unlisted_providers_never_start(self):
        paid = [{"provider": "anthropic_api", "health": [], "windows": [win(43200, 0.0, None, "2026-11-22T00:00:00+00:00")]},
                {"provider": "opencode_kimi", "health": [], "windows": [win(300, 0.0, None, "2026-11-21T22:00:00+00:00")]}]
        d = decide(snap(limits=paid))
        self.assertIsNone(d["start"])
        self.assertEqual({p["provider"] for p in d["providers"]}, {"codex", "codex2", "cursor_auto", "opencode"})

    def test_one_run_at_a_time(self):
        d = decide(state={"active": {"order_id": "od-aaaaaaaaaaaa"}})
        self.assertIsNone(d["start"])
        self.assertIn("one at a time", d["reason"])

    def test_project_once_per_day_and_pause(self):
        d = decide(state={"projects": {"hub": {"last_run_ts": NOW - 3600}}})
        self.assertIsNone(d["start"])
        self.assertIn("once per 24 h", d["projects"][0]["reason"])
        d = decide(state={"projects": {"hub": {"last_run_ts": NOW - 25 * 3600}}})
        self.assertIsNotNone(d["start"])
        d = decide(state={"projects": {"hub": {"paused": True, "empty_streak": 2}}})
        self.assertIsNone(d["start"])
        self.assertIn("paused", d["projects"][0]["reason"])

    def test_no_item_no_start(self):
        self.assertIsNone(decide(items={"hub": None})["start"])

    def test_picks_provider_with_most_headroom(self):
        d = decide()
        self.assertEqual(d["start"]["provider"], "codex")   # since 2026-12-25 codex2 and opencode (weekly reset in days) no longer qualify by their 5 h window; codex weekly does


class ShippedConfigTests(unittest.TestCase):
    def test_shipped_projects_have_open_items_and_cooldown_moves_on_to_the_next_project(self):
        cfg = sw.DEFAULT_CONFIG
        ids = [p["id"] for p in cfg["projects"]]
        self.assertEqual(ids, ["hub", "kairoskopion"])
        for p in cfg["projects"]:
            self.assertTrue(sw.read_items(p), p["id"])
        hub_ran = {"projects": {"hub": {"last_run_ts": NOW - 600, "attempted": ["SW-HUB-001"]}}}
        items = {p["id"]: sw.next_item(p, hub_ran["projects"].get(p["id"], {})) for p in cfg["projects"]}
        self.assertEqual(items["hub"]["id"], "SW-HUB-002")             # the failed item is not retried
        d = sw.decide(snap(), hub_ran, cfg, NOW, items)
        self.assertEqual(d["start"]["project"], "kairoskopion")       # hub is on its 24 h cooldown, the other project goes
        self.assertEqual(d["start"]["item"], "SW-KAIRO-001")


class QueueAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        self.root.mkdir()
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / "backlogs").mkdir(parents=True)
        (self.repo / "backlogs" / "q.md").write_text(
            "# q\n- [x] SW-HUB-001 | done thing | d\n- [ ] SW-HUB-002 | open thing | details here\n- [ ] SW-HUB-003 | later | x\n", encoding="utf-8")
        self.project = {**PROJECT, "repo": str(self.repo), "queue": "backlogs/q.md"}
        self.cfg = {**sw.DEFAULT_CONFIG, "projects": [self.project]}
        (self.root / "state" / "sleepwalk").mkdir(parents=True)
        (self.root / "state" / "sleepwalk" / "config.json").write_text(json.dumps({"projects": [self.project]}), encoding="utf-8")

    def test_queue_parsing_and_attempted(self):
        self.assertEqual([i["id"] for i in sw.read_items(self.project)], ["SW-HUB-001", "SW-HUB-002", "SW-HUB-003"])
        self.assertEqual(sw.next_item(self.project, {})["id"], "SW-HUB-002")
        self.assertEqual(sw.next_item(self.project, {"attempted": ["SW-HUB-002"]})["id"], "SW-HUB-003")

    def test_order_is_lowest_urgency_cheap_and_has_review_and_tests(self):
        o = sw.build_order(self.project, sw.next_item(self.project, {}), "codex", self.cfg)
        self.assertEqual(o["urgency"], "whenever")
        self.assertEqual(o["author"]["model_tier"], "cheap")
        self.assertEqual(o["author"]["agent"], "codex")
        self.assertTrue(o["tests"])
        self.assertEqual(o["fix_cycles"], 2)
        self.assertIn("review", o)
        self.assertEqual(o["client"], sw.CLIENT)
        self.assertEqual(o["publish"], {"mode": "none"})

    def test_dry_run_journals_and_starts_nothing(self):
        sw.set_switch(self.root, live=False)
        calls = []
        d = sw.tick(self.root, submit_fn=lambda r, raw: calls.append(raw), snapshot_fn=lambda: snap(), now=NOW, force=True)
        self.assertIn("WOULD_START", d["reason"])
        self.assertEqual(calls, [])
        self.assertEqual(sw.load_state(self.root).get("active"), None)
        rows = [json.loads(x) for p in (self.root / "state" / "sleepwalk").glob("journal-*.jsonl") for x in p.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["mode"], "dry-run")
        self.assertTrue(rows[0]["providers"])

    def test_switch_off_starts_nothing_but_journals(self):
        sw.set_switch(self.root, enabled=False)
        d = sw.tick(self.root, snapshot_fn=lambda: snap(), now=NOW, force=True)
        self.assertEqual(d["mode"], "off")
        self.assertIsNone(d["start"])

    def _active(self):
        return {"order_id": "od-aaaaaaaaaaaa", "project": "hub", "item": "SW-HUB-002", "agent": "codex", "provider": "codex",
                "started_ts": NOW - 600, "ticket": "HUB-SLEEPWALK-001"}

    def test_running_run_waits(self):
        st = {"active": self._active()}
        self.assertIsNone(sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "RUNNING"}))
        self.assertIsNotNone(st["active"])

    def test_ready_run_publishes_pr_into_morning_queue(self):
        st = {"active": self._active()}
        pub = lambda root, project, active, status: {"branch": "sleepwalk/x", "sha": "a" * 40, "pr_url": "https://github.com/o/r/pull/1", "repo": "o/r"}  # noqa: E731
        row = sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "READY_FOR_HUMAN_ACCEPTANCE", "steps": {}}, publish_fn=pub)
        self.assertEqual(row["pr_url"], "https://github.com/o/r/pull/1")
        self.assertIsNone(st["active"])
        q = sw.morning_queue(self.root)
        self.assertEqual(q[0]["state"], "OPEN")
        v = sw.view(self.root)
        self.assertEqual(v["review_open"], 1)

    def test_red_tests_leave_a_note_and_no_pr(self):
        st = {"active": self._active()}
        row = sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "TESTS_FAILED", "steps": {}},
                         publish_fn=lambda *a, **k: self.fail("must not publish"))
        self.assertTrue(Path(row["note_path"]).exists())
        self.assertEqual(sw.morning_queue(self.root), [])
        self.assertEqual(st["projects"]["hub"]["empty_streak"], 0)

    def test_two_empty_runs_in_a_row_pause_the_project(self):
        st = {"active": self._active()}
        sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "AUTHOR_FAILED", "steps": {}})
        self.assertFalse(st["projects"]["hub"].get("paused"))
        st["active"] = self._active()
        row = sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "NEEDS_ATTENTION", "steps": {}})
        self.assertTrue(st["projects"]["hub"]["paused"])
        self.assertEqual(row["paused_project"], "hub")
        d = decide(state=st, cfg=self.cfg)
        self.assertIsNone(d["start"])
        sw.save_state(self.root, st)
        sw.resume_project(self.root, "hub")
        self.assertFalse(sw.load_state(self.root)["projects"]["hub"]["paused"])

    def test_a_success_resets_the_empty_streak(self):
        st = {"active": self._active(), "projects": {"hub": {"empty_streak": 1}}}
        sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "READY_FOR_HUMAN_ACCEPTANCE", "steps": {}},
                   publish_fn=lambda *a, **k: {"branch": "b", "sha": "a" * 40, "pr_url": "u", "repo": "o/r"})
        self.assertEqual(st["projects"]["hub"]["empty_streak"], 0)

    def test_stale_running_order_is_dropped_after_the_time_budget(self):
        a = {**self._active(), "started_ts": NOW - 7 * 3600}
        st = {"active": a}
        row = sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "RUNNING"})
        self.assertEqual(row["event"], "RUN_DROPPED")
        self.assertIsNone(st["active"])

    def test_publish_uses_last_code_step_sha_and_never_merges(self):
        jid = "jx-bbbbbbbbbbbb"
        (self.root / "jobs" / jid).mkdir(parents=True)
        (self.root / "jobs" / jid / "receipt.json").write_text(json.dumps({"git_head": "c" * 40}), encoding="utf-8")
        steps = {"author": {"job_id": "jx-aaaaaaaaaaaa"}, "fix-1": {"job_id": jid, "report": "r"}, "review": {"job_id": "jx-cccccccccccc"}}
        seen = []

        def fake_git(repo, *args, **kw):
            seen.append(args)
            return "https://github.com/OWNER/aorus-ecosystem.git" if args[0] == "remote" else ""
        import subprocess
        orig = subprocess.run

        class R:
            returncode = 0
            stdout = "https://github.com/OWNER/aorus-ecosystem/pull/9\n"
            stderr = ""
        sw.subprocess.run = lambda *a, **k: (seen.append(tuple(a[0])) or R())
        try:
            out = sw.publish(self.root, self.project, {**self._active(), "title": "t"}, {"steps": steps, "verdict": "READY_FOR_HUMAN_ACCEPTANCE"}, run=fake_git)
        finally:
            sw.subprocess.run = orig
        self.assertEqual(out["sha"], "c" * 40)
        self.assertTrue(out["branch"].startswith("sleepwalk/sw-hub-002-"))
        self.assertEqual(seen[0][0], "push")
        flat = " ".join(" ".join(map(str, s)) for s in seen)
        self.assertNotIn("merge", flat)
        self.assertIn("pr create", flat)


class BugReportTests(unittest.TestCase):
    """Sleepwalk files a bug report into the hub inbox only for a pathology: a stuck series, a failed run, a paused project."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / "backlogs").mkdir(parents=True)
        (self.repo / "backlogs" / "q.md").write_text("# q\n", encoding="utf-8")          # an EMPTY queue
        self.project = {**PROJECT, "repo": str(self.repo), "queue": "backlogs/q.md"}
        (self.root / "state" / "sleepwalk").mkdir(parents=True)
        (self.root / "state" / "sleepwalk" / "config.json").write_text(json.dumps({"projects": [self.project]}), encoding="utf-8")
        self.cfg = {**sw.DEFAULT_CONFIG, "projects": [self.project]}

    def bugs(self):
        import bugreports
        p = bugreports.index_path(self.root)
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def ticks(self, n, start=0, **kw):
        for i in range(n):
            sw.tick(self.root, snapshot_fn=lambda: snap(**kw), now=NOW + (start + i) * 300, force=True)

    def test_boundary_11_none_12_one_13_still_one(self):
        self.ticks(11)
        self.assertEqual(self.bugs(), [])
        self.ticks(1, 11)
        bugs = self.bugs()
        self.assertEqual(len(bugs), 1)
        self.assertEqual((bugs[0]["kind"], bugs[0]["severity"]), ("policy_violation", "normal"))
        self.assertIn("Сомнамбула 12 тиков не работает", bugs[0]["title"])
        self.assertIn("no open item in the project's sleepwalk queue", bugs[0]["title"])
        self.ticks(1, 12)
        self.assertEqual(len(self.bugs()), 1)

    def test_report_content_and_sender(self):
        self.ticks(12)
        import bugreports
        bug = bugreports.get(self.root, self.bugs()[0]["id"])
        self.assertEqual(bug["requested_action"], "посмотреть, почему всегда одна и та же причина")
        self.assertEqual((bug["from"]["project"], bug["from"]["chat_label"]), ("hub", "sleepwalk"))
        self.assertTrue(bug["from"]["chat"].startswith("sleepwalk-"))
        self.assertIn("12 x", bug["body"])

    def test_same_reason_is_deduped_for_24h_even_after_a_restart_of_the_series(self):
        self.ticks(12)
        st = sw.load_state(self.root)
        st["bugwatch"] = {}                                   # series restarted (state lost): the inbox index still stops a second report
        sw.save_state(self.root, st)
        self.ticks(12, 12)
        self.assertEqual(len(self.bugs()), 1)
        self.assertEqual(sw.file_bug(self.root, "other", "t", "b", severity="low", requested_action="x", now=time.time(), dedupe=True) is not None, True)
        self.assertIsNone(sw.file_bug(self.root, "other", "t", "b", severity="low", requested_action="x", now=time.time() + 3600, dedupe=True))
        self.assertIsNotNone(sw.file_bug(self.root, "other", "t", "b", severity="low", requested_action="x", now=time.time() + 25 * 3600, dedupe=True))

    def test_a_different_reason_restarts_the_count(self):
        self.ticks(8)
        st = sw.load_state(self.root)
        st["bugwatch"]["key"] = "something else [hub]"
        sw.save_state(self.root, st)
        self.ticks(8, 8)
        self.assertEqual(self.bugs(), [])                     # 8 + 8 but never 12 in a row of one reason

    def test_normal_refusals_never_report(self):
        (self.repo / "backlogs" / "q.md").write_text("- [ ] SW-HUB-009 | t | d\n", encoding="utf-8")
        # no provider window: provider side only, a project item is available
        self.ticks(30, blocked_agents=["codex", "codex2", "cursor", "opencode"])
        # project in its cool-down
        st = sw.load_state(self.root)
        st["projects"] = {"hub": {"last_run_ts": NOW + 30 * 300 - 3600}}
        sw.save_state(self.root, st)
        self.ticks(30, 30)
        self.assertEqual(self.bugs(), [])

    def test_a_normal_tick_resets_the_series(self):
        self.ticks(11)
        (self.repo / "backlogs" / "q.md").write_text("- [ ] SW-HUB-009 | t | d\n", encoding="utf-8")
        self.ticks(1, 11)                                     # an item appeared: WOULD_START/START tick, normal
        (self.repo / "backlogs" / "q.md").write_text("# q\n", encoding="utf-8")
        st = sw.load_state(self.root)
        st["projects"] = {}
        sw.save_state(self.root, st)
        self.ticks(11, 12, blocked_agents=["codex", "codex2", "cursor", "opencode"])
        self.assertEqual(self.bugs(), [])

    def _active(self):
        return {"order_id": "od-aaaaaaaaaaaa", "project": "hub", "item": "SW-HUB-002", "agent": "codex", "provider": "codex",
                "started_ts": NOW - 600, "ticket": "HUB-SLEEPWALK-001"}

    def test_failed_run_files_wrong_result_with_job_id(self):
        import bugreports
        seen = {}
        orig = bugreports.job_context
        bugreports.job_context = lambda root, jid: seen.setdefault("job", jid) and {"receipt": {"id": jid}}
        self.addCleanup(setattr, bugreports, "job_context", orig)
        st = {"active": self._active()}
        row = sw.advance(self.root, self.cfg, st, NOW, live=True,
                         status_fn=lambda oid: {"verdict": "TESTS_FAILED", "steps": {"author": {"job_id": "jx-111"}, "fix-1": {"job_id": "jx-222"}}})
        bugs = self.bugs()
        self.assertEqual(len(bugs), 1)
        self.assertEqual((bugs[0]["kind"], bugs[0]["severity"]), ("wrong_result", "high"))
        self.assertEqual(row["bug_id"], bugs[0]["id"])
        self.assertEqual(seen["job"], "jx-222")
        self.assertEqual(bugreports.get(self.root, bugs[0]["id"])["job_id"], "jx-222")
        self.assertEqual(bugreports.get(self.root, bugs[0]["id"])["context"]["job"], {"receipt": {"id": "jx-222"}})

    def test_run_failed_survives_a_job_id_the_inbox_rejects(self):
        st = {"active": self._active()}
        sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "FIX_FAILED", "steps": {"author": {"job_id": "bad id"}}})
        self.assertEqual(len(self.bugs()), 1)

    def test_success_and_running_file_nothing(self):
        st = {"active": self._active()}
        sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "RUNNING"})
        sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "READY_FOR_HUMAN_ACCEPTANCE", "steps": {}},
                   publish_fn=lambda *a, **k: {"branch": "b", "sha": "a" * 40, "pr_url": "u", "repo": "o/r"})
        self.assertEqual(self.bugs(), [])

    def test_two_empty_runs_file_a_low_pause_report_with_both_orders(self):
        import bugreports
        st = {"active": {**self._active(), "order_id": "od-111111111111"}}
        sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "NEEDS_ATTENTION", "steps": {}})
        self.assertEqual(self.bugs(), [])                     # one empty run is not yet a pause
        st["active"] = {**self._active(), "order_id": "od-222222222222"}
        sw.advance(self.root, self.cfg, st, NOW + 1, live=True, status_fn=lambda oid: {"verdict": "NEEDS_ATTENTION", "steps": {}})
        bugs = self.bugs()
        self.assertEqual(len(bugs), 1)
        self.assertEqual((bugs[0]["kind"], bugs[0]["severity"]), ("other", "low"))
        self.assertIn("hub поставлен на паузу: 2 пустых", bugs[0]["title"])
        body = bugreports.get(self.root, bugs[0]["id"])["body"]
        self.assertIn("od-111111111111", body)
        self.assertIn("od-222222222222", body)

    def test_a_broken_inbox_never_breaks_sleepwalk(self):
        import bugreports
        orig = bugreports.report_bug
        bugreports.report_bug = lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
        self.addCleanup(setattr, bugreports, "report_bug", orig)
        st = {"active": self._active()}
        row = sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "TESTS_FAILED", "steps": {}})
        self.assertIsNone(row["bug_id"])
        self.assertIsNone(st["active"])


if __name__ == "__main__":
    unittest.main()
