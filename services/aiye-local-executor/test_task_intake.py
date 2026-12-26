import pathlib
import tempfile
import unittest

import task_intake as T


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.old = T.INBOX
        T.INBOX = pathlib.Path(self._d.name)

    def tearDown(self):
        T.INBOX = self.old
        self._d.cleanup()

    def test_counter_and_pages(self):
        self.assertEqual(T.counter(""), "вставь текст")
        self.assertEqual(T.pages("x" * 48000), 24)
        self.assertIn("48 000 знаков", T.counter("x" * 48000))

    def test_prompt_names_file_rules_and_placeholder(self):
        p = T.prompt(pathlib.Path("C:/x/intake.md"), 7, "Артикль", ["Артикль", "HYDRA"])
        self.assertIn("intake.md", p)
        self.assertIn('"id":7', p)
        self.assertIn("Артикль", p)
        self.assertIn("новых не выдумывай", p)

    def test_submit_saves_text_adds_placeholder_and_orders(self):
        added, text = [], "строка. " * 400
        def add(body):
            added.append(body)
            return {"ok": True, "ids": [5]}
        def order(card, agent, task, repo, *a, **k):
            self.assertEqual((agent, card["id"]), ("auto", "intake:5"))
            self.assertIn("intake-", task)
            return {"ok": True, "job": "jx-1"}
        r = T.submit(text, "", ["Артикль"], add, order)
        self.assertTrue(r["ok"])
        self.assertEqual(pathlib.Path(r["path"]).read_text(encoding="utf-8"), text.strip())
        self.assertEqual(added[0]["tasks"][0]["state"], "work")
        self.assertIn("jx-1", added[-1]["src"])

    def test_failed_order_keeps_text_and_marks_the_row(self):
        calls = []
        r = T.submit("текст " * 50, "HYDRA", [], lambda b: (calls.append(b), {"ok": True, "ids": [9]})[1], lambda *a, **k: {"ok": False, "note": "хаб отказал"})
        self.assertFalse(r["ok"])
        self.assertTrue(pathlib.Path(r["path"]).exists())
        self.assertEqual(calls[-1]["state"], "stuck")

    def test_too_short(self):
        self.assertFalse(T.submit("ок", "", [], lambda b: {"ok": True, "ids": [1]})["ok"])


if __name__ == "__main__":
    unittest.main()
