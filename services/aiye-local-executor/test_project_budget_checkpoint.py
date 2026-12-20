import test_support  # noqa: F401
import contextlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from project_token_ledger import ProjectPolicy, ProjectTokenLedger, Refused
from project_budget_checkpoint import AnchoredProjectTokenLedger, ReferenceCheckpointStore

NOW=datetime(2026,12,8,12,tzinfo=timezone.utc)
SPEC="a"*64
RECEIPT="b"*64
IDENTITY="c"*64


def jid(i):
    return f"jx-{i:012x}"


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/"ledger.sqlite3"
        self.anchor=ReferenceCheckpointStore(self.root/"authority.sqlite3",IDENTITY)
        self.policy=ProjectPolicy("fixture","e"*64,"UTC",100,80,2,3,100,2)
        self.ledger=AnchoredProjectTokenLedger.initialize_empty(self.path,self.policy,anchor=self.anchor)

    def reserve(self,i,amount=60,ledger=None):
        (ledger or self.ledger).reserve(jid(i),jid(i),SPEC,amount,0,now=NOW)

    def reopen(self):
        return AnchoredProjectTokenLedger(self.path,self.policy,anchor=ReferenceCheckpointStore(self.anchor.path,IDENTITY))

    def recover(self):
        return AnchoredProjectTokenLedger.recover_stopped(self.root/"recovered.sqlite3",
                self.policy,anchor=self.anchor,expected_head_digest=self.anchor.head().digest)

    def test_exact_state_after_reserve_claim_settle_and_reopen(self):
        self.reserve(1)
        self.assertEqual(self.anchor.head().seq,1)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.assertEqual(self.anchor.head().seq,2)
        self.assertEqual(self.ledger.settle(jid(1),SPEC,RECEIPT,20,now=NOW),"SETTLED")
        self.assertEqual(self.anchor.head().seq,3)
        ledger=self.reopen()
        self.assertEqual(ledger.inspect_alignment()["state"],"ALIGNED")
        self.assertEqual(ledger.snapshot(now=NOW)["attempts"][0]["usage"],20)
        self.assertEqual(self.anchor.head().seq,3)

    def test_ordinary_unanchored_open_cannot_admit_v2(self):
        with self.assertRaisesRegex(Refused,"LEDGER_SCHEMA_MISMATCH"):
            self.reserve(1,ledger=ProjectTokenLedger(self.path,self.policy))
        self.assertEqual(self.anchor.head().seq,0)

    def test_missing_anchor_does_not_recreate_or_open(self):
        self.anchor.path.unlink()
        with self.assertRaisesRegex(Refused,"CHECKPOINT_FILE_MISSING"):
            self.reserve(1)
        self.assertFalse(self.anchor.path.exists())

    def test_same_file_rejected(self):
        with self.assertRaisesRegex(Refused,"CHECKPOINT_NOT_SEPARATE"):
            AnchoredProjectTokenLedger(self.path,self.policy,
                                      anchor=ReferenceCheckpointStore(self.path,IDENTITY))

    def test_old_local_copy_cannot_restore_spent_budget(self):
        old=self.root/"old.sqlite3"
        shutil.copyfile(self.path,old)
        self.reserve(1,80)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.ledger.settle(jid(1),SPEC,RECEIPT,80,now=NOW)
        shutil.copyfile(old,self.path)
        self.assertEqual(self.reopen().inspect_alignment()["state"],"BLOCKED_DIVERGENCE")
        with self.assertRaisesRegex(Refused,"CHECKPOINT_SEQUENCE_MISMATCH"):
            self.reserve(2,80,ledger=self.reopen())
        recovered=self.recover()
        rows=recovered.snapshot(now=NOW)
        self.assertTrue(rows["stopped"])
        self.assertEqual(rows["attempts"][0]["usage"],80)
        with self.assertRaisesRegex(Refused,"PROJECT_STOPPED"):
            self.reserve(3,ledger=recovered)

    def test_same_sequence_tampered_rows_refused(self):
        self.reserve(1)
        with contextlib.closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE attempts SET reserved=1")
        with self.assertRaisesRegex(Refused,"CHECKPOINT_STATE_MISMATCH"):
            self.reserve(2)

    def test_schema_change_refused(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE INDEX extra_index ON attempts(usage)")
        with self.assertRaisesRegex(Refused,"CHECKPOINT_STATE_MISMATCH"):
            self.reserve(1)

    def test_corrupt_anchor_hash_chain_refused(self):
        self.reserve(1)
        with contextlib.closing(sqlite3.connect(self.anchor.path)) as db,db:
            db.execute("UPDATE checkpoints SET digest=? WHERE seq=0",("f"*64,))
        with self.assertRaisesRegex(Refused,"CHECKPOINT_CHAIN_DIGEST"):
            self.reserve(2)

    def test_wrong_external_identity_refused(self):
        other=ReferenceCheckpointStore(self.anchor.path,"d"*64)
        ledger=AnchoredProjectTokenLedger(self.path,self.policy,anchor=other)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_AUTHORITY_MISMATCH"):
            self.reserve(1,ledger=ledger)

    def test_recovery_wrong_policy_refused_before_file_creation(self):
        dest=self.root/"wrong.sqlite3"
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RECOVERY_IDENTITY"):
            AnchoredProjectTokenLedger.recover_stopped(dest,replace(self.policy,daily_limit=101),
                   anchor=self.anchor,expected_head_digest=self.anchor.head().digest)
        self.assertFalse(dest.exists())

    def test_recovery_stale_operator_head_refused(self):
        pin=self.anchor.head().digest
        self.reserve(1)
        dest=self.root/"stale.sqlite3"
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RECOVERY_HEAD_CHANGED"):
            AnchoredProjectTokenLedger.recover_stopped(dest,self.policy,anchor=self.anchor,expected_head_digest=pin)
        self.assertFalse(dest.exists())

    def test_recovery_never_overwrites_old_ledger(self):
        old=self.path.read_bytes()
        with self.assertRaises(FileExistsError):
            AnchoredProjectTokenLedger.recover_stopped(self.path,self.policy,anchor=self.anchor,
                      expected_head_digest=self.anchor.head().digest)
        self.assertEqual(self.path.read_bytes(),old)

    def test_anchor_refusal_before_publication_rolls_back_local(self):
        with patch.object(self.anchor,"advance",side_effect=Refused("FIXTURE_ANCHOR_OFFLINE")):
            with self.assertRaisesRegex(Refused,"FIXTURE_ANCHOR_OFFLINE"):
                self.reserve(1)
        self.assertEqual(self.reopen().inspect_alignment()["state"],"ALIGNED")
        self.assertEqual(self.anchor.head().seq,0)
        self.assertEqual(self.reopen().snapshot(now=NOW)["attempts"],[])

    def test_lost_ack_after_publication_retains_possible_spend(self):
        original=self.anchor.advance
        def lost(*args):
            original(*args)
            raise Refused("FIXTURE_LOST_ACK")
        with patch.object(self.anchor,"advance",side_effect=lost):
            with self.assertRaisesRegex(Refused,"FIXTURE_LOST_ACK"):
                self.reserve(1)
        self.assertEqual(self.anchor.head().seq,1)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_SEQUENCE_MISMATCH"):
            self.reserve(2)
        r=self.recover()
        s=r.snapshot(now=NOW)
        self.assertTrue(s["stopped"])
        self.assertEqual(s["attempts"][0]["state"],"RESERVED")

    def test_recovery_keeps_unknown_stop_and_claims(self):
        self.reserve(1,30)
        self.reserve(2,30)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.ledger.claim(jid(2),SPEC,now=NOW)
        self.assertEqual(self.ledger.settle(jid(1),SPEC,RECEIPT,None,now=NOW),"UNKNOWN_STOPPED")
        r=self.recover()
        s=r.snapshot(now=NOW)
        self.assertTrue(s["stopped"])
        self.assertEqual([x["state"] for x in s["attempts"]],["UNKNOWN","CLAIMED"])
        with self.assertRaisesRegex(Refused,"PROJECT_STOPPED"):
            self.reserve(3,ledger=r)
        with self.assertRaisesRegex(Refused,"POSSIBLE_DISPATCH"):
            r.cancel_unclaimed(jid(2),SPEC,now=NOW)


    def _child(self,path,i,crash="none"):
        script="""import sys,json,os
from pathlib import Path
from datetime import datetime
sys.path.insert(0,sys.argv[1])
from project_token_ledger import ProjectPolicy,Refused
from project_budget_checkpoint import ReferenceCheckpointStore,AnchoredProjectTokenLedger
path,anchorpath=map(Path,sys.argv[2:4])
policy=ProjectPolicy(**json.loads(sys.argv[4]))
anchor=ReferenceCheckpointStore(anchorpath,'c'*64)
ledger=AnchoredProjectTokenLedger(path,policy,anchor=anchor)
jid=sys.argv[5];now=datetime.fromisoformat(sys.argv[6]);crash=sys.argv[7]
if crash!='none':
 original=anchor.advance
 def interrupted(*args):
  if crash=='after':original(*args)
  os._exit(7)
 anchor.advance=interrupted
try:
 ledger.reserve(jid,jid,'a'*64,60,0,now=now)
 print('RESERVED')
except Refused as exc:
 print(str(exc))
"""
        return subprocess.run([sys.executable,"-I","-B","-c",script,
             str(Path(__file__).resolve().parent),str(path),str(self.anchor.path),
             json.dumps(asdict(self.policy)),jid(i),NOW.isoformat(),crash],
             capture_output=True,text=True,timeout=20)

    def test_separate_processes_two_local_copies_one_external_cas_winner(self):
        copy=self.root/"second.sqlite3"
        shutil.copyfile(self.path,copy)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(self._child,self.path,1)
            b=pool.submit(self._child,copy,2)
            results=[a.result(),b.result()]
        self.assertTrue(all(r.returncode==0 for r in results),[r.stderr for r in results])
        out=[r.stdout.strip() for r in results]
        self.assertEqual(out.count("RESERVED"),1,out)
        self.assertIn(next(v for v in out if v!="RESERVED"),
                      ("CHECKPOINT_SEQUENCE_MISMATCH","CHECKPOINT_CAS_CONFLICT"))
        head=self.anchor.head()
        self.assertEqual(head.seq,1)
        self.assertEqual(len(json.loads(head.payload)["attempts"]),1)

    def test_actual_process_exit_before_external_commit(self):
        r=self._child(self.path,1,"before")
        self.assertEqual(r.returncode,7,r.stderr)
        self.assertEqual(self.anchor.head().seq,0)
        self.reserve(2,ledger=self.reopen())
        self.assertEqual(self.anchor.head().seq,1)
        self.assertEqual(self.reopen().snapshot(now=NOW)["attempts"][0]["jid"],jid(2))

    def test_actual_process_exit_after_external_commit_before_local_commit(self):
        r=self._child(self.path,1,"after")
        self.assertEqual(r.returncode,7,r.stderr)
        self.assertEqual(self.anchor.head().seq,1)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_SEQUENCE_MISMATCH"):
            self.reserve(2,ledger=self.reopen())
        recovered=self.recover()
        s=recovered.snapshot(now=NOW)
        self.assertTrue(s["stopped"])
        self.assertEqual(s["attempts"][0]["jid"],jid(1))
        self.assertEqual(s["attempts"][0]["state"],"RESERVED")

    def test_recovery_external_cas_failure_does_not_admit_new_file(self):
        self.reserve(1)
        dest=self.root/"recovered.sqlite3"
        pin=self.anchor.head().digest
        with patch.object(self.anchor,"advance",side_effect=Refused("FIXTURE_ANCHOR_OFFLINE")):
            with self.assertRaisesRegex(Refused,"FIXTURE_ANCHOR_OFFLINE"):
                AnchoredProjectTokenLedger.recover_stopped(dest,self.policy,anchor=self.anchor,expected_head_digest=pin)
        self.assertTrue(dest.is_file())
        with contextlib.closing(sqlite3.connect(dest)) as db:
            self.assertEqual(db.execute("SELECT stopped FROM meta").fetchone(),(1,))
        with self.assertRaisesRegex(Refused,"CHECKPOINT_SEQUENCE_MISMATCH"):
            self.reserve(2,ledger=AnchoredProjectTokenLedger(dest,self.policy,anchor=self.anchor))

    def test_bound_exhaustion_refuses_without_mutation(self):
        import project_budget_checkpoint as cp
        self.reserve(1)
        with patch.object(cp,"MAX_RECORDS",2):
            with self.assertRaisesRegex(Refused,"CHECKPOINT_RECORD_BOUND"):
                self.ledger.claim(jid(1),SPEC,now=NOW)
        self.assertEqual(self.anchor.head().seq,1)
        self.assertEqual(self.reopen().snapshot(now=NOW)["attempts"][0]["state"],"RESERVED")

    def test_anchor_gap_refused(self):
        self.reserve(1)
        with contextlib.closing(sqlite3.connect(self.anchor.path)) as db,db:
            db.execute("DELETE FROM checkpoints WHERE seq=0")
        with self.assertRaisesRegex(Refused,"CHECKPOINT_CHAIN_GAP"):
            self.reserve(2)
