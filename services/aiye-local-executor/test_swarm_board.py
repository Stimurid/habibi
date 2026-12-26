import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from swarm_board import Board, parse_message, validate_sprint


class KeeperTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100
        self.b = Board(self.root, lambda: self.now)
        self.budget = dict(max_tokens=1000, max_rounds=3, max_seconds=2000)
        self.b.init("Resolve question", "Question\nEvidence", dict(self.budget, max_rounds=9), wip=2, reviews=1)
        self.n = 0

    def add(self, cid="A", **kwargs):
        spec = dict(id=cid, title="Check", size="S", acceptance="source verified", scope=[cid],
                    budget=self.budget, recipe="research", sprint="s1")
        return self.b.add({**spec, **kwargs})

    def claim(self, c, owner="MAI"):
        x = self.b.claim(c["id"], c["revision"], owner, lease_s=20)
        self.n += 1
        return self.b.bind(c["id"], x["revision"], x["fencing_token"], f"job-{self.n}")

    def data(self, c, **kwargs):
        return {**dict(id=c["job_id"], job_id=c["job_id"], status="SUCCEEDED", artifact="proof",
                       tokens=10, seconds=1, branch="retained"), **kwargs}

    def receive(self, c, **kwargs):
        return self.b.receipt(c["id"], c["revision"], c["fencing_token"], self.data(c, **kwargs))

    def test_schemas(self):
        problem = dict(problem="p", acceptance="a", budget=self.budget, duration="week", recipe="research")
        self.assertEqual(validate_sprint(problem), problem)
        with self.assertRaises(ValueError):
            validate_sprint(dict(problem, budget={}))
        result = dict(problem="p", result="answer", gaps="none", decisions="none", cost="10")
        self.assertEqual(validate_sprint(result, "RESULT"), result)
        with self.assertRaises(ValueError):
            validate_sprint(dict(result, gaps=None), "RESULT")
        for spec in ({"id": "../x"}, {"size": "L"}, {"budget": {}}, {"scope": []},
                     {"budget": dict(self.budget, max_rounds=4)}, {"depends_on": ["future"]}):
            with self.assertRaises(ValueError):
                self.add(**spec)
        self.add()
        self.add("B", parent="A")
        self.add("C", parent="B")
        with self.assertRaises(ValueError):
            self.add("D", parent="C")

    def test_handoff(self):
        self.add("Z")
        self.add("C")
        self.add("B", depends_on=["Z"])
        self.assertEqual(self.b.ready(), ["Z", "C"])
        c = self.claim(self.b.snapshot()["cards"]["Z"])
        rev = self.b.snapshot()["revision"]
        x = self.receive(c)
        self.assertEqual(x["state"], "review")
        self.assertFalse(self.b.ready())
        self.assertEqual(x, self.receive(c))
        with self.assertRaises(ValueError):
            self.receive(c, tokens=99)
        with self.assertRaises(ValueError):
            self.b.review("Z", x["revision"], c["owner"], True, True, "self")
        restored = Board(self.root, lambda: self.now)
        self.assertEqual(restored.review("Z", x["revision"], "reviewer", True, True, "reference")["state"], "done")
        self.assertIn("B", self.b.ready())
        self.assertTrue(self.b.wake(rev))
        self.assertFalse(self.b.wake(self.b.snapshot()["revision"]))
        self.assertEqual(self.b.snapshot()["tokens"], 10)
        (self.root / "board.md").unlink()
        restored.rebuild()
        self.assertLessEqual(len((self.root / "board.md").read_text()), 2000)
        self.assertEqual(json.loads((self.root / "cards/Z.md").read_text().splitlines()[1])["state"], "done")

    def test_race(self):
        c = self.add()
        def race(owner):
            try:
                return self.b.claim("A", c["revision"], owner)["owner"]
            except ValueError:
                return None
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(bool(v) for v in pool.map(race, ["a", "b"])), 1)

    def test_limits(self):
        self.claim(self.add(scope=["DIR"]))
        self.add("B", scope=["dir/foo"])
        self.assertNotIn("B", self.b.ready())
        self.claim(self.add("C"))
        self.add("D")
        self.assertFalse(self.b.ready())

    def test_lease(self):
        c = self.claim(self.add())
        with self.assertRaises(ValueError):
            self.b.heartbeat("A", c["revision"], "wrong-token")
        self.now += 21
        self.assertEqual(self.b.tick()["expired"], ["A"])
        with self.assertRaises(ValueError):
            self.receive(c)
        with self.assertRaises(ValueError):
            self.b.reconcile("A", c["revision"], self.data(c, status="UNKNOWN"))
        x = self.b.reconcile("A", c["revision"], self.data(c))
        self.assertEqual(x["state"], "review")

    def test_no_double_dispatch(self):
        c = self.claim(self.add())
        self.now += 21
        x = self.b.reconcile("A", c["revision"], self.data(c, status="ABSENT", artifact=None))
        self.assertEqual(x["state"], "ready")
        y = self.claim(x)
        with self.assertRaises(ValueError):
            self.b.receipt("A", y["revision"], c["fencing_token"], self.data(y))

    def test_messages(self):
        c = self.claim(self.add())
        msg = "SWARM_MSG v1 | card=A | kind=ask | why?"
        x = self.receive(c, output=msg)
        self.assertEqual(x["state"], "question")
        y = self.b.answer("A", x["revision"], "Get source 2")
        self.assertEqual(y["state"], "ready")
        z = self.receive(self.claim(y), output=msg.replace("ask", "abstain"))
        self.assertEqual(z["attempts"], 1)
        self.assertEqual(len(self.b.context("A")["notes"]), 3)
        with self.assertRaises(ValueError):
            parse_message(msg + "x" * 500, "A")
        for defect in (dict(truncated=True), dict(output=msg.replace("A |", "B |")),
                       dict(output=msg.replace("ask", "done"), artifact=None)):
            self.assertEqual(self.receive(self.claim(self.add("B" + str(self.n))), **defect)["state"], "rework")

    def test_no_progress(self):
        c = self.add()
        for i in range(2):
            x = self.receive(self.claim(c))
            c = self.b.review("A", x["revision"], "judge", False, False, "missing source")
        self.assertEqual(c["state"], "frozen")
        self.assertEqual(c["reason"], "NO_PROGRESS")
        self.assertEqual(c["artifacts"][0]["branch"], "retained")
        self.assertEqual(self.b.thaw("A", c["revision"])["state"], "ready")

    def test_round_cap(self):
        c = self.add(budget=dict(self.budget, max_rounds=2))
        for reason in ("timeout", "server error"):
            c = self.receive(self.claim(c), status="FAILED", failure_signature=reason)
        self.assertEqual(c["reason"], "ROUND_CAP")

    def test_breaker(self):
        c = self.receive(self.claim(self.add()), status="FAILED", failure_signature="HTTP 429")
        with self.assertRaises(ValueError):
            self.claim(c)
        self.now += 301
        self.assertEqual(self.claim(c)["state"], "running")

    def test_budget(self):
        self.add("B")
        c = self.receive(self.claim(self.add()), tokens=1001)
        self.assertEqual(c["reason"], "BUDGET_CAP")
        self.assertEqual(self.b.snapshot()["cards"]["B"]["state"], "frozen")

    def test_review_queue(self):
        a = self.claim(self.add("A"))
        b = self.claim(self.add("B"), "local")
        x = self.receive(a, model="familyA/model")
        y = self.receive(b)
        self.assertEqual(y["state"], "review_pending")
        with self.assertRaises(ValueError):
            self.b.review("A", x["revision"], "familyA/model", True, True, "reference")
        self.b.review("A", x["revision"], "independent", True, True, "reference")
        z = self.b.snapshot()["cards"]["B"]
        self.assertEqual(z["state"], "review")
        self.assertEqual(z["job_id"], b["job_id"])

    def test_inflight_receipt_after_budget(self):
        a = self.claim(self.add("A"))
        b = self.claim(self.add("B"), "local")
        self.receive(a, tokens=1005)
        with self.assertRaises(ValueError):
            self.b.heartbeat("B", b["revision"], b["fencing_token"])
        self.assertEqual(self.receive(b)["state"], "frozen")
        self.assertEqual(self.b.snapshot()["tokens"], 1015)

    def test_manual_freeze_thaw(self):
        c = self.add()
        frozen = self.b.freeze("A", c["revision"], "pause")
        self.assertEqual(frozen["state"], "frozen")
        self.assertEqual(self.b.thaw("A", frozen["revision"])["state"], "ready")
        self.now += 601
        self.assertTrue(self.b.tick()["stalled"])
