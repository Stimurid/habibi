import json
import tempfile
import unittest
from pathlib import Path

from swarm_board import Board
from swarm_pull import advance


class PullTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board = Board(self.root / "sprint")
        budget = dict(max_seconds=900, max_rounds=3, max_tokens=1000)
        self.board.init("goal", "context", budget)
        self.board.add(dict(id="c", title="problem", acceptance="evidence", size="S",
                            scope=["out"], sprint="s", recipe="audit", budget=budget))
        self.sent = {}
        self.step(True)

    def step(self, publish=False):
        return advance(self.board, "c", self, self.root, publish)

    def card(self):
        return self.board.snapshot()["cards"]["c"]

    def job_dir(self, root, jid):
        return root / jid

    def json_read(self, path):
        return json.loads(path.read_text())

    def submit(self, root, req, external_job_id, **kwargs):
        (root / external_job_id).mkdir()
        self.sent[external_job_id] = req
        return external_job_id

    def reply(self, agent, text, tokens=10):
        jid = self.card()["poll"][agent]
        folder = self.root / jid
        receipt = dict(agent=agent, job_id=jid, state="SUCCEEDED", tokens=dict(input=tokens),
                       started_at="2026-12-26T01:01:01", ended_at="2026-12-26T01:01:03")
        (folder/"stdout.log").write_text(text, encoding="utf8")
        (folder/"receipt.json").write_text(json.dumps(receipt))

    def test_single_volunteer(self):
        self.reply("mai", "TAKE | compare ids")
        self.step()
        c = self.card()
        self.assertIsNone(c["owner"])
        with self.assertRaises(ValueError):
            self.board.claim("c", c["revision"], "mai")
        self.reply("tyumgu", "HELP | repeated receipt")
        job = self.step()
        self.assertIn("repeated receipt", self.sent[job]["prompt"])
        self.assertEqual(self.card()["owner"], "mai")
        self.step(True)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.card()["tokens"], 20)

    def test_no_volunteer(self):
        self.reply("mai", "PASS | insufficient time")
        self.reply("tyumgu", "ASK | clarify scope")
        self.assertIn("unclaimed", self.step())
        self.assertEqual(len(self.sent), 2)

    def test_short_question(self):
        self.reply("mai", "ASK | which timestamps?")
        self.reply("tyumgu","TAKE | sort events")
        path=self.root/self.card()["poll"]["mai"]/"receipt.json"
        path.write_text(json.dumps(dict(self.json_read(path),state="FAILED",error_class="suspect_empty")))
        self.step()
        self.assertEqual(self.card()["owner"],"tyumgu")
        self.assertEqual(self.card()["answers"]["mai"]["kind"],"ask")

    def test_failed_take(self):
        self.reply("mai", "TAKE | compare keys")
        self.reply("tyumgu","PASS | no capacity")
        path=self.root/self.card()["poll"]["mai"]/"receipt.json"
        path.write_text(json.dumps(dict(self.json_read(path),state="FAILED",error_class="suspect_empty")))
        self.assertIn("unclaimed",self.step())
        self.assertIsNone(self.card()["owner"])

    def test_invalid(self):
        self.reply("mai", "TAKE | method")
        self.reply("tyumgu", "I agree")
        self.assertIn("held", self.step())

    def test_limit(self):
        self.reply("mai", "TAKE | method", 1001)
        self.reply("tyumgu", "TAKE | method")
        self.step()
        self.assertEqual(self.card()["tokens"], 1011)
        self.assertEqual(len(self.sent), 2)

    def test_alternative_after_rejection(self):
        for a in ("mai", "tyumgu"):
            self.reply(a, "TAKE | method")
        job = self.step()
        c = self.card()
        self.board.receipt("c", c["revision"], c["fencing_token"],
                           dict(id=job, job_id=job, status="SUCCEEDED", tokens=5,
                                artifact="hub:out", output="answer"))
        self.board.review("c", self.card()["revision"], "third", True, False, "missed duplicate")
        self.assertEqual(self.step(), "reopen required")
        self.step(True)
        for a in ("mai", "tyumgu"):
            self.reply(a, "TAKE | revised method")
        new = self.step()
        self.assertNotEqual(c["owner"], self.card()["owner"])
        self.assertIn("missed duplicate", self.sent[new]["prompt"])
        self.assertEqual(len(self.card()["previous_polls"]), 1)

    def test_status_membership(self):
        import hub_kanban as k
        from unittest.mock import patch
        jid = self.card()["poll"]["mai"]
        def read(path, default):
            if path.name == "spec.json":
                return dict(external_transport="SWARM", purpose="swarm:sprint:c:proposal")
            return self.board.snapshot()
        with patch.object(self, "json_read_safe", read, create=True), patch.object(
                k, "observe", return_value=dict(tokens=5)):
            self.assertEqual(k.swarm_view(self.root, jid, self)["known_tokens"], 10)
            self.assertIsNone(k.swarm_view(self.root, "jx-000000000000", self))

    def test_race(self):
        for a in ("mai", "tyumgu"):
            self.reply(a, "TAKE | method")
        self.step()
        self.assertEqual(len(self.sent), 3)
        with self.assertRaises(ValueError):
            self.board.claim("c", self.card()["revision"]-2, "mai")
