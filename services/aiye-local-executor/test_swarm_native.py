import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch
import swarm_native as native
import swarm_sessions as sessions
import hub_kanban



class SessionTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.r = Path(t.name)

    def test_computer_receipt_does_not_own_observed_job(self):
        job = "jx-0123456789ab"
        owner = sessions.begin(self.r, "executor_submit", {})
        sessions.finish(self.r, "executor_submit", {}, dict(ok=True, job_id=job), owner)
        read = sessions.begin(self.r, "executor_computer_use", {})
        sessions.finish(self.r, "executor_computer_use", {},
                        dict(ok=True, computer_receipt="own", job_id=job), read)
        for ref, expected in (("computer:own", read), ("hub:"+job, owner)):
            self.assertEqual(sessions.view(self.r, ref)["sessions"][0]["id"], expected)

    def test_uzda_early_status(self):
        r=self.r
        card=sessions.begin(r,"executor_uzda_start",{})
        result=dict(ok=True,session=dict(id="UZTEST",state="RUNNING",turnsUsed=1))
        read=sessions.finish(r,"executor_uzda_status",{},result)
        self.assertNotEqual(read,card)
        sessions.finish(r,"executor_uzda_start",{},result,card)
        result["session"].update(state="DONE",turnsUsed=2)
        self.assertEqual(card,sessions.finish(r,"executor_uzda_status",{},result))
        self.assertEqual("DONE",sessions.view(r,card)["sessions"][0]["state"])

    def test_short_decisions(self):
        import diagnose
        spec=dict(agent="mai",external_transport="SWARM",mode="audit",purpose="swarm:jx-1:work:proposal")
        for text in ("ASK | What is the input?", "TAKE | Sort timestamps and compare both ends"):
            self.assertIsNone(diagnose.classify(spec,"SUCCEEDED",0,text,"",5,750))
            self.assertEqual(diagnose.classify(dict(spec,purpose="regular"),"SUCCEEDED",0,text,"",5,750)["class"],"suspect_empty")
        self.assertEqual(diagnose.classify(spec,"SUCCEEDED",0,"TAKE | ","",5,750)["class"],"suspect_empty")

    def test_catalog_binding(self):
        root=sessions.begin(self.r,"executor_submit",{})
        launches=0
        for op,(family,key,start) in sessions.ROUTES.items():
            if not start:
                continue
            launches+=1
            with self.subTest(op=op):
                sid=sessions.begin(self.r,op,{},root)
                self.assertTrue(sid)
                sessions.finish(self.r,op,{},dict(ok=True,**{key:"unit-"+op}),sid)
                card=sessions.view(self.r,family+":unit-"+op)["sessions"][0]
                self.assertEqual((card["id"],card["parent"]),(sid,root))
        self.assertEqual(len(sessions.view(self.r,root)["sessions"]),launches+1)

    def test_external(self):
        r=self.r
        a=sessions.begin(r,"executor_projectd_runtime_run",{})
        sessions.finish(r,"executor_projectd_runtime_run",{},dict(op_id="ar-1",status="RUNNING"),a)
        child=sessions.begin(r,"executor_chat_send",{},a)
        sessions.finish(r,"executor_chat_send",{"chat":"private"},dict(delivery_id="dl-1",sent=True),child)
        for _ in range(2):
            sessions.finish(r,"executor_uzda_result",dict(delivery_id="dl-1"),dict(ok=False,status="FAILED"))
        sessions.finish(r,"executor_projectd_runtime_result",dict(op_id="ar-1"),dict(status="DONE",text="private"))
        v=sessions.view(r,"projectd:ar-1")
        self.assertEqual({x["state"] for x in v["sessions"]},{"DONE","FAILED"})
        self.assertNotIn("private",json.dumps(v))
        self.assertEqual(len(sessions.view(r,child)["sessions"][0]["events"]),2)

    def test_skip(self):
        self.assertIsNone(sessions.begin(self.r,"executor_host_exec",{}))
        self.assertIsNone(sessions.begin(self.r,"executor_status",{}))
        for arg in ({"agent":"claude"},{"repo":"here"},{"after":"jx-1"}):
            self.assertIsNone(native.prepare(self.r,arg,dict(mode="audit",kind="reasoning"),None))

    def test_queue_deadline(self):
        import test_swarm_pull
        import swarm_pull
        hub=test_swarm_pull.PullTest()
        hub.setUp()
        self.addCleanup(hub.doCleanups)
        hub.reply("mai","TAKE | compare ids")
        hub.step()
        jid=hub.card()["poll"]["tyumgu"]
        path=hub.root/jid
        hub.json_read_safe=lambda p,default: hub.json_read(p) if p.exists() else default
        (path/"spec.json").write_text(json.dumps(dict(hub.sent[jid],external_transport="SWARM")))
        (path/"status.json").write_text(json.dumps(dict(state="QUEUED")))
        hub.board.clock=lambda:hub.card()["created"]+62
        def step():
            return swarm_pull.advance(hub.board,"c",hub,hub.root,award=lambda c,a:a)
        self.assertIn("waiting",step())
        self.assertTrue((path/"cancel.request").exists())
        self.assertIsNone(hub.card()["owner"])
        (path/"status.json").write_text(json.dumps(dict(state="CANCELLED",reason="cancelled in queue")))
        self.assertEqual(step(),"mai")
        self.assertEqual(hub.card()["answers"]["tyumgu"]["tokens"],0)

    def test_native(self):
        import test_swarm_pull
        hub=test_swarm_pull.PullTest()
        hub.root=self.r
        hub.sent={}
        hub.kanban=hub_kanban
        hub.json_write=lambda path,value:path.write_text(json.dumps(value))
        hub.set_status=lambda *args,**kwargs:None
        hub.validate=lambda spec,root:dict(spec,mode="audit",kind="reasoning",model="test")
        jid="jx-111111111111"
        folder=self.r/"incoming"/jid
        folder.parent.mkdir()
        folder.mkdir()
        (folder/"prompt.txt").write_text("private")
        hub.board=native.board_for(self.r,jid)
        hub.card=lambda:hub.board.snapshot()["cards"]["work"]
        import time
        spec=dict(mode="audit",kind="reasoning",max_seconds=120,swarm_call=dict(
            pool=["mai","tyumgu","gemini"],created=time.time(),original={"mode":"audit"},brief="public",phase="published"))
        with patch.object(native,"available",return_value=["mai","tyumgu","gemini"]):
            self.assertIsNone(native.gate(self.r,folder,spec,hub))
            self.assertNotIn("private",json.dumps(hub.sent))
            self.assertEqual(len(hub.sent),3)
            hub.reply("mai","",0)
            receipt=self.r/hub.card()["poll"]["mai"]/"receipt.json"
            receipt.write_text(json.dumps(dict(hub.json_read(receipt),state="TIMED_OUT")))
            hub.reply("gemini","TAKE | method")
            hub.reply("tyumgu","HELP | use ids")
            res=native.gate(self.r,folder,spec,hub)
            self.assertEqual(res["agent"],"gemini")
            self.assertEqual(hub.card()["job_id"],jid)
            self.assertEqual(native.summary(self.r,jid)["unknown_readers"],["mai"])
            self.assertEqual(native.summary(self.r,jid)["reserved_tokens"],4000)
            self.assertEqual(len(hub.sent),4)
            self.assertEqual(hub.sent[jid]["prompt"],"private")
            self.assertEqual(native.gate(self.r,folder,res,hub),res)
            self.assertEqual(native.summary(self.r,jid)["events"][-2:],["claim","bind"])
