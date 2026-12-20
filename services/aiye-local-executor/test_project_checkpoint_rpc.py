import test_support  # noqa: F401
import io
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import project_checkpoint_rpc as rpc
from project_budget_checkpoint import AnchoredProjectTokenLedger, ReferenceCheckpointStore
from project_token_ledger import ProjectPolicy, Refused

NOW=datetime(2026,12,8,12,tzinfo=timezone.utc)
IDENTITY="c"*64
SPEC="a"*64
RECEIPT="b"*64


def jid(i):
    return f"jx-{i:012x}"


class CheckpointRpcTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/"ledger.sqlite3"
        self.store=ReferenceCheckpointStore(self.root/"authority.sqlite3",IDENTITY)
        self.policy=ProjectPolicy("fixture","e"*64,"UTC",100,80,2,3,100,2)
        # Explicit test-only out-of-band genesis; remote RPC cannot bootstrap.
        AnchoredProjectTokenLedger.initialize_empty(self.path,self.policy,anchor=self.store)
        self.client=rpc.RemoteCheckpointClient(IDENTITY,self.transport)
        self.ledger=AnchoredProjectTokenLedger(self.path,self.policy,anchor=self.client)

    def transport(self,raw):
        return rpc.handle_request(self.store,raw)

    def request(self,op="HEAD",**fields):
        return rpc._wire({"schema":rpc.PROTOCOL,"identity":IDENTITY,
                          "nonce":"1"*32,"op":op,**fields})

    def reserve(self,i,amount=60,ledger=None):
        (ledger or self.ledger).reserve(jid(i),jid(i),SPEC,amount,0,now=NOW)

    def mutate(self,change):
        head=self.client.head()
        d=json.loads(head.payload)
        d["anchor"][0][2]+=1
        change(d)
        return head,rpc._canonical(d)

    def refuse_change(self,reason,change):
        head,payload=self.mutate(change)
        with self.assertRaisesRegex(Refused,reason):
            self.client.advance(head,payload)
        self.assertEqual(self.store.head(),head)

    def test_full_ledger_lifecycle_over_rpc(self):
        self.reserve(1)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.assertEqual(self.ledger.settle(jid(1),SPEC,RECEIPT,20,now=NOW),"SETTLED")
        self.assertEqual(self.client.head().seq,3)
        self.assertEqual(self.ledger.inspect_alignment()["state"],"ALIGNED")
        self.assertEqual(self.ledger.snapshot(now=NOW)["attempts"][0]["usage"],20)

    def test_remote_stopped_recovery_retains_unknown_and_refuses_unstop(self):
        self.reserve(1)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.ledger.settle(jid(1),SPEC,RECEIPT,None,now=NOW)
        recovered=AnchoredProjectTokenLedger.recover_stopped(self.root/"recovered.sqlite3",
             self.policy,anchor=self.client,expected_head_digest=self.client.head().digest)
        self.assertTrue(recovered.snapshot(now=NOW)["stopped"])
        self.assertEqual(recovered.snapshot(now=NOW)["attempts"][0]["state"],"UNKNOWN")
        with self.assertRaisesRegex(Refused,"PROJECT_STOPPED"):
            self.reserve(2,ledger=recovered)

    def test_delete_spent_attempt_refused_by_server(self):
        self.reserve(1)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.ledger.settle(jid(1),SPEC,RECEIPT,20,now=NOW)
        self.refuse_change("CHECKPOINT_ATTEMPT_REMOVAL",lambda d:d["attempts"].clear())

    def test_rewrite_settled_usage_refused(self):
        self.reserve(1)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        self.ledger.settle(jid(1),SPEC,RECEIPT,20,now=NOW)
        self.refuse_change("CHECKPOINT_ILLEGAL_TRANSITION",lambda d:d["attempts"][0].__setitem__(7,0))

    def test_shrink_reservation_refused(self):
        self.reserve(1)
        self.refuse_change("CHECKPOINT_ATTEMPT_IDENTITY_CHANGED",lambda d:d["attempts"][0].__setitem__(5,1))

    def test_unstop_refused(self):
        self.ledger.stop(now=NOW)
        self.refuse_change("CHECKPOINT_STOP_OR_CLOCK_ROLLBACK",lambda d:d["meta"][0].__setitem__(2,0))

    def test_clock_rollback_refused(self):
        self.reserve(1)
        self.refuse_change("CHECKPOINT_STOP_OR_CLOCK_ROLLBACK",lambda d:d["meta"][0].__setitem__(3,""))

    def test_policy_replacement_refused(self):
        self.refuse_change("CHECKPOINT_POLICY_OR_SCHEMA_CHANGED",lambda d:d["meta"][0].__setitem__(1,"f"*64))

    def test_schema_replacement_refused(self):
        self.refuse_change("CHECKPOINT_POLICY_OR_SCHEMA_CHANGED",lambda d:d["schema"].clear())

    def test_skip_directly_to_settled_refused(self):
        self.reserve(1)
        def change(d):
            d["attempts"][0][6:]=["SETTLED",0,RECEIPT,"2026-12-08"]
        self.refuse_change("CHECKPOINT_ILLEGAL_TRANSITION",change)

    def test_unknown_without_stop_refused(self):
        self.reserve(1)
        self.ledger.claim(jid(1),SPEC,now=NOW)
        def change(d):d["attempts"][0][6:]=["UNKNOWN",None,RECEIPT,"2026-12-08"]
        self.refuse_change("CHECKPOINT_SNAPSHOT_UNSAFE_STOP",change)

    def test_multiple_rows_changed_refused(self):
        self.reserve(1,30)
        self.reserve(2,30)
        def change(d):
            for row in d["attempts"]:row[6]="CANCELLED"
        self.refuse_change("CHECKPOINT_MULTIPLE_ATTEMPTS_CHANGED",change)

    def test_remote_bootstrap_and_arbitrary_operations_refused(self):
        head=self.store.head()
        with self.assertRaisesRegex(Refused,"CHECKPOINT_REMOTE_BOOTSTRAP_REQUIRED"):
            self.client.initialize(head.payload)
        for op in ("INIT","RESET","DELETE","EXEC","LIST"):
            with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_OPERATION"):
                self.transport(self.request(op))
        self.assertEqual(self.store.head(),head)

    def test_path_and_extra_field_refused(self):
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_FIELDS"):
            self.transport(self.request(path="../another.sqlite3"))

    def test_wrong_authority_refused(self):
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_AUTHORITY"):
            self.transport(self.request(identity="f"*64))

    def test_duplicate_key_and_oversize_refused(self):
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_DUPLICATE_KEY"):
            self.transport(b'{"op":"HEAD","op":"RESET"}')
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_SIZE"):
            self.transport(b"x"*(rpc.MAX_WIRE+1))

    def test_response_nonce_and_digest_checked(self):
        first=self.transport(self.request())
        client=rpc.RemoteCheckpointClient(IDENTITY,lambda raw:first)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_RESPONSE_BINDING"):client.head()
        def corrupt(raw):
            d=json.loads(self.transport(raw));d["record"]["digest"]="f"*64
            return rpc._wire(d)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_RPC_RECORD_DIGEST"):
            rpc.RemoteCheckpointClient(IDENTITY,corrupt).head()

    def test_stale_cas_refused(self):
        head=self.client.head()
        self.reserve(1)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_CAS_CONFLICT"):
            self.client.advance(head,head.payload)

    def test_lost_ack_never_retries_and_local_divergence_blocks(self):
        calls=[]
        def lost(raw):
            d=json.loads(raw)
            reply=self.transport(raw)
            calls.append(d["op"])
            if d["op"]=="CAS":raise OSError("fixture lost acknowledgement")
            return reply
        ledger=AnchoredProjectTokenLedger(self.path,self.policy,
                anchor=rpc.RemoteCheckpointClient(IDENTITY,lost))
        with self.assertRaisesRegex(Refused,"CHECKPOINT_REMOTE_UNAVAILABLE"):
            self.reserve(1,ledger=ledger)
        self.assertEqual(calls,["HEAD","CAS"])
        self.assertEqual(self.store.head().seq,1)
        with self.assertRaisesRegex(Refused,"CHECKPOINT_SEQUENCE_MISMATCH"):
            self.reserve(2)


    def process_transport(self,raw):
        code="import sys;sys.path.insert(0,sys.argv.pop(1));from project_checkpoint_rpc import main;raise SystemExit(main())"
        return rpc._bounded_process([sys.executable,"-I","-B","-c",code,
                 str(Path(__file__).resolve().parent),"--store",str(self.store.path),"--identity",IDENTITY],raw,10)

    def test_real_separate_stdio_server_process(self):
        client=rpc.RemoteCheckpointClient(IDENTITY,self.process_transport)
        ledger=AnchoredProjectTokenLedger(self.path,self.policy,anchor=client)
        self.reserve(1,ledger=ledger)
        ledger.claim(jid(1),SPEC,now=NOW)
        self.assertEqual(ledger.settle(jid(1),SPEC,RECEIPT,20,now=NOW),"SETTLED")
        self.assertEqual(client.head().seq,3)

    def test_two_stdio_servers_cas_one_winner(self):
        copy=self.root/"second.sqlite3"
        shutil.copyfile(self.path,copy)
        def run(path,i):
            ledger=AnchoredProjectTokenLedger(path,self.policy,
                      anchor=rpc.RemoteCheckpointClient(IDENTITY,self.process_transport))
            try:
                self.reserve(i,ledger=ledger)
                return "RESERVED"
            except Refused as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(run,self.path,1);b=pool.submit(run,copy,2)
            out=[a.result(),b.result()]
        self.assertEqual(out.count("RESERVED"),1,out)
        self.assertIn(next(v for v in out if v!="RESERVED"),
                      ("CHECKPOINT_SEQUENCE_MISMATCH","CHECKPOINT_REMOTE_UNAVAILABLE"))
        self.assertEqual(len(json.loads(self.store.head().payload)["attempts"]),1)

    def test_stdio_server_refusal_does_not_modify_store(self):
        head=self.store.head()
        with self.assertRaisesRegex(Refused,"CHECKPOINT_REMOTE_UNAVAILABLE"):
            self.process_transport(self.request("RESET"))
        self.assertEqual(self.store.head(),head)

    def test_bounded_transport_refuses_large_stdout_and_stderr(self):
        for fd,size in ((1,rpc.MAX_WIRE+1),(2,8193)):
            code=f"import os,sys;sys.stdin.buffer.read();os.write({fd},b'x'*{size})"
            with self.assertRaisesRegex(Refused,"CHECKPOINT_REMOTE_UNAVAILABLE"):
                rpc._bounded_process([sys.executable,"-I","-B","-c",code],b"test",5)

    def test_bounded_transport_refuses_timeout(self):
        with self.assertRaisesRegex(Refused,"CHECKPOINT_REMOTE_UNAVAILABLE"):
            rpc._bounded_process([sys.executable,"-I","-B","-c","import time;time.sleep(8)"],b"test",1)

    def test_ssh_argv_fixed_pins_and_no_fallback(self):
        root=self.root
        for n in ("ssh","known_hosts","identity"):
            (root/n).write_bytes(b"synthetic-noncredential")
        pin=hashlib.sha256((root/"known_hosts").read_bytes()).hexdigest()
        t=rpc.PinnedSshTransport(root/"ssh", "checkpoint.example.invalid",22,"checkpoint",
                                root/"known_hosts",root/"identity",pin)
        argv=t.argv()
        for flag in ("-oStrictHostKeyChecking=yes","-oBatchMode=yes","-oIdentityAgent=none",
                     "-oClearAllForwardings=yes","-oPasswordAuthentication=no","-oControlMaster=no","-oIdentityFile=none",
                     "-oProxyCommand=none","-oProxyJump=none"):
            self.assertIn(flag,argv)
        self.assertEqual(argv[-3:],["--","checkpoint.example.invalid","vazuf-checkpoint-rpc-v1"])
        self.assertEqual(argv[1:4],["-F","none","-T"])
        with patch.object(rpc,"_bounded_process",return_value=b"fixture") as runner:
            self.assertEqual(t(b"data"),b"fixture")
            runner.assert_called_once_with(argv,b"data",15)

    def test_ssh_rejects_option_like_host_and_unsafe_paths(self):
        root=Path("C:/fixture") if sys.platform=="win32" else Path("/fixture")
        for host in ("-oProxyCommand=bad","host bad","user@host"):
            with self.assertRaisesRegex(Refused,"CHECKPOINT_SSH_HOST"):
                rpc.PinnedSshTransport(root/"ssh",host,22,"checkpoint",root/"known",root/"key","a"*64)
        for path in (Path("relative"),root/"with space",root/"%h"):
            with self.assertRaisesRegex(Refused,"CHECKPOINT_SSH_PATH"):
                rpc.PinnedSshTransport(root/"ssh","checkpoint.example.invalid",22,"checkpoint",path,root/"key","a"*64)

    def test_head_rejects_wrong_snapshot_shape(self):
        other=ReferenceCheckpointStore(self.root/"other.sqlite3",IDENTITY)
        other.initialize(b"{}")
        with self.assertRaisesRegex(Refused,"CHECKPOINT_SNAPSHOT_SHAPE"):
            rpc.handle_request(other,self.request())


    def test_missing_dedicated_identity_never_launches_ssh(self):
        for n in ("ssh","known"):
            (self.root/n).write_bytes(b"fixture")
        t=rpc.PinnedSshTransport(self.root/"ssh","checkpoint.example.invalid",22,"checkpoint",
                     self.root/"known",self.root/"absent",hashlib.sha256(b"fixture").hexdigest())
        with patch.object(rpc,"_bounded_process") as launch:
            with self.assertRaisesRegex(Refused,"CHECKPOINT_SSH_FILE_MISSING"):t(b"fixture")
            launch.assert_not_called()

    def test_modified_known_hosts_never_launches_ssh(self):
        for n in ("ssh","known","identity"):
            (self.root/n).write_bytes(b"fixture")
        t=rpc.PinnedSshTransport(self.root/"ssh","checkpoint.example.invalid",22,"checkpoint",
                      self.root/"known",self.root/"identity",hashlib.sha256(b"fixture").hexdigest())
        (self.root/"known").write_bytes(b"changed")
        with patch.object(rpc,"_bounded_process") as launch:
            with self.assertRaisesRegex(Refused,"CHECKPOINT_SSH_HOST_PIN"):t(b"fixture")
            launch.assert_not_called()
