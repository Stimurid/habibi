import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import owner_queue as oq
import google_consent

NOW = datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)


def snap(broken=False, human=()):
    return {"auth_registry": {"items": [{"id": "telegram_aorus", "name": "Telegram на AORUS", "status": "broken" if broken else "ok",
                                         "detail": "слетел", "restore": "Войди в Downloads", "broken_since": "2026-12-24T10:00:00+00:00"}]},
            "treasurer": {"human_lines": list(human)}}


def job(root: Path, jid: str, agent: str, stderr: str, age_s: float = 60) -> None:
    d = root / "jobs" / jid
    d.mkdir(parents=True)
    (d / "spec.json").write_text(json.dumps({"agent": agent}), encoding="utf-8")
    (d / "stderr.log").write_text(stderr, encoding="utf-8")
    t = time.time() - age_s
    os.utime(d, (t, t))


class OwnerQueueTest(unittest.TestCase):
    def setUp(self):
        self._gc = google_consent.card                   # hermetic: the real token-write.json must not add a Google card here
        google_consent.card = lambda root: None
        self.addCleanup(lambda: setattr(google_consent, "card", self._gc))
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        (self.root / "jobs").mkdir()

    def tearDown(self):
        self._t.cleanup()

    def test_empty(self):
        v = oq.view(self.root, snap(), NOW)
        self.assertEqual((v["count"], v["cards"]), (0, []))

    def test_login_card_and_auto_close(self):
        v = oq.view(self.root, snap(broken=True), NOW)
        self.assertEqual([c["id"] for c in v["cards"]], ["login:telegram_aorus"])
        self.assertEqual(v["cards"][0]["severity"], "blocks_work")
        self.assertEqual(v["cards"][0]["open"]["match"], "Telegram")
        v = oq.view(self.root, snap(broken=False), NOW + timedelta(minutes=5))
        self.assertEqual(v["count"], 0)
        self.assertEqual(oq._load(self.root)["cards"], {})     # reaction forgotten with the cause

    def test_captcha_card_from_last_web_chat_job_only(self):
        job(self.root, "jx-000000000001", "qwen_web", "HUMAN: qwen_web provider_tripped: captcha", age_s=300)
        v = oq.view(self.root, snap(), NOW)
        self.assertEqual([(c["id"], c["kind"]) for c in v["cards"]], [("captcha:qwen_web", "captcha")])
        job(self.root, "jx-000000000002", "qwen_web", "", age_s=10)      # a later job went through: card closes itself
        self.assertEqual(oq.view(self.root, snap(), NOW)["count"], 0)

    def test_login_required_is_login_kind_and_other_agents_ignored(self):
        job(self.root, "jx-000000000003", "zai_web", "HUMAN: zai_web login_required: no login")
        job(self.root, "jx-000000000004", "codex", "HUMAN: codex x: y")
        v = oq.view(self.root, snap(), NOW)
        self.assertEqual([c["id"] for c in v["cards"]], ["login:zai_web"])

    def test_old_stop_expires(self):
        job(self.root, "jx-000000000005", "qwen_web", "HUMAN: qwen_web provider_tripped: x", age_s=oq.HUMAN_STOP_MAX_AGE_S + 60)
        self.assertEqual(oq.view(self.root, snap(), NOW)["count"], 0)

    def test_alert_id_ignores_changing_numbers(self):
        a = oq.view(self.root, snap(human=["HUMAN: заказ od-1 потратил 1858784 токенов >= 1000000"]), NOW)["cards"][0]["id"]
        b = oq.view(self.root, snap(human=["HUMAN: заказ od-1 потратил 1900000 токенов >= 1000000"]), NOW)["cards"][0]["id"]
        self.assertEqual(a, b)

    def test_snooze_hides_then_returns(self):
        oq.view(self.root, snap(broken=True), NOW)
        oq.act(self.root, "login:telegram_aorus", "snooze", 1, NOW)
        v = oq.view(self.root, snap(broken=True), NOW + timedelta(minutes=30))
        self.assertEqual((v["count"], v["hidden"]), (0, 1))
        self.assertEqual(oq.view(self.root, snap(broken=True), NOW + timedelta(hours=2))["count"], 1)

    def test_done_is_a_recheck_not_a_close(self):
        oq.view(self.root, snap(broken=True), NOW)
        oq.act(self.root, "login:telegram_aorus", "done", None, NOW)
        self.assertEqual(oq.view(self.root, snap(broken=True), NOW + timedelta(minutes=2))["count"], 0)
        v = oq.view(self.root, snap(broken=True), NOW + timedelta(minutes=11))
        self.assertEqual((v["count"], v["cards"][0]["state"]), (1, "still_broken"))
        self.assertIn("ещё видит", v["cards"][0]["why"])

    def test_done_then_fixed_closes(self):
        oq.view(self.root, snap(broken=True), NOW)
        oq.act(self.root, "login:telegram_aorus", "done", None, NOW)
        self.assertEqual(oq.view(self.root, snap(broken=False), NOW + timedelta(minutes=11))["count"], 0)

    def test_order_blocking_first(self):
        v = oq.view(self.root, snap(broken=True, human=["HUMAN: что-то"]), NOW)
        self.assertEqual([c["severity"] for c in v["cards"]], ["blocks_work", "attention"])

    def test_open_bugs_become_attention_cards_and_close_with_status(self):
        import json
        idx = self.root / "bugreports" / "index.jsonl"
        idx.parent.mkdir(parents=True)
        rows = [{"id": "bug-1", "title": "пусто", "kind": "wrong_result", "severity": "high", "from": {"label": "FSL-24", "client": "CHATGPT", "channel": "chatgpt", "cwd": "C:\\x"}, "received_at": "2026-12-25T10:00:00+00:00", "status": "open"},
                {"id": "bug-2", "title": "старый", "kind": "ux", "received_at": "2026-12-24T10:00:00+00:00", "status": "open"},
                {"id": "bug-2", "title": "старый", "kind": "ux", "received_at": "2026-12-24T10:00:00+00:00", "status": "resolved"}]
        idx.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        v = oq.view(self.root, snap(), NOW)
        bugs = [c for c in v["cards"] if c["kind"] == "bug"]
        self.assertEqual([c["id"] for c in bugs], ["bug:bug-1"])
        self.assertEqual((bugs[0]["severity"], bugs[0]["open"]["type"]), ("attention", "url"))
        self.assertTrue(bugs[0]["open"]["url"].endswith("/bug/bug-1"))
        self.assertEqual(bugs[0]["source"], "FSL-24 / CHATGPT / chatgpt")
        self.assertNotIn("cwd", bugs[0]["why"])

    def test_ignore_closes_a_bug_for_good_and_only_a_bug(self):
        import bugreports
        bid = bugreports.report_bug(self.root, "ux", "x", "body", snapshot_fn=lambda: {}, call_log_fn=lambda _c: None, version="t")["id"]
        self.assertEqual([c["id"] for c in oq.view(self.root, snap(), NOW)["cards"] if c["kind"] == "bug"], ["bug:" + bid])
        oq.act(self.root, "bug:" + bid, "ignore")
        self.assertEqual(bugreports.get(self.root, bid)["status"], "wont_fix")
        oq._sum_cache.update(at=0.0, val=None)
        self.assertEqual([c for c in oq.view(self.root, snap(), NOW)["cards"] if c["kind"] == "bug"], [])
        with self.assertRaises(ValueError):
            oq.act(self.root, "alert:x", "ignore")

    def test_bad_input_refused(self):
        with self.assertRaises(ValueError):
            oq.act(self.root, "x y", "done")
        with self.assertRaises(ValueError):
            oq.act(self.root, "ok", "delete")


if __name__ == "__main__":
    unittest.main()


class SourceOutageCardTest(unittest.TestCase):
    def test_dead_mirrors_are_an_alert_an_agent_can_fix_not_a_login(self):
        snap = {"auth_registry": {"items": [
            {"id": "lane_libgen", "name": "LibGen (источник Индаго)", "status": "broken", "detail": "LibGen: не отвечает ни одно зеркало (libgen.li); Индаго не найдёт тексты", "restore": "Найти живое зеркало"},
            {"id": "github", "name": "GitHub", "status": "broken", "detail": "GitHub: токен не принят", "restore": "gh auth login"}]}}
        cards = {c["source"]: c for c in oq._from_auth(snap)}
        self.assertEqual(cards["lane_libgen"]["kind"], "alert")
        self.assertNotIn("Войди", cards["lane_libgen"]["do"])
        self.assertEqual(cards["github"]["kind"], "login")
        self.assertIn("gh auth login", cards["github"]["why"])
