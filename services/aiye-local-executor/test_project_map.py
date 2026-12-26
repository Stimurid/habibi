"""project_map: work copies fold into the canonical repo, offers rule, gh failures never break the map, safe classes."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import project_map as pm

NOW = time.time()


def iso(ago_hours):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW - ago_hours * 3600))


def make_job(root, name, ticket, repo, client="CHATGPT", ago=1.0, caller=None):
    d = Path(root) / "jobs" / name
    d.mkdir(parents=True)
    (d / "spec.json").write_text(json.dumps({"ticket": ticket, "repo": repo, "client": client, "created_at": iso(ago), "caller": caller or {}}), encoding="utf-8")


class SmallFunctionTests(unittest.TestCase):
    def test_prefix(self):
        self.assertEqual(pm.prefix_of("TRM-G3-PR95-1"), "TRM")
        self.assertEqual(pm.prefix_of("health-2026"), "HEALTH")
        self.assertIsNone(pm.prefix_of(None))
        self.assertIsNone(pm.prefix_of("123-x"))

    def test_string_fallback_strips_copies(self):
        root = pm.PROJECTS_ROOT
        self.assertEqual(pm.string_fallback(str(root / "pallada-telegram-qa-20261125")), str(root / "pallada-telegram-qa"))
        self.assertEqual(pm.string_fallback(str(root / "projectg-integration" / "_hub_temp_intake")), str(root / "projectg-integration"))
        self.assertIsNone(pm.string_fallback(r"C:\AI\llm\aiye-executor\jobs\job-1\workspace"))
        self.assertIsNone(pm.string_fallback(""))

    def test_slug(self):
        self.assertEqual(pm.slug_of("https://github.com/OWNER/pallada.git"), "OWNER/pallada")
        self.assertEqual(pm.slug_of("git@github.com:OWNER/x.git"), "OWNER/x")
        self.assertIsNone(pm.slug_of(r"D:\projects\projectg\code"))

    def test_offers_defaults_and_never(self):
        cfg = json.loads(json.dumps(pm.DEFAULT_OFFERS))
        self.assertEqual(pm.offers_for("TRM", [r"C:\projects\projectg"], cfg), "ask")
        for pre in ("HEALTH", "GEMOTEST", "TG", "tg"):
            self.assertEqual(pm.offers_for(pre, [], cfg), "never")
        self.assertEqual(pm.offers_for("X", [r"C:\projects\my-telegram-bot"], cfg), "never")      # personal by repo name
        cfg["projects"]["TRM"] = {"offers": "allow"}
        self.assertEqual(pm.offers_for("TRM", [], cfg), "allow")
        cfg["projects"]["TG"] = {"offers": "allow"}
        self.assertEqual(pm.offers_for("TG", [], cfg), "never")                                   # an owner allow does not lift the personal list
        cfg["projects"]["Y"] = {"offers": "bogus"}
        self.assertEqual(pm.offers_for("Y", [], cfg), "ask")

    def test_offers_file_is_created_for_the_owner(self):
        with tempfile.TemporaryDirectory() as d:
            pm.offers_config(Path(d))
            self.assertFalse((Path(d) / pm.OFFERS_FILE).exists())
            pm.offers_config(Path(d), create=True)
            self.assertIn("never_prefixes", json.loads((Path(d) / pm.OFFERS_FILE).read_text(encoding="utf-8")))
            (Path(d) / pm.OFFERS_FILE).write_text(json.dumps({"projects": {"AB": {"offers": "allow"}}}), encoding="utf-8")
            cfg = pm.offers_config(Path(d))
            self.assertEqual(cfg["projects"]["AB"]["offers"], "allow")
            self.assertIn("HEALTH", cfg["never_prefixes"])          # defaults survive a partial owner file

    def test_safe_class(self):
        self.assertEqual(pm.safe_class("Add unit tests for parser"), "tests")
        self.assertEqual(pm.safe_class("Fix README typo"), "docs")
        self.assertEqual(pm.safe_class("Rewrite the engine"), None)
        self.assertIsNone(pm.safe_class("Projectd Docs: Standalone + SciGit modes, Google memory portability (v1.1)"))   # a product name, not a docs task
        self.assertIsNone(pm.safe_class("Add tests " + "x" * 100))
        self.assertEqual(pm.safe_class("Refactor auth", ["good first issue"]), "small")
        self.assertIsNone(pm.safe_class("Add tests and deploy to production"))                   # a blocked word wins
        self.assertIsNone(pm.safe_class("update token handling tests"))


class IssuesTests(unittest.TestCase):
    def test_fetch_issues_ok_and_failures(self):
        ok = SimpleNamespace(returncode=0, stdout=json.dumps([{"number": 3, "title": "T", "url": "u", "updatedAt": "x", "labels": [{"name": "docs"}]}]), stderr="")
        self.assertEqual(pm.fetch_issues("o/r", run=lambda *a, **k: ok)["items"][0]["labels"], ["docs"])
        bad = SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404")
        self.assertIn("404", pm.fetch_issues("o/r", run=lambda *a, **k: bad)["error"])

        def boom(*a, **k):
            raise subprocess.TimeoutExpired("gh", 1)
        self.assertIn("error", pm.fetch_issues("o/r", run=boom))
        self.assertIn("error", pm.fetch_issues("o/r", run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="nope", stderr="")))

    def test_cache_and_error_not_cached(self):
        calls = []

        def fetch(s):
            calls.append(s)
            return {"error": "x"} if s == "o/bad" else {"items": [{"number": 1}]}
        with tempfile.TemporaryDirectory() as d:
            a = pm.issues_cached(Path(d), ["o/a", "o/bad"], NOW, fetch=fetch)
            self.assertEqual(sorted(calls), ["o/a", "o/bad"])
            self.assertIn("error", a["o/bad"])
            pm.issues_cached(Path(d), ["o/a", "o/bad"], NOW + 10, fetch=fetch)
            self.assertEqual(sorted(calls), ["o/a", "o/bad", "o/bad"])                             # a is cached, bad is retried


class BuildTests(unittest.TestCase):
    def fake_identity(self, path, cache, _depth=0):
        slug = {"w1": "o/proj", "w2": "o/proj", "w3": "o/health-diary"}.get(Path(path).name)
        return {"path": path, "exists": slug is not None, "slug": slug, "common_root": None}

    def test_copies_fold_into_one_canonical_repo_and_personal_has_no_details(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as pr:
            root = Path(d)
            canon = Path(pr) / "proj"
            (canon / ".git").mkdir(parents=True)
            (canon / "docs").mkdir()
            (canon / "docs" / "OPEN_BACKLOG.md").write_text("- [ ] PRJ-1 | add tests for x\n- [x] done\n- [ ] rewrite everything\n", encoding="utf-8")
            make_job(root, "j1", "PRJ-A-1", str(Path(pr) / "w1"))
            make_job(root, "j2", "PRJ-B-2", str(Path(pr) / "w2"), client="AIYE", ago=3)
            make_job(root, "j3", "PRJ-C-3", r"C:\AI\llm\aiye-executor\jobs\x\workspace")
            make_job(root, "j4", "HEALTH-1", str(Path(pr) / "w3"))
            make_job(root, "old", "PRJ-OLD-1", str(Path(pr) / "w1"), ago=24 * 9)
            make_job(root, "noticket", None, str(Path(pr) / "w1"))
            with patch.object(pm, "PROJECTS_ROOT", Path(pr)), patch.object(pm, "identity", self.fake_identity):
                data = pm.build(root, now=NOW, fetch=lambda s: {"items": [{"number": 9, "title": "Add tests for y", "url": "u", "labels": []}]})
            by = {p["prefix"]: p for p in data["projects"]}
            self.assertEqual(set(by), {"PRJ", "HEALTH"})
            prj = by["PRJ"]
            self.assertEqual(prj["jobs_7d"], 3)                                     # the 9-day-old job is outside the window
            self.assertEqual([r["canonical"] for r in prj["repos"]], [str(canon)])  # w1, w2 and the job workspace -> one canonical repo
            self.assertEqual(prj["repos"][0]["copies"], ["w1", "w2"])
            self.assertEqual(prj["clients"], {"CHATGPT": 2, "AIYE": 1})
            self.assertEqual(prj["backlogs"][0]["open_items"], 2)
            self.assertEqual(prj["issues"]["o/proj"]["items"][0]["number"], 9)
            self.assertEqual(by["HEALTH"]["offers"], "never")
            self.assertEqual((by["HEALTH"]["backlogs"], by["HEALTH"]["issues"]), ([], {}))   # a personal project is not even scanned
            items = {i["id"]: i["safe_class"] for i in pm.open_items(prj)}
            self.assertEqual(items["PRJ-1"], "tests")
            self.assertEqual(items["o/proj#9"], "tests")
            self.assertEqual(sorted(v for k, v in items.items() if k.startswith("BL-")), [None])   # "rewrite everything" has no safe class

    def test_gh_failure_does_not_break_the_map(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as pr:
            make_job(Path(d), "j1", "PRJ-A-1", str(Path(pr) / "w1"))
            with patch.object(pm, "PROJECTS_ROOT", Path(pr)), patch.object(pm, "identity", self.fake_identity):
                data = pm.build(Path(d), now=NOW, fetch=lambda s: {"error": "gh down"})
            self.assertEqual(data["projects"][0]["issues"]["o/proj"], {"error": "gh down"})

    def test_a_repo_under_a_jobs_folder_is_not_a_job_workspace(self):
        """Only `jobs/<jid>/workspace` is a job copy. The hub keeps its per-run temp root beside the job log
        (`...\\jobs\\<jid>\\test-tmp-*`), so a repo under a `jobs` folder must still reach the map."""
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as pr:
            repo = str(Path(pr).parent / "jobs" / "jx-1" / "w1")
            make_job(Path(d), "j1", "PRJ-A-1", repo)
            with patch.object(pm, "PROJECTS_ROOT", Path(pr)), patch.object(pm, "identity", self.fake_identity):
                data = pm.build(Path(d), now=NOW, fetch=lambda s: {"error": "gh down"})
            self.assertEqual(data["projects"][0]["issues"]["o/proj"], {"error": "gh down"})
            self.assertIsNone(pm.string_fallback(r"C:\AI\llm\aiye-executor\jobs\job-1\workspace"))
            self.assertIsNone(pm.string_fallback(r"C:\AI\llm\aiye-executor\jobs\job-1\workspace\proj"))

    def test_save_load_and_table(self):
        with tempfile.TemporaryDirectory() as d:
            data = {"schema": pm.SCHEMA, "generated_at": pm.utc(NOW), "window_days": 7, "jobs_scanned": 0, "projects": []}
            pm.save(Path(d), data)
            self.assertEqual(pm.load(Path(d), now=NOW + 10)["jobs_scanned"], 0)
            self.assertIsNone(pm.load(Path(d), max_age_seconds=5, now=NOW + 100))
            self.assertIn("0 projects", pm.table(data))

    def test_missing_jobs_dir(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(pm.build(Path(d), now=NOW, with_issues=False)["projects"], [])


if __name__ == "__main__":
    unittest.main()
