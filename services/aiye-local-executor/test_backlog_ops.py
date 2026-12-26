"""Tests for backlog_ops: task registration in project backlogs (real git repos in a temp folder)."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backlog_ops as bl
import project_registry as pr


def sh(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root = t / "root"
        self.repo = t / "proj"
        self.remote = t / "remote.git"
        sh(t, "init", "--bare", "-b", "main", str(self.remote))
        sh(t, "init", "-b", "main", str(self.repo))
        for k, v in (("user.name", "t"), ("user.email", "t@x"), ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
            sh(self.repo, "config", k, v)
        (self.repo / "docs" / "tasks").mkdir(parents=True)
        (self.repo / "docs" / "BACKLOG.md").write_text("# BACKLOG\n\n## Active\n\n- [ ] OLD-ONE-1 Деятельностная маршрутизация бесед\n", encoding="utf-8")
        (self.repo / "docs" / "tasks" / "KEEP.md").write_text("# keep\n", encoding="utf-8")
        (self.repo / "code.txt").write_text("a\n", encoding="utf-8")
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-m", "init")
        sh(self.repo, "remote", "add", "origin", str(self.remote))
        sh(self.repo, "push", "-u", "origin", "main")
        self.reg = t / "projects.json"
        self.set_registry({"kind": "git", "file": "docs/BACKLOG.md", "tasks_dir": "docs/tasks", "push": "ff"})
        p = mock.patch.object(pr, "REGISTRY_PATH", self.reg)
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.dict(os.environ, {"AIYE_CALLER_PROJECT": "ACADEMY", "AIYE_CALLER_LABEL": "разговор о маршрутах"})
        e.start()
        self.addCleanup(e.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def set_registry(self, backlog):
        entry = {"name": "proj", "path": str(self.repo), "aliases": ["проект"], "confirmed": True}
        if backlog is not None:
            entry["backlog"] = backlog
        self.reg.write_text(json.dumps({"projects": [entry]}, ensure_ascii=False), encoding="utf-8")

    def add(self, **kw):
        args = dict(project="проект", task_id="PROJ-ROUTING-20261207", title="Маршрутизация разговоров по проектам",
                    spec_md="Подробная постановка.\n\n## Критерии приёмки\n\n- работает", summary="Коротко о задаче.")
        args.update(kw)
        return bl.add(self.root, **args)


class StageTests(Base):
    def test_entry_carries_the_stage_and_it_can_be_reassigned(self):
        r = self.add(stage="BUC-02")
        self.assertEqual((r["status"], r["stage"]), ("REGISTERED", "BUC-02"), r)
        path = self.repo / "docs" / "BACKLOG.md"
        stages = {t["id"]: t["stage"] for t in bl.open_tasks(path.read_text(encoding="utf-8"))}
        self.assertEqual(stages, {"OLD-ONE-1": "", "PROJ-ROUTING-20261207": "BUC-02"})
        for task, stage in (("PROJ-ROUTING-20261207", "A1"), ("OLD-ONE-1", "A2")):
            u = bl.update(self.root, "proj", task, stage=stage)
            self.assertEqual(u["status"], "UPDATED", u)
        stages = {t["id"]: t["stage"] for t in bl.open_tasks(path.read_text(encoding="utf-8"))}
        self.assertEqual(stages, {"OLD-ONE-1": "A2", "PROJ-ROUTING-20261207": "A1"})

    def test_no_stage_is_said_and_counted_as_missing(self):
        self.assertEqual(self.add()["stage"], bl.NO_STAGE)
        text = (self.repo / "docs" / "BACKLOG.md").read_text(encoding="utf-8")
        self.assertIn("- Этап: не распределено", text)
        self.assertEqual([t["stage"] for t in bl.open_tasks(text)], ["", ""])

    def test_closed_and_indented_checkboxes_are_not_open_tasks(self):
        text = "- [x] DONE-1 a\n- [ ] ONE-LINE-1 b · Этап: A3\n  - [ ] sub step\n## H\n- Этап: A9\n"
        self.assertEqual(bl.open_tasks(text), [{"line": 2, "id": "ONE-LINE-1", "stage": "A3"}])

    def test_cli_adds_and_reads_back(self):
        with mock.patch("builtins.print") as out:
            self.assertEqual(bl.main(self.root, ["add", "--project", "proj", "--id", "PROJ-CLI-1", "--title", "Из командной строки", "--stage", "A1"]), 0)
            self.assertEqual(bl.main(self.root, ["get", "--project", "proj", "--id", "PROJ-CLI-1"]), 0)
        got = json.loads(out.call_args[0][0])
        self.assertTrue(got["found"] and got["committed"], got)
        self.assertIn("Этап: A1", got["entry"]["text"])


class AddTests(Base):
    def test_registers_commits_pushes_and_reads_back(self):
        r = self.add(priority="P1", links=["https://chatgpt.com/c/x"])
        self.assertEqual(r["status"], "REGISTERED", r)
        self.assertTrue(r["verification"]["ok"])
        self.assertTrue(r["publish"]["pushed"], r["publish"])
        self.assertFalse(r["implementation_started"])
        files = sh(self.repo, "show", "--name-only", "--format=", r["commit"]).split("\n")
        self.assertEqual(sorted(files), ["docs/BACKLOG.md", "docs/tasks/PROJ-ROUTING-20261207.md"])
        text = (self.repo / "docs" / "BACKLOG.md").read_text(encoding="utf-8")
        self.assertIn(bl.INBOX_HEADING, text)
        self.assertIn("- [ ] PROJ-ROUTING-20261207 — Маршрутизация", text)
        self.assertIn("(tasks/PROJ-ROUTING-20261207.md)", text)
        self.assertIn("ACADEMY", text)
        self.assertTrue(text.startswith("# BACKLOG\n\n## Active"))
        spec = (self.repo / "docs" / "tasks" / "PROJ-ROUTING-20261207.md").read_text(encoding="utf-8")
        self.assertTrue(spec.startswith("# PROJ-ROUTING-20261207 — Маршрутизация"))
        self.assertIn("Приоритет: P1", spec)
        self.assertIn("https://chatgpt.com/c/x", spec)
        self.assertEqual(sh(self.remote, "rev-parse", "main"), r["commit"])
        self.assertTrue((self.root / "state" / "backlog" / "journal.jsonl").exists())

    def test_same_id_twice_is_not_duplicated(self):
        first = self.add()
        head = sh(self.repo, "rev-parse", "HEAD")
        second = self.add(title="другое название")
        self.assertEqual(second["status"], "ALREADY_EXISTS")
        self.assertFalse(second["written"])
        self.assertEqual(sh(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / "docs" / "BACKLOG.md").read_text(encoding="utf-8").count("PROJ-ROUTING-20261207 —"), 2)  # heading + item, once
        self.assertEqual(first["status"], "REGISTERED")

    def test_others_work_is_untouched(self):
        (self.repo / "code.txt").write_text("changed\n", encoding="utf-8")
        (self.repo / "staged.txt").write_text("s\n", encoding="utf-8")
        sh(self.repo, "add", "staged.txt")
        r = self.add()
        self.assertEqual(r["status"], "REGISTERED", r)
        status = sh(self.repo, "status", "--porcelain")
        self.assertIn("M code.txt", status)
        self.assertIn("A  staged.txt", status)
        self.assertNotIn("staged.txt", sh(self.repo, "show", "--name-only", "--format=", r["commit"]))

    def test_dirty_backlog_is_refused(self):
        p = self.repo / "docs" / "BACKLOG.md"
        p.write_text(p.read_text(encoding="utf-8") + "\nsomeone editing\n", encoding="utf-8")
        r = self.add()
        self.assertEqual(r["error"], "BACKLOG_FILE_DIRTY")
        self.assertFalse((self.repo / "docs" / "tasks" / "PROJ-ROUTING-20261207.md").exists())

    def test_similar_items_reported(self):
        r = self.add(title="Деятельностная маршрутизация бесед по проектам", dry_run=True)
        self.assertEqual(r["status"], "DRY_RUN")
        self.assertTrue(r["similar"], r)
        self.assertEqual(sh(self.repo, "status", "--porcelain"), "")

    def test_git_env_of_caller_is_ignored(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": str(Path(self.tmp.name) / "nowhere"), "GIT_INDEX_FILE": "x"}):
            r = self.add()
        self.assertEqual(r["status"], "REGISTERED", r)

    def test_bad_input(self):
        self.assertEqual(self.add(task_id="bad id")["error"], "BAD_TASK_ID")
        self.assertEqual(self.add(title=" ")["error"], "TITLE_REQUIRED")
        self.assertEqual(bl.add(self.root, "nope", "X-1", "t")["error"], "UNKNOWN_PROJECT")

    def test_backlog_without_spec(self):
        r = self.add(spec_md="")
        self.assertEqual(r["status"], "REGISTERED", r)
        self.assertIsNone(r["spec"])

    def test_push_none_commits_only(self):
        self.set_registry({"kind": "git", "file": "docs/BACKLOG.md", "push": "none"})
        r = self.add()
        self.assertEqual(r["status"], "REGISTERED")
        self.assertFalse(r["publish"]["pushed"])
        self.assertNotEqual(sh(self.remote, "rev-parse", "main"), r["commit"])


class LocateTests(Base):
    def test_detect_and_ambiguity(self):
        self.set_registry(None)
        loc = bl.locate("proj")
        self.assertEqual(loc["file"], "docs/BACKLOG.md")
        self.assertEqual(loc["tasks_dir"], "docs/tasks")
        self.assertEqual(loc["push"], "ff")
        (self.repo / "BACKLOG_OTHER.md").write_text("x", encoding="utf-8")
        (self.repo / "docs" / "OPEN_BACKLOG.md").write_text("x", encoding="utf-8")
        self.assertEqual(bl.locate("proj")["file"], "docs/BACKLOG.md")      # the conventional name wins among several
        (self.repo / "docs" / "BACKLOG.md").unlink()
        loc = bl.locate("proj")
        self.assertEqual(loc["error"], "AMBIGUOUS_BACKLOG")
        self.assertEqual(sorted(loc["candidates"]), ["BACKLOG_OTHER.md", "docs/OPEN_BACKLOG.md"])
        self.assertEqual(bl.locate("proj", backlog="BACKLOG_OTHER.md")["file"], "BACKLOG_OTHER.md")
        self.assertEqual(bl.locate("proj", backlog="../evil.md")["error"], "BACKLOG_OUTSIDE_REPO")


class GetUpdateSearchTests(Base):
    def test_get_update_search(self):
        self.add()
        g = bl.get("proj", "PROJ-ROUTING-20261207")
        self.assertTrue(g["found"])
        self.assertEqual(g["status"], "open")
        self.assertTrue(g["committed"])
        self.assertIn("Подробная постановка", g["spec_files"][0]["text"])
        s = bl.search("proj", "маршрутизация проектам")
        self.assertTrue(any("PROJ-ROUTING" in h["text"] or "PROJ-ROUTING" in h["where"] for h in s["hits"]), s)
        u = bl.update(self.root, "proj", "PROJ-ROUTING-20261207", status="done", append_note="Уточнение владельца.")
        self.assertEqual(u["status"], "UPDATED", u)
        self.assertEqual(bl.get("proj", "PROJ-ROUTING-20261207")["status"], "done")
        spec = (self.repo / "docs" / "tasks" / "PROJ-ROUTING-20261207.md").read_text(encoding="utf-8")
        self.assertIn("Уточнение владельца.", spec)
        self.assertTrue(spec.startswith("# PROJ-ROUTING-20261207"))
        self.assertEqual(bl.update(self.root, "proj", "NOPE-1", status="done")["error"], "TASK_NOT_FOUND")
        self.assertEqual(bl.update(self.root, "proj", "PROJ-ROUTING-20261207")["error"], "NOTHING_TO_CHANGE")


class GoogleDocTests(Base):
    def test_google_doc_backlog(self):
        self.set_registry({"kind": "google_doc", "file": "DOCID"})
        store = {"text": "# Backlog\n- [ ] OLD-1 thing\n"}
        appended = []

        def read(file, offset=0, max_chars=40000):
            return {"text": store["text"][offset:offset + max_chars], "next_offset": None}

        def append(file, content, format="markdown"):
            appended.append(content)
            store["text"] += content
            return {"ok": True, "verification": {"ok": True}}

        r = self.add(doc_read=read, doc_append=append)
        self.assertEqual(r["status"], "REGISTERED", r)
        self.assertIn("Подробная постановка", appended[0])
        r2 = self.add(doc_read=read, doc_append=append)
        self.assertEqual(r2["status"], "ALREADY_EXISTS")
        self.assertEqual(len(appended), 1)


if __name__ == "__main__":
    unittest.main()
