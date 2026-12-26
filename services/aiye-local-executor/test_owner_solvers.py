import tempfile
import unittest
from pathlib import Path
from unittest import mock

import owner_solvers as S

BUG = {"id": "bug:01ABC", "kind": "bug", "title": "wrong_result: пусто", "do": "заказ вернул пусто", "why": "severity high", "source": "codex",
       "age": "5 мин", "open": {"type": "url", "url": "http://127.0.0.1:8765/bug/01ABC"}}


class SolversTest(unittest.TestCase):
    def test_context_has_problem_link_task_and_rules(self):
        t = S.context_text(BUG, "Почини")
        for part in ("заказ вернул пусто", "http://127.0.0.1:8765/bug/01ABC", "Почини", "VPN", "багрепорт", "bug:01ABC"):
            self.assertIn(part, t)
        self.assertIn(S.default_task(BUG), S.context_text(BUG))

    def test_plan_per_solver(self):
        ctx = Path("C:/x/ctx.md")
        with mock.patch("shutil.which", side_effect=lambda n: f"C:/bin/{n}.exe"):
            self.assertEqual(S.plan("claude", "C:/r", ctx)[0], "C:/bin/claude.exe")
            self.assertIn("ctx.md", S.plan("codex", "C:/r", ctx)[1])
            self.assertEqual(S.plan("cursor", "C:/r", ctx), ["C:/bin/cursor.exe", "C:/r"])
            hub = S.plan("hub", "C:/r", ctx)
            self.assertEqual(hub[1:3], ["submit", "--agent"])
            self.assertTrue(hub[-1] == "900")
            self.assertIn("--ticket", hub)
            self.assertEqual(S._hub_reason('{"ok": false, "message": "TICKET_REQUIRED: pass ticket=<KEY>"}', 2), "pass ticket=<KEY>")
            self.assertTrue(all(ord(c) < 128 for c in S.prompt_for(ctx)))
        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(S.plan("claude", "C:/r", ctx))

    def test_launch_errors_are_plain_and_success_opens_console_in_folder(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(S, "CTX_DIR", Path(d) / "ctx"):
            self.assertIn("папка не найдена", S.launch(BUG, "claude", str(Path(d) / "none"))["note"])
            self.assertFalse(S.launch(BUG, "???", d)["ok"])
            with mock.patch("shutil.which", return_value=None):
                self.assertIn("не найден", S.launch(BUG, "codex", d)["note"])
            calls = []
            with mock.patch("shutil.which", return_value="C:/bin/claude.exe"):
                r = S.launch(BUG, "claude", d, run=lambda argv, **kw: calls.append((argv, kw)))
            self.assertTrue(r["ok"])
            self.assertEqual(calls[0][1]["cwd"], d)
            self.assertTrue(list((Path(d) / "ctx").glob("bug_01ABC-*.md")))
            calls.clear()
            with mock.patch("shutil.which", return_value="C:/bin/cursor.exe"), mock.patch.object(S, "CURSOR_SETTLE_S", 0):
                c = S.launch(BUG, "cursor", d, run=lambda argv, **kw: calls.append(argv))
            self.assertIn("заказ вернул пусто", c["clipboard"])
            self.assertEqual(calls[0], ["C:/bin/cursor.exe", d])                       # folder first
            self.assertEqual(calls[1][1:3], ["--open-url", "--"])                        # then the prompt deep link
            self.assertTrue(calls[1][3].startswith("cursor://anysphere.cursor-deeplink/prompt?text=Read%20the%20file"))
            self.assertIn("Create Chat", c["note"])
            with mock.patch("shutil.which", return_value="C:/bin/claude.exe"):
                def boom(*a, **k):
                    raise OSError("нет доступа")
                self.assertIn("не запустилось", S.launch(BUG, "claude", d, run=boom)["note"])


if __name__ == "__main__":
    unittest.main()


class OrderTest(unittest.TestCase):
    def test_signal_is_explained_and_order_goes_to_the_named_branch(self):
        c = {"id": "alert:x", "kind": "alert", "do": "pantheon-runtimes: Не убраны рабочие копии агентов: 1. Ветки: aiye/exec-7421cad055e", "why": "", "title": "Хаб"}
        what, verdict = S.explain(c)
        self.assertIn("worktree", what)
        self.assertEqual(S.target(c)[1], "aiye/exec-7421cad055e")
        self.assertIn("корзину", S.default_task(c))
        two = dict(c, do="Ветки: aiye/exec-aaaaaa1 и aiye/exec-bbbbbb2")
        self.assertEqual(S.target(two)[1], "")          # two branches: no guess, main branch

    def test_submit_sends_to_the_hub_and_remembers_the_order(self):
        calls = []

        class R:
            returncode, stdout, stderr = 0, '{"job_id": "jx-abc123def456"}', ""
        import tempfile, pathlib
        old = (S.ORDERS_FILE, S.CTX_DIR)
        with tempfile.TemporaryDirectory() as d:
            S.CTX_DIR, S.ORDERS_FILE = pathlib.Path(d), pathlib.Path(d) / "orders.json"
            try:
                r = S.submit({"id": "alert:x", "kind": "alert", "do": "x", "title": "t"}, "auto", "сделай", run=lambda argv, **k: (calls.append(argv), R())[1])
                self.assertTrue(r["ok"])
                self.assertEqual(r["job"], "jx-abc123def456")
                self.assertEqual(S.orders()["alert:x"]["job"], "jx-abc123def456")
                self.assertIn("--ticket", calls[0])
                self.assertFalse(S.submit({"id": "a"}, "kimi", "x")["ok"])     # Kimi is listed but not configured
            finally:
                S.ORDERS_FILE, S.CTX_DIR = old
