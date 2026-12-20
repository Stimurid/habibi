import test_support  # noqa: F401
import ast
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import daily_token_cap as cap
import project_budget_dispatch as bridge
from project_token_ledger import ProjectPolicy, ProjectTokenLedger, Refused


class DispatchBudgetTests(unittest.TestCase):
    def setUp(self):
        _hold=__import__("unittest.mock").mock.patch.object(cap,"HOLD_ENFORCED",True); _hold.start(); self.addCleanup(_hold.stop)  # exercises the hold mechanism; the shipped default is off (owner 2026-12-14)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jid = "jx-111111111111"
        self.folder = self.root / "jobs" / self.jid
        self.folder.mkdir(parents=True)
        (self.root / "jobs-archive").mkdir()
        (self.root / "orders").mkdir()
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.spec = {"repo":str(self.repo), "agent":"codex", "model":"fixture", "depth":0,
                     "prompt_sha256":"a"*64, "client":"CHATGPT"}
        raw = json.dumps(self.spec).encode()
        (self.folder/"spec.json").write_bytes(raw)
        self.policy = ProjectPolicy("fixture", "e"*64, "UTC", 100, 80, 2, 3, 100, 2)
        self.ledger = ProjectTokenLedger.initialize_empty(self.root/"budget.sqlite3",self.policy)
        self.bound = bridge.TrustedBudgetBinding(self.ledger,str(self.repo),hashlib.sha256(raw).hexdigest(),
                    self.jid,0,("codex","fixture","local","cli"),60,
                    Mock(return_value=True), Mock(return_value=20))
        self.p = patch.object(bridge,"binding_for",return_value=self.bound)
        self.factory = self.p.start()
        self.addCleanup(self.p.stop)

    def reserve(self, **kw):
        return cap.reserve_project_dispatch(self.root,self.jid,self.spec,
                                           **({"actual_host":"local","route_kind":"cli"}|kw))

    def write_receipt(self, **kw):
        r = {k:self.spec[k] for k in ("repo","agent","model","prompt_sha256")}
        r.update(job_id=self.jid,host="local",state="SUCCEEDED",
                 tokens={"source":"measured","input":12,"output":8,"cache":10000})
        r.update(kw)
        (self.folder/"receipt.json").write_text(json.dumps(r))

    def rows(self):
        return self.ledger.snapshot()["attempts"]

    def test_no_binding_preserves_legacy_unmanaged_dispatch(self):
        self.factory.return_value = None
        self.spec["budget"] = {"limit_tokens":99999999,"owner_approved":True}
        self.assertIsNone(self.reserve())
        self.assertEqual(self.rows(),[])

    def test_hold_precedes_even_trusted_factory(self):
        self.spec["repo"] = "darpush"
        with self.assertRaisesRegex(RuntimeError,"PROJECT_OWNER_HOLD"):
            self.reserve()
        self.factory.assert_not_called()
        self.assertEqual(self.rows(),[])

    def test_order_hold_precedes_factory(self):
        oid = "od-111111111111"
        (self.root/"orders"/(oid+".json")).write_text(json.dumps({"order_id":oid,"repo":"darpush"}))
        self.spec["order_id"] = oid
        with self.assertRaisesRegex(RuntimeError,"PROJECT_OWNER_HOLD"):
            self.reserve()
        self.factory.assert_not_called()

    def test_after_and_also_after_and_artifact_parent_hold(self):
        old = self.root/"jobs-archive"/"jx-222222222222"
        old.mkdir()
        (old/"spec.json").write_text(json.dumps({"repo":"darpush"}))
        for key in ("after","also_after","artifact_parent","supersedes","loop_source"):
            spec = {**self.spec,key:[old.name] if key=="also_after" else old.name}
            self.assertEqual(cap.project_hold_refusal(self.root,spec),"PROJECT_OWNER_HOLD:DARPUSH")

    def test_registry_alias_matching_physical_repo(self):
        import project_registry
        with patch.object(project_registry,"find",return_value={"name":"other-name","path":str(self.repo)}):
            with patch.object(cap,"HELD_PROJECT_REPOS",{"darpush":str(self.repo)}):
                self.assertEqual(cap.project_hold_refusal(self.root,{"repo":"alias"}),"PROJECT_OWNER_HOLD:DARPUSH")

    def test_unverified_bound_does_not_reserve(self):
        self.factory.return_value=replace(self.bound,upper_bound=0)
        with self.assertRaisesRegex(Refused,"ROUTE_BOUND_MISSING"):
            self.reserve()
        self.assertEqual(self.rows(),[])

    def test_route_change_refused_before_reserve(self):
        with self.assertRaisesRegex(Refused,"ROUTE_BINDING_MISMATCH"):
            self.reserve(actual_host="remote")
        self.assertEqual(self.rows(),[])

    def test_managed_direct_local_refused(self):
        self.factory.return_value=replace(self.bound,route=("codex","fixture","local","local_direct"))
        with self.assertRaisesRegex(Refused,"MANAGED_LOCAL_DIRECT_NOT_AUTHORIZED"):
            self.reserve(route_kind="local_direct")

    def test_spec_hash_binding_not_semantic_only(self):
        (self.folder/"spec.json").write_text(json.dumps(self.spec,indent=2))
        with self.assertRaisesRegex(Refused,"SPEC_IDENTITY_MISMATCH"):
            self.reserve()

    def test_mismatched_repository_refused(self):
        other=self.root/"other"
        other.mkdir()
        self.factory.return_value=replace(self.bound,repo=str(other))
        with self.assertRaisesRegex(Refused,"PROJECT_REPO_MISMATCH"):
            self.reserve()

    def test_spec_modified_after_reservation_refused(self):
        a=self.reserve()
        (self.folder/"spec.json").write_text(json.dumps(self.spec,indent=2))
        with self.assertRaisesRegex(Refused,"SPEC_CHANGED_AFTER_RESERVATION"):
            a.claim()
        self.assertEqual(self.rows()[0]["state"],"RESERVED")

    def test_seshat_return_without_verified_claim_cannot_claim_budget(self):
        self.bound.verify_dispatch_claim.return_value=False
        a=self.reserve()
        with self.assertRaisesRegex(Refused,"DISPATCH_AUTHORIZATION_UNVERIFIED"):
            a.claim()
        self.assertEqual(self.rows()[0]["state"],"RESERVED")

    def test_verified_receipt_settles_once_after_claim(self):
        a=self.reserve()
        a.claim()
        self.write_receipt()
        self.assertEqual(a.settle_final(),"SETTLED")
        self.assertEqual(a.settle_final(),"IDEMPOTENT")
        self.assertEqual(self.rows()[0]["usage"],20)
        self.bound.verify_dispatch_claim.assert_called_once()
        self.assertFalse(self.ledger.snapshot()["stopped"])

    def test_receipt_before_claim_cannot_release_reserve(self):
        a=self.reserve()
        self.write_receipt()
        self.assertEqual(a.settle_final(),"NOT_CLAIMED")
        self.assertEqual(self.rows()[0]["state"],"RESERVED")

    def test_regex_number_is_not_verified_usage(self):
        a=self.reserve()
        a.claim()
        self.write_receipt(tokens={"source":"unknown","input":0,"output":0},usage_tokens=0)
        self.assertEqual(a.settle_final(),"UNKNOWN_STOPPED")
        self.assertTrue(self.ledger.snapshot()["stopped"])

    def test_missing_terminal_attestation_stops(self):
        a=self.reserve()
        a.claim()
        self.bound.verify_terminal.return_value=None
        self.write_receipt()
        self.assertEqual(a.settle_final(),"UNKNOWN_STOPPED")

    def test_wrong_receipt_identity_stops(self):
        a=self.reserve()
        a.claim()
        self.write_receipt(job_id="jx-222222222222")
        self.assertEqual(a.settle_final(),"UNKNOWN_STOPPED")
        self.bound.verify_terminal.assert_not_called()

    def test_missing_receipt_stops_and_keeps_possible_spend(self):
        a=self.reserve()
        a.claim()
        with self.assertRaises(FileNotFoundError):
            a.settle_final()
        self.assertTrue(self.ledger.snapshot()["stopped"])
        self.assertEqual(self.rows()[0]["state"],"CLAIMED")

    def test_receipt_verifier_disagrees_with_meter_stops(self):
        a=self.reserve()
        a.claim()
        self.bound.verify_terminal.return_value=19
        self.write_receipt()
        self.assertEqual(a.settle_final(),"UNKNOWN_STOPPED")

    def test_native_dispatch_block_order_and_denial(self):
        # Extract the exact production dispatch seam, not a handwritten copy.
        tree=ast.parse(Path(__file__).with_name("executor.py").read_text(encoding="utf-8"))
        ex=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="execute")
        matches=[]
        for node in ast.walk(ex):
            for field in ("body","orelse"):
                seq=getattr(node,field,[])
                if not isinstance(seq,list):continue
                for i,n in enumerate(seq):
                    if isinstance(n,ast.Assign) and ast.unparse(n.value).startswith("daily_token_cap.reserve_project_dispatch") and "route_kind='cli'" in ast.unparse(n.value):
                        matches.append(seq[i:i+6])
        self.assertEqual(len(matches),1)
        code=compile(ast.Module(body=matches[0],type_ignores=[]),"native-dispatch-seam","exec")
        calls=[]
        auth=Mock(side_effect=RuntimeError("synthetic SESHAT denial"))
        provider=Mock()
        import types
        ctx={"root":self.root,"jid":self.jid,"spec":self.spec,"actual_host":"local",
             "daily_token_cap":cap,"seshat_admit_and_claim_dispatch":auth,
             "remote_transport":types.SimpleNamespace(launch_process=provider,LocalTransport=type("LocalTransport",(),{})),
             "transport":None,"launch_kwargs":{},"folder":None,"worktree":None}
        with self.assertRaisesRegex(RuntimeError,"SESHAT denial"):
            exec(code,ctx)
        provider.assert_not_called()
        self.assertEqual(self.rows()[0]["state"],"CANCELLED")

    def test_native_dispatch_seam_claim_before_provider_and_final_settle(self):
        tree=ast.parse(Path(__file__).with_name("executor.py").read_text(encoding="utf-8"))
        ex=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="execute")
        matches=[]
        for node in ast.walk(ex):
            for field in ("body","orelse"):
                seq=getattr(node,field,[])
                if isinstance(seq,list):
                    for i,n in enumerate(seq):
                        if isinstance(n,ast.Assign) and ast.unparse(n.value).startswith("daily_token_cap.reserve_project_dispatch") and "route_kind='cli'" in ast.unparse(n.value):
                            matches.append(seq[i:i+6])
        self.assertEqual(len(matches),1)
        code=compile(ast.Module(body=matches[0],type_ignores=[]),"native-dispatch-seam","exec")
        def auth(*args):
            self.assertEqual(self.rows()[0]["state"],"RESERVED")
        def provider(*args,**kwargs):
            self.assertEqual(self.rows()[0]["state"],"CLAIMED")
            self.write_receipt()
            return "synthetic provider only"
        import types
        ctx={"root":self.root,"jid":self.jid,"spec":self.spec,"actual_host":"local",
             "daily_token_cap":cap,"seshat_admit_and_claim_dispatch":auth,
             "remote_transport":types.SimpleNamespace(launch_process=provider,LocalTransport=type("LocalTransport",(),{})),
             "transport":None,"launch_kwargs":{},"folder":None,"worktree":None}
        exec(code,ctx)
        self.assertEqual(ctx["launched_result"],"synthetic provider only")
        terminal_index=next(i for i,n in enumerate(ex.body) if isinstance(n,ast.Expr)
                    and ast.unparse(n.value)=="seshat_issue_terminal(root, jid)")
        ctx["seshat_issue_terminal"]=Mock()
        ctx["event"]=Mock()
        terminal=compile(ast.Module(body=ex.body[terminal_index:terminal_index+2],type_ignores=[]),
                         "native-terminal-seam","exec")
        exec(terminal,ctx)
        self.assertEqual(self.rows()[0]["state"],"SETTLED")
        ctx["seshat_issue_terminal"].assert_called_once_with(self.root,self.jid)
