"""Sleepwalk source 2 (project map): off by default, dry-run records "would take", only safe classes, one project, 6 h cooldown, personal never."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import project_map as pm
import sleepwalk as sw
from test_sleepwalk import NOW, snap

ISO = "2026-11-21T18:00:00+00:00"          # 1 h 40 min before NOW


def proj(prefix, issues, repo=None, last=ISO, offers="ask"):
    repo = repo or f"C:\\projects\\{prefix.lower()}"
    slug = f"o/{prefix.lower()}"
    return {"prefix": prefix, "jobs_7d": 3, "last_job_at": last, "offers": offers, "clients": {}, "channels": {}, "backlogs": [],
            "repos": [{"canonical": repo, "slug": slug, "exists": True, "jobs": 3, "copies": []}],
            "issues": {slug: {"items": [{"number": n, "title": t, "url": f"https://github.com/{slug}/issues/{n}", "labels": labels} for n, t, labels in issues]}}}


MAP = {"schema": pm.SCHEMA, "generated_at": ISO, "window_days": 7, "jobs_scanned": 9, "gh_slugs": [], "projects": [
    proj("HEALTH", [(1, "Add tests for the diary", [])]),                                       # personal: never
    proj("OLD", [(2, "Add tests for old", [])], last="2026-11-10T00:00:00+00:00"),              # inactive
    proj("RISKY", [(3, "Rewrite the whole engine", []), (4, "Deploy to production", ["docs"])]),  # no explicit safe class / blocked word
    proj("TRM", [(5, "Rewrite scheduler", []), (6, "Add unit tests for parser", [])]),
    proj("PROJECTD", [(7, "Fix README typo", ["documentation"])]),
]}


class MapSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = sw.config(self.root)
        self.cfg["projects"] = []
        self.cfg["project_map"] = {**self.cfg["project_map"], "enabled": True}
        self.cfg["providers"] = {"codex": "codex"}

    def tearDown(self):
        self.tmp.cleanup()

    def cands(self, state=None, cfg=None, data=MAP):
        return sw.map_candidate(self.root, cfg or self.cfg, state or {}, NOW, map_data=data, base_fn=lambda r: "origin/main")

    def test_disabled_by_default_changes_nothing(self):
        self.assertFalse(sw.DEFAULT_CONFIG["project_map"]["enabled"])
        self.assertTrue(sw.DEFAULT_CONFIG["project_map"]["dry_run"])
        self.assertIs(sw.DEFAULT_CONFIG["include_claude"], False)
        self.assertEqual(sw.map_candidate(self.root, sw.config(self.root), {}, NOW, map_data=MAP), [])

    def test_picks_the_most_recent_project_with_a_safe_item_and_skips_the_rest(self):
        c = self.cands()
        self.assertEqual(len(c), 1)
        self.assertTrue(c[0]["ok"])
        self.assertEqual((c[0]["project_def"]["prefix"], c[0]["item"], c[0]["item_def"]["safe_class"]), ("TRM", "o/trm#6", "tests"))
        self.assertEqual(c[0]["project_def"]["ticket_key"], "SLEEPWALK-TRM")
        self.assertEqual(c[0]["project_def"]["base"], "origin/main")

    def test_personal_inactive_and_unsafe_are_never_taken(self):
        only_bad = {**MAP, "projects": MAP["projects"][:3]}
        c = self.cands(data=only_bad)
        self.assertFalse(c[0]["ok"])
        self.assertIn("never x1", c[0]["reason"])
        self.assertIn("inactive x1", c[0]["reason"])
        self.assertIn("no safe item x1", c[0]["reason"])

    def test_owner_never_in_config_wins_over_the_map(self):
        (self.root / "project_offers.json").write_text(json.dumps({"never_prefixes": ["TRM", "HEALTH"]}), encoding="utf-8")
        c = self.cands()
        self.assertEqual(c[0]["project_def"]["prefix"], "PROJECTD")

    def test_cooldown_6h_attempted_and_pause(self):
        st = {"projects": {"map:trm": {"last_run_ts": NOW - 3600, "attempted": ["o/trm#6"]}}}
        self.assertEqual(self.cands(st)[0]["project_def"]["prefix"], "PROJECTD")                # TRM ran 1 h ago
        st = {"projects": {"map:trm": {"last_run_ts": NOW - 7 * 3600, "attempted": ["o/trm#6"]}}}
        self.assertEqual(self.cands(st)[0]["project_def"]["prefix"], "PROJECTD")                # cooled down, but the item was attempted
        st = {"projects": {"map:trm": {"last_run_ts": NOW - 7 * 3600}, "map:projectd": {"paused": True}}}
        self.assertEqual(self.cands(st)[0]["project_def"]["prefix"], "TRM")                   # 6 h passed: TRM is fine again

    def test_repo_without_github_slug_or_base_is_not_publishable(self):
        c = sw.map_candidate(self.root, self.cfg, {}, NOW, map_data=MAP, base_fn=lambda r: None)
        self.assertFalse(c[0]["ok"])
        self.assertIn("repo not publishable", c[0]["reason"])

    def test_decide_carries_the_map_source_and_queues_come_first(self):
        d = sw.decide(snap(), {}, self.cfg, NOW, {}, self.cands())
        self.assertEqual(d["start"]["source"], "project_map")
        self.assertEqual(d["start"]["project"], "map:trm")
        self.assertEqual(d["start"]["item_def"]["id"], "o/trm#6")
        self.assertEqual(d["start"]["agent"], "codex")
        queue_first = {**self.cfg, "projects": [{"id": "hub", "repo": "C:\\x", "base": "master", "queue": "q.md", "ticket_key": "HUB-SLEEPWALK"}]}
        item = {"hub": {"id": "SW-1", "title": "t", "details": "", "done": False}}
        d2 = sw.decide(snap(), {}, queue_first, NOW, item, self.cands())
        self.assertEqual(d2["start"]["project"], "hub")
        self.assertNotIn("source", d2["start"])

    def test_claude_stays_excluded(self):
        d = sw.decide(snap(limits=[{"provider": "claude", "health": [], "windows": []}]), {}, self.cfg, NOW, {}, self.cands())
        self.assertIsNone(d["start"])

    def test_dry_run_tick_records_would_take_once_and_starts_nothing(self):
        calls = []
        with patch("project_map.load", return_value=MAP), patch.object(sw, "default_base", lambda r: "origin/main"):
            (self.root / "state" / "sleepwalk").mkdir(parents=True, exist_ok=True)
            (self.root / "state" / "sleepwalk" / "config.json").write_text(json.dumps({"projects": [], "providers": {"codex": "codex"},
                                                                                       "project_map": {"enabled": True}}), encoding="utf-8")
            d1 = sw.tick(self.root, submit_fn=lambda r, raw: calls.append(raw), snapshot_fn=lambda: snap(), now=NOW, force=True)
            d2 = sw.tick(self.root, submit_fn=lambda r, raw: calls.append(raw), snapshot_fn=lambda: snap(), now=NOW + 400, force=True)
        self.assertEqual(calls, [])
        self.assertIn("WOULD_START", d1["reason"])
        self.assertIn("project_map", d1["reason"])
        self.assertIsNone(sw.load_state(self.root).get("active"))
        rows = [json.loads(x) for x in (self.root / "state" / "sleepwalk" / "offers.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)                                                          # the same would-take is not repeated
        self.assertEqual((rows[0]["mode"], rows[0]["project"], rows[0]["item"], rows[0]["safe_class"]), ("dry-run", "TRM", "o/trm#6", "tests"))
        self.assertEqual(d2["start"]["item"], "o/trm#6")

    def test_live_map_run_needs_dry_run_off_then_orders_a_branch_without_merge(self):
        orders = []

        def fake_create_order(root, order, submit, read_spec, estimate):
            orders.append(order)
            return {"order_id": "od-123456789abc", "ticket": order["ticket"]}
        cfgfile = self.root / "state" / "sleepwalk" / "config.json"
        cfgfile.parent.mkdir(parents=True, exist_ok=True)
        cfgfile.write_text(json.dumps({"projects": [], "providers": {"codex": "codex"}, "project_map": {"enabled": True, "dry_run": False}}), encoding="utf-8")
        with patch("project_map.load", return_value=MAP), patch.object(sw, "default_base", lambda r: "origin/main"), \
                patch("pipeline.create_order", fake_create_order):
            d = sw.tick(self.root, submit_fn=lambda r, raw: "job", snapshot_fn=lambda: snap(), now=NOW, force=True)
        self.assertEqual(d["reason"], "START")
        o = orders[0]
        self.assertEqual((o["repo"], o["ref"], o["ticket"], o["client"], o["publish"]), ("C:\\projects\\trm", "origin/main", "SLEEPWALK-TRM-001", "SLEEPWALK", {"mode": "none"}))
        self.assertIn("Safe class: tests", o["author"]["prompt"])
        st = sw.load_state(self.root)
        self.assertEqual(st["active"]["project_def"]["slug"], "o/trm")
        self.assertEqual(st["projects"]["map:trm"]["attempted"], ["o/trm#6"])
        row = [json.loads(x) for x in (self.root / "state" / "sleepwalk" / "offers.jsonl").read_text(encoding="utf-8").splitlines()][0]
        self.assertEqual((row["mode"], row["order_id"]), ("live", "od-123456789abc"))

    def test_finished_map_run_publishes_with_its_own_project_definition(self):
        pdef = {"id": "map:trm", "prefix": "TRM", "repo": "C:\\projects\\trm", "base": "origin/main", "slug": "o/trm"}
        st = {"active": {"order_id": "od-aaaaaaaaaaaa", "project": "map:trm", "item": "o/trm#6", "agent": "codex", "provider": "codex", "started_ts": NOW - 600,
                         "ticket": "SLEEPWALK-TRM-001", "project_def": pdef, "item_title": "Add unit tests for parser", "source": "project_map"}}
        seen = {}

        def pub(root, project, active, status):
            seen.update(project=project, title=active["title"])
            return {"branch": "sleepwalk/b", "sha": "a" * 40, "pr_url": "https://github.com/o/trm/pull/1", "repo": "o/trm"}
        row = sw.advance(self.root, self.cfg, st, NOW, live=True, status_fn=lambda oid: {"verdict": "READY_FOR_HUMAN_ACCEPTANCE", "steps": {}}, publish_fn=pub)
        self.assertEqual(row["pr_url"], "https://github.com/o/trm/pull/1")
        self.assertEqual(seen["project"]["repo"], "C:\\projects\\trm")
        self.assertEqual(seen["title"], "Add unit tests for parser")

    def test_a_map_failure_does_not_break_the_tick(self):
        (self.root / "state" / "sleepwalk").mkdir(parents=True, exist_ok=True)
        (self.root / "state" / "sleepwalk" / "config.json").write_text(json.dumps({"projects": [], "project_map": {"enabled": True}}), encoding="utf-8")
        with patch("project_map.load", side_effect=RuntimeError("boom")):
            d = sw.tick(self.root, snapshot_fn=lambda: snap(), now=NOW, force=True)
        self.assertIsNone(d["start"])
        self.assertTrue(any("project map failed" in p["reason"] for p in d["projects"]))

    def test_the_hubs_own_sleepwalk_jobs_do_not_make_a_project_active(self):
        jobs = self.root / "jobs" / "j1"
        jobs.mkdir(parents=True, exist_ok=True)
        (jobs / "spec.json").write_text(json.dumps({"ticket": "SLEEPWALK-TRM-001", "client": "SLEEPWALK", "created_at": pm.utc()}), encoding="utf-8")
        self.assertEqual(pm.build(self.root, with_issues=False)["projects"], [])


if __name__ == "__main__":
    unittest.main()
