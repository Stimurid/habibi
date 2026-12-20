import test_support  # noqa: F401
import hashlib
import json
import sqlite3
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import daily_token_cap as cap
import project_budget_history as history
from project_token_ledger import ProjectPolicy, ProjectTokenLedger, Refused


class HistoryTests(unittest.TestCase):
    def setUp(self):
        _hold=__import__("unittest.mock").mock.patch.object(cap,"HOLD_ENFORCED",True); _hold.start(); self.addCleanup(_hold.stop)  # exercises the hold mechanism; the shipped default is off (owner 2026-12-14)
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        for name in ("jobs","jobs-archive","orders","plans","project","qa"):
            (self.root/name).mkdir()
        self.repo=str(self.root/"project")
        self.audit=self.root/"qa"/"audit.json"
        self.dest=self.root/"qa"/"history.sqlite3"
        self.index=[]

    def job(self,i,*,measured=True,order=None,links=None,prov=None):
        jid=f"jx-{i:012x}"
        p=self.root/"jobs-archive"/jid
        p.mkdir()
        spec={"repo":self.repo,"agent":"codex","model":"fixture","client":"CHATGPT",
              "prompt_sha256":"a"*64,"order_id":order}
        spec.update(links or {})
        tokens={"source":"measured" if measured else "unknown",
                "input":12 if measured else 0,"output":8 if measured else 0,
                "cache":1000 if measured else 0,
                "provenance":([f"fixture-{i}"] if measured else []) if prov is None else prov}
        r={k:spec.get(k) for k in ("repo","agent","model","client","prompt_sha256","order_id","retry_of")}
        r.update(job_id=jid,state="SUCCEEDED",started_at="2026-11-23T10:00:00+00:00",
                 ended_at="2026-11-23T10:01:00+00:00",tokens=tokens,
                 usage_tokens=20 if measured else 0)
        (p/"spec.json").write_bytes(json.dumps(spec).encode())
        raw=json.dumps(r).encode()
        (p/"receipt.json").write_bytes(raw)
        self.index.append({"job_id":jid,"archive_area":"jobs-archive",
                           "receipt_sha256":hashlib.sha256(raw).hexdigest(),
                           "state":"SUCCEEDED","agent":"codex","model":"fixture",
                           "date_utc_start":"2026-11-23","source":tokens["source"],
                           "input":tokens["input"],"output":tokens["output"],"cache_reported":tokens["cache"]})
        return jid,p

    def rewrite_receipt(self,jid,p,change):
        r=json.loads((p/"receipt.json").read_bytes())
        change(r)
        raw=json.dumps(r).encode()
        (p/"receipt.json").write_bytes(raw)
        row=next(x for x in self.index if x["job_id"]==jid)
        row["receipt_sha256"]=hashlib.sha256(raw).hexdigest()

    def write_audit(self,**updates):
        m=[r for r in self.index if r["source"]=="measured"]
        d={"schema":"vazuf.hub-retained-receipt-audit.v1",
           "scope":"fixture partial history","window_utc":["2026-11-22T00:00:00+00:00","2026-12-09T00:00:00+00:00"],
           "jobs":len(self.index),"receipt_index":self.index,"measured_jobs":len(m),
           "unknown_or_other_jobs":len(self.index)-len(m),"input":sum(r["input"] for r in m),
           "output":sum(r["output"] for r in m),"cache_reported_separate":sum(r["cache_reported"] for r in m),
           "provenance_ids_seen":len(m),"provenance_ids_shared_between_jobs":0,
           "bounded_stop":False,"metadata_errors":{"missing_receipt":1},
           "directories_seen":100,"receipts_examined":10,"receipts_skipped_by_mtime":89}
        d.update(updates)
        raw=json.dumps(d).encode()
        self.audit.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def migrate(self,**audit_changes):
        return history.import_history(self.root,self.audit,self.write_audit(**audit_changes),self.repo,self.dest)

    def reject(self,reason,**updates):
        with self.assertRaisesRegex(Refused,reason):
            self.migrate(**updates)
        self.assertFalse(self.dest.exists())

    def test_exact_measured_unknown_and_incomplete_workflow_quarantined(self):
        jid,_=self.job(1,order="od-111111111111")
        self.job(2,measured=False,order="pl-222222222222",links={"after":jid})
        self.job(3,order="od-333333333333")
        (self.root/"orders"/"od-111111111111.json").write_text(json.dumps({"order_id":"od-111111111111","repo":self.repo}))
        (self.root/"plans"/"pl-222222222222.json").write_text(json.dumps({"plan_id":"pl-222222222222","repo":self.repo}))
        result=self.migrate()
        totals=result["manifest"]["totals"]
        self.assertEqual((totals["jobs"],totals["measured_jobs"],totals["unknown_jobs"]), (3,2,1))
        self.assertEqual((totals["input"],totals["output"],totals["cache_reported_separately"]),(24,16,2000))
        self.assertEqual((totals["orders"],totals["plans"],totals["missing_orders"],totals["missing_plans"]),(2,1,1,0))
        self.assertEqual((totals["jobs_with_missing_workflow"],totals["links"],totals["missing_links"]),(1,1,0))
        self.assertFalse(result["manifest"]["coverage_complete"])
        self.assertEqual(history.verify_history(self.dest,result["payload_sha256"]),result["manifest"])
        with closing(sqlite3.connect(self.dest)) as db, db:
            self.assertEqual(db.execute("SELECT policy,stopped FROM meta").fetchone(),(history.MARKER,1))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone(),(0,))
            self.assertEqual(db.execute("SELECT measured_input,measured_output FROM historical_receipts WHERE usage_state='UNKNOWN'").fetchone(),(None,None))
        policy=ProjectPolicy("fixture","e"*64,"UTC",100,80,2,3,100,2)
        ledger=ProjectTokenLedger(self.dest,policy)
        with self.assertRaisesRegex(Refused,"HISTORY_QUARANTINED"):
            ledger.reserve("jx-444444444444","jx-444444444444","c"*64,10,0)

    def test_history_payload_deterministic(self):
        self.job(1)
        digest=self.write_audit()
        first=history.collect_history(self.root,self.audit,digest,self.repo)
        second=history.collect_history(self.root,self.audit,digest,self.repo)
        self.assertEqual(first,second)

    def test_missing_link_retained_as_missing(self):
        self.job(1,links={"after":"jx-222222222222"})
        result=self.migrate()
        self.assertEqual(result["manifest"]["totals"]["missing_links"],1)

    def test_existing_dest_never_overwritten(self):
        self.job(1)
        self.dest.write_bytes(b"untouched")
        with self.assertRaises(FileExistsError):
            self.migrate()
        self.assertEqual(self.dest.read_bytes(),b"untouched")

    def test_audit_hash_pin(self):
        self.job(1)
        self.write_audit()
        with self.assertRaisesRegex(Refused,"HISTORY_AUDIT_HASH_MISMATCH"):
            history.import_history(self.root,self.audit,"f"*64,self.repo,self.dest)
        self.assertFalse(self.dest.exists())

    def test_receipt_changed_after_audit(self):
        _,p=self.job(1)
        pin=self.write_audit()
        (p/"receipt.json").write_bytes((p/"receipt.json").read_bytes()+b" ")
        with self.assertRaisesRegex(Refused,"HISTORY_RECEIPT_HASH_MISMATCH"):
            history.import_history(self.root,self.audit,pin,self.repo,self.dest)
        self.assertFalse(self.dest.exists())

    def test_duplicate_index_refused(self):
        self.job(1)
        self.index.append(dict(self.index[0]))
        self.reject("HISTORY_DUPLICATE_JOB")

    def test_identical_archival_duplicate_counted_once(self):
        jid,p=self.job(1)
        shutil.copytree(p,self.root/"jobs"/jid)
        self.assertEqual(self.migrate()["manifest"]["totals"]["jobs"],1)

    def test_conflicting_receipt_duplicate_refused(self):
        jid,p=self.job(1)
        copy=self.root/"jobs"/jid
        shutil.copytree(p,copy)
        (copy/"receipt.json").write_bytes((copy/"receipt.json").read_bytes()+b" ")
        self.reject("HISTORY_RECEIPT_DUPLICATE_CONFLICT")

    def test_conflicting_spec_duplicate_refused(self):
        jid,p=self.job(1)
        copy=self.root/"jobs"/jid
        shutil.copytree(p,copy)
        (copy/"spec.json").write_bytes((copy/"spec.json").read_bytes()+b" ")
        self.reject("HISTORY_SPEC_DUPLICATE_CONFLICT")

    def test_meter_aggregate_mismatch(self):
        self.job(1)
        self.reject("HISTORY_AGGREGATE_MISMATCH",input=13)

    def test_measured_provenance_reuse_refused(self):
        self.job(1,prov=["same"])
        self.job(2,prov=["same"])
        self.reject("HISTORY_PROVENANCE_REUSE")

    def test_measured_legacy_conflict_refused(self):
        jid,p=self.job(1)
        self.rewrite_receipt(jid,p,lambda r:r.update(usage_tokens=1))
        self.reject("HISTORY_LEGACY_METER_CONFLICT")

    def test_prompt_identity_conflict(self):
        jid,p=self.job(1)
        self.rewrite_receipt(jid,p,lambda r:r.update(prompt_sha256="b"*64))
        self.reject("HISTORY_SPEC_RECEIPT_IDENTITY_MISMATCH")

    def test_wrong_project_receipt(self):
        jid,p=self.job(1)
        self.rewrite_receipt(jid,p,lambda r:r.update(repo=str(self.root/"qa")))
        self.reject("HISTORY_PROJECT_MISMATCH")

    def test_workflow_id_conflict(self):
        self.job(1,order="pl-111111111111")
        (self.root/"plans"/"pl-111111111111.json").write_text(json.dumps({"plan_id":"pl-222222222222","repo":self.repo}))
        self.reject("HISTORY_ORDER_IDENTITY_MISMATCH")

    def test_invalid_link_refused(self):
        self.job(1,links={"after":"../bad"})
        self.reject("HISTORY_LINK_ID_INVALID")

    def test_nonterminal_receipt_refused(self):
        jid,p=self.job(1)
        self.rewrite_receipt(jid,p,lambda r:r.update(state="RUNNING"))
        self.reject("HISTORY_NONTERMINAL_RECEIPT")

    def test_outside_window_refused(self):
        jid,p=self.job(1)
        self.rewrite_receipt(jid,p,lambda r:r.update(started_at="2026-11-20T00:00:00+00:00"))
        self.reject("HISTORY_TIME_MISMATCH")

    def test_history_payload_tamper_detected(self):
        self.job(1)
        result=self.migrate()
        with closing(sqlite3.connect(self.dest)) as db, db:
            raw=db.execute("SELECT row_json FROM historical_receipts").fetchone()[0]
            obj=json.loads(raw)
            obj["agent"]="other"
            db.execute("UPDATE historical_receipts SET row_json=?",(json.dumps(obj),))
        with self.assertRaisesRegex(Refused,"HISTORY_PAYLOAD_HASH_MISMATCH"):
            history.verify_history(self.dest,result["payload_sha256"])

    def test_open_policy_tamper_detected(self):
        self.job(1)
        result=self.migrate()
        with closing(sqlite3.connect(self.dest)) as db, db:db.execute("UPDATE meta SET stopped=0")
        with self.assertRaisesRegex(Refused,"HISTORY_NOT_QUARANTINED"):
            history.verify_history(self.dest,result["payload_sha256"])

    def test_failed_bootstrap_never_leaves_admitting_meta(self):
        def broken(db):
            db.execute("CREATE TABLE broken(x)")
            raise RuntimeError("synthetic interrupted import")
        with self.assertRaisesRegex(RuntimeError,"synthetic interrupted"):
            ProjectTokenLedger._initialize_database(self.dest,history.MARKER,stopped=True,populate=broken)
        self.assertTrue(self.dest.is_file())
        with closing(sqlite3.connect(self.dest)) as db, db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),[])

    def test_plan_hold_uses_actual_plans_directory(self):
        plan="pl-111111111111"
        (self.root/"plans"/(plan+".json")).write_text(json.dumps({"plan_id":plan,"repo":"darpush"}))
        self.assertEqual(cap.project_hold_refusal(self.root,{"repo":"another-project","order_id":plan}),
                         "PROJECT_OWNER_HOLD:DARPUSH")

    def test_static_external_anchor_verifies_exact_quarantine_snapshot(self):
        self.job(1)
        result=self.migrate()
        pin=hashlib.sha256(self.dest.read_bytes()).hexdigest()
        got=history.verify_anchored_history(self.dest,expected_db_sha256=pin,
                                            expected_payload_sha256=result["payload_sha256"])
        self.assertEqual(got,result["manifest"])
        self.assertEqual(hashlib.sha256(self.dest.read_bytes()).hexdigest(),pin)

    def test_prior_snapshot_cannot_pass_new_external_anchor(self):
        self.job(1)
        first=self.migrate()
        old=self.dest.with_name("old.sqlite3")
        shutil.copyfile(self.dest,old)
        self.dest.unlink()
        self.job(2)
        second=self.migrate()
        pin=hashlib.sha256(self.dest.read_bytes()).hexdigest()
        self.assertNotEqual(first["payload_sha256"],second["payload_sha256"])
        with self.assertRaisesRegex(Refused,"HISTORY_ANCHOR_DB_MISMATCH"):
            history.verify_anchored_history(old,expected_db_sha256=pin,
                                           expected_payload_sha256=second["payload_sha256"])

    def test_recomputed_db_hash_without_matching_external_payload_refused(self):
        self.job(1)
        result=self.migrate()
        with closing(sqlite3.connect(self.dest)) as db, db:
            db.execute("UPDATE meta SET stopped=0")
        pin=hashlib.sha256(self.dest.read_bytes()).hexdigest()
        with self.assertRaisesRegex(Refused,"HISTORY_NOT_QUARANTINED"):
            history.verify_anchored_history(self.dest,expected_db_sha256=pin,
                                            expected_payload_sha256=result["payload_sha256"])
