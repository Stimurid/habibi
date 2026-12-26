import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
import swarm_exchange as x
import swarm_native as native
import swarm_sessions as sessions
import swarm_pull


class Exchange(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root=Path(directory.name)
        (self.root/"swarm-live.enabled").touch()

    def offer(self,route="executor_proc_start"):
        p=x.exchange(self.root,"publish",route,"Synthetic task",["left","right"],acceptance="Evidence")
        self.assertIsNone(p["owner"])
        self.assertTrue(p.pop("ok"))
        self.assertIn(p,x.exchange(self.root,"list",actor="left")["offers"])
        return p["swarm_id"]

    def choose(self,route="executor_proc_start"):
        sid=self.offer(route)
        claim=dict(card=sid,actor="left",key="a"*32)
        v=x.exchange(self.root,"respond",decision="take",reason="can execute",**claim)
        self.assertIsNone(v["owner"])
        v=x.exchange(self.root,"respond",card=sid,actor="right",decision="pass",reason="busy")
        self.assertEqual(v["owner"],"left")
        self.assertNotIn(claim["key"],json.dumps(v))
        return claim

    def test_each_adapter(self):
        for route in sorted(x.ROUTES):
            with self.subTest(route=route):
                claim=self.choose(route)
                with self.assertRaises(ValueError):
                    x.consume(self.root,route,dict(claim,key="b"*32))
                with self.assertRaises(ValueError):
                    x.consume(self.root,"wrong",claim)
                sid=x.consume(self.root,route,claim)
                with self.assertRaises(ValueError):
                    x.consume(self.root,route,claim)
                k=sessions.ROUTES[route][1]
                sessions.finish(self.root,route,{},dict(ok=True,status="RUNNING",**{k:"test"+sid}),sid)
                self.assertEqual(sessions.view(self.root,sid)["sessions"][0]["participation"]["state"],"running")

    def test_race_and_review(self):
        claim=self.choose()
        def go(n):
            try:
                return x.consume(self.root,"executor_proc_start",claim)
            except ValueError:
                return None
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(bool(s) for s in pool.map(go,range(2))),1)
        sid=claim["card"]
        sessions.finish(self.root,"executor_proc_start",{},dict(ok=True,proc_id="p-1",state="running"),sid)
        sessions.finish(self.root,"executor_proc_read",dict(proc_id="p-1"),dict(ok=True,exit=0,running=False))
        with self.assertRaises(ValueError):
            x.exchange(self.root,"review",card=sid,actor="left",decision="accept",reason="self")
        self.assertEqual(x.exchange(self.root,"review",card=sid,actor="other",decision="accept",reason="checked")["state"],"done")

    def test_order_visible_before_assignment(self):
        import executor
        import hub_kanban
        root=self.root
        job="jx-112233445566"
        folder=native.board_for(root,job).root
        folder.mkdir(parents=True)
        raw=dict(agent="auto",mode="code",order_id="od-112233445566",step_id="author")
        executor.json_write(folder/"request.json",dict(swarm_call=dict(original=raw)))
        card=hub_kanban.sync(root,job,executor)
        self.assertEqual((card["agent"],card["state"],card["order"]),(None,"QUEUED",raw["order_id"]))
        executor.json_write(folder/"decision.json",dict(state="CANCELLED",reason="no volunteer"))
        self.assertEqual(hub_kanban.sync(root,job,executor)["column"],"stopped")
        self.assertFalse((root/"jobs"/job).exists())

    def test_host_exit_and_recovery(self):
        route = "executor_host_exec"
        for code, recent in ((0, False), (124, False), (0, True), (1, True)):
            sid = x.consume(self.root, route, self.choose(route))
            ref = "hk-" + sid
            result = dict(call_id=ref, exit=code)
            if recent:
                sessions.finish(self.root, route, {}, dict(call_id=ref, status="RUNNING"), sid)
                other = dict(call_id="unrelated", terminal=True, exit=0)
                read = "executor_host_exec_recent"
                self.assertIsNone(sessions.finish(self.root, read, dict(call_id=ref), dict(calls=[other])))
                sessions.finish(self.root, read, dict(call_id=ref),
                                dict(calls=[other, dict(result, terminal=True, status="DONE")]))
            else:
                sessions.finish(self.root, route, {}, result, sid)
            row = sessions.view(self.root, sid)["sessions"][0]
            self.assertEqual(row["state"], "failed" if code else "finished")
            self.assertEqual(row["participation"]["state"] == "review", code == 0)

    def test_inline_results_are_scoped_and_private(self):
        receipts = set()
        for route, data, expected in [
                ("executor_host_run", dict(ok=True, exit=0, output="private-text"), "review"),
                ("executor_host_run", dict(ok=True, exit=0, output="private-text"), "review"),
                ("executor_mcp_call", dict(ok=True, result=dict(text="private-text")), "review"),
                ("executor_mcp_call", dict(ok=True, result=dict(ok=False)), "frozen"),
                ("executor_mcp_call", dict(ok=True, result=""), "running")]:
            sid = x.consume(self.root, route, self.choose(route))
            sessions.finish(self.root, route, {}, data, sid)
            row = sessions.view(self.root, sid)["sessions"][0]
            self.assertNotIn("private-text", json.dumps(row))
            self.assertEqual(row["participation"]["state"], expected)
            receipts.add(row["refs"][0])
        self.assertEqual(len(receipts), 5)

    def test_no_take(self):
        sid=self.offer()
        for actor,decision in (("left","ask"),("right","help")):
            v=x.exchange(self.root,"respond",card=sid,actor=actor,decision=decision,reason="need input")
        self.assertEqual(v["state"],"frozen")
        self.assertIsNone(v["owner"])

    def test_admission_is_not_execution(self):
        import swarm_board
        b=native.board_for(self.root,"jx-0123456789ab")
        limits=dict(max_seconds=300,max_tokens=16000,max_rounds=1)
        b.init("test","test",limits)
        c=b.add(dict(id="work",title="work",scope=["code"],recipe="native",acceptance="tests",
                     size="S",sprint="native",budget=limits))
        c=b.claim("work",c["revision"],"worker",1000)
        c=b.bind("work",c["revision"],c["fencing_token"],"job")
        b.clock=lambda:c["created"]+500
        c=b.receipt("work",c["revision"],c["fencing_token"],dict(id="job",job_id="job",
                    status="SUCCEEDED",artifact="branch",tokens=20000,seconds=450))
        self.assertEqual(c["state"],"review")
        self.assertEqual(c["tokens"],20000)
        self.assertEqual(c["admission_usage"]["tokens"],0)

    def test_live_plan_hints_cannot_preassign_moves(self):
        import plan
        rec=dict(plan_id="pl-111111111111",state="PROPOSED",goal="Check the test journal for overlap",
                 repo=None,ref=None,references=[],scenarios=[],ticket="test",decision_id=None,
                 client="test",urgency="now",deliver_by=None,moves=[
                    dict(id="a",title="read",prompt="extract",role="analyze",depends_on=[],produces="text",agent_hint="cursor"),
                    dict(id="b",title="check",prompt="check",role="review",depends_on=["a"],produces="text",agent_hint="codex")])
        plan._save(self.root,rec)
        submitted=[]
        def capture(root,s):
            submitted.append(s)
            return "jx-"+str(len(submitted))*12
        plan.accept(self.root,rec["plan_id"],capture,"fixture")
        self.assertEqual([s["agent"] for s in submitted],["auto","auto"])
        self.assertEqual(submitted[1]["after"],"jx-111111111111")

    def test_delayed_metering(self):
        import test_swarm_pull
        h=test_swarm_pull.PullTest()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.reply("mai","TAKE | I can do it")
        path=h.root/h.card()["poll"]["mai"]/"receipt.json"
        r=h.json_read(path)
        del r["tokens"]
        path.write_text(json.dumps(r))
        def step():
            return swarm_pull.advance(h.board,"c",h,h.root,award=lambda c,a:a)
        self.assertIn("waiting",step())
        self.assertEqual(h.card()["answers"],{})
        h.reply("mai","TAKE | I can do it",20)
        h.reply("tyumgu","PASS | no time",30)
        self.assertEqual(step(),"mai")
        self.assertEqual(h.card()["tokens"],50)
