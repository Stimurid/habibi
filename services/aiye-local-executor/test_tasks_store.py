import json
import tempfile
import unittest
from pathlib import Path

import owner_widget_tasks as w
import tasks_store as store

CID = "6b0ae034-8a74-83ea-a5d3-1701dd5f7d18"
LINK = f"https://chatgpt.com/g/g-p-abc/c/{CID}?x=1"


def titles(_cid):
    return ("Продолжить рабочий цикл", "chatgpt-secondary", "АРтикль")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def add(self, **item):
        return store.act(self.root, {"action": "add", "tasks": [item]}, titles)["ids"][0]

    def one(self, tid):
        return next(t for t in store.view(self.root)["tasks"] if t["id"] == tid)

    def test_defaults_and_project_from_chat_project_name(self):
        t = self.one(self.add(chat=LINK, title="  "))
        self.assertEqual((t["title"], t["project"], t["state"], t["chat"]["url"]), ("продолжить работу", "Артикль", "work", f"https://chatgpt.com/c/{CID}"))
        self.assertEqual(self.one(self.add(title="x"))["project"], "")                    # no name anywhere -> не разобрано
        self.assertEqual(self.one(self.add(chat=LINK, project=""))["project"], "")       # the owner's choice wins

    def test_done_is_reversible_and_nothing_is_deleted(self):
        tid = self.add(title="a", project="HYDRA")
        store.act(self.root, {"action": "update", "id": tid, "done": True})
        self.assertTrue(self.one(tid)["done"])
        store.act(self.root, {"action": "update", "id": tid, "done": False, "urgent": True, "state": "wait"})
        self.assertEqual((self.one(tid)["done"], self.one(tid)["urgent"], self.one(tid)["state"]), (False, True, "wait"))

    def test_bad_requests_change_nothing(self):
        tid = self.add(title="a")
        before = store.path(self.root).read_text(encoding="utf-8")
        for bad in ({"action": "update", "id": tid, "state": "nope"}, {"action": "update", "id": 99, "done": True},
                    {"action": "add", "tasks": [{"chat": "https://example.com/c/1"}]}, {"action": "delete", "id": tid}):
            with self.assertRaises(ValueError):
                store.act(self.root, bad, titles)
        self.assertEqual(store.path(self.root).read_text(encoding="utf-8"), before)

    def test_damaged_file_is_never_overwritten(self):
        store.path(self.root).parent.mkdir(parents=True)
        store.path(self.root).write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.add(title="a")
        self.assertEqual(store.path(self.root).read_text(encoding="utf-8"), "{broken")

    def test_suggest_proposes_and_saves_nothing(self):
        def read(cid, _src, a, b, _branch, _max):
            return {"messages_total": 10, "messages": [{"role": "assistant", "text": f"{a}..{b}"}]}
        answer = 'вот: [{"title":"Принять план","state":"wait"},{"title":"","state":"work"},{"title":"Импорт","state":"??"}]'
        r = store.suggest(CID, read, lambda prompt: answer if "7..9" in prompt else "[]")
        self.assertEqual(r["items"], [{"title": "Принять план", "state": "wait"}, {"title": "Импорт", "state": "plan"}])
        self.assertFalse(store.path(self.root).exists())
        self.assertFalse(store.suggest(CID, lambda *a: {"ok": False}, None)["ok"])


def t(i, state="work", project="Артикль", line="Док", urgent=False, **kw):
    return {"id": i, "title": f"t{i}", "state": state, "project": project, "line": line, "urgent": urgent, "done": False, "chat": None, **kw}


class ViewTest(unittest.TestCase):
    TASKS = [t(1, "work"), t(2, "plan"), t(3, "wait"), t(4, "plan", urgent=True), t(5, "stuck", "HYDRA", ""), t(6, "work", ""), t(7, "wait", done=True)]

    def test_now_is_urgent_then_waiting_and_skips_plans(self):
        v = w.build_tasks(self.TASKS)
        self.assertEqual([r["id"] for r in v["rows"]], [4, 3, 5, 1])
        self.assertEqual([n for _k, _l, n in v["tabs"]], [4, 2, 1])
        self.assertEqual(w.counts(self.TASKS), (1, 1))

    def test_drill_down_and_unsorted(self):
        self.assertEqual([r["group"] for r in w.build_tasks(self.TASKS, "projects")["rows"]], ["Артикль", "HYDRA"])
        self.assertEqual([r["group"] for r in w.build_tasks(self.TASKS, "projects", "HYDRA")["rows"]], [w.NO_LINE])
        self.assertEqual([r["id"] for r in w.build_tasks(self.TASKS, "projects", "HYDRA", w.NO_LINE)["rows"]], [5])
        self.assertEqual([r["id"] for r in w.build_tasks(self.TASKS, "un")["rows"]], [6])

    def test_picked_task_stays_on_screen(self):
        many = [t(i) for i in range(1, 15)]
        v = w.build_tasks(many, sel=13)
        self.assertEqual((v["page"], v["sel"]), (2, 13))
        self.assertEqual(w.build_tasks(many, page=9)["page"], 2)

    def test_continue_prompt_names_the_chat_and_the_reader(self):
        task = t(1, chat={"id": CID, "title": "Цикл", "account": "a2"})
        self.assertIn("thoth_read_chat(chat_id=\"" + CID, w.continue_prompt(task, "agent"))
        self.assertIn("executor_chat_get", w.continue_prompt(task, "gpt"))
        self.assertIn("Задача: t1", w.continue_prompt(task, "gpt"))


if __name__ == "__main__":
    unittest.main()
