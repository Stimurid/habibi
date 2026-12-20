import test_support  # noqa:F401
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import daily_token_cap as cap
import project_budget_dispatch as dispatch
import project_budget_policy as policy
from project_token_ledger import Refused


def jid(i):
    return f"jx-{i:012x}"


class StrictPolicyTests(unittest.TestCase):
    def setUp(self):
        _hold=__import__("unittest.mock").mock.patch.object(cap,"HOLD_ENFORCED",True); _hold.start(); self.addCleanup(_hold.stop)  # exercises the hold mechanism; the shipped default is off (owner 2026-12-14)
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.repo=self.root/"repo"
        for name in ("jobs","jobs-archive","orders","plans","repo","other"):
            (self.root/name).mkdir()

    def put(self,i,area="jobs",**fields):
        folder=self.root/area/jid(i)
        folder.mkdir(exist_ok=True)
        spec={"repo":str(self.repo),"job_id":jid(i),"prompt_sha256":"a"*64,
              "agent":"codex","model":"fixture","depth":0,**fields}
        (folder/"spec.json").write_bytes(json.dumps(spec).encode())
        return spec

    def proof(self,i,spec):
        return policy.derive_lineage(self.root,jid(i),spec,canonical_repo=str(self.repo))

    def test_root_job_exact_native_pin(self):
        s=self.put(1)
        e=self.proof(1,s)
        self.assertEqual((e.root_job,e.graph_depth,e.node_count,e.edge_count),(jid(1),0,1,0))
        self.assertEqual(e,self.proof(1,s))

    def test_retry_fix_and_archived_dependency_share_single_root(self):
        self.put(1,"jobs-archive")
        self.put(2,retry_of=jid(1),depth=1)
        s=self.put(3,fix_for=jid(2),after=jid(1),depth=1)
        e=self.proof(3,s)
        self.assertEqual((e.root_job,e.graph_depth,e.declared_call_depth,e.node_count,e.edge_count),
                         (jid(1),2,1,3,3))

    def test_archive_duplicate_counted_once_only_if_identical(self):
        s=self.put(1)
        shutil.copytree(self.root/"jobs"/jid(1),self.root/"jobs-archive"/jid(1))
        self.assertEqual(self.proof(1,s).node_count,1)
        self.put(1,"jobs-archive",depth=2)
        with self.assertRaisesRegex(Refused,"LINEAGE_DUPLICATE_CONFLICT"):
            self.proof(1,s)

    def test_missing_parent_does_not_mint_root(self):
        s=self.put(1,retry_of=jid(2))
        with self.assertRaisesRegex(Refused,"LINEAGE_SPEC_MISSING"):self.proof(1,s)

    def test_missing_dependency_rejected(self):
        s=self.put(1,also_after=[jid(2)])
        with self.assertRaisesRegex(Refused,"LINEAGE_SPEC_MISSING"):self.proof(1,s)

    def test_multiple_roots_refused_not_guessed(self):
        self.put(1)
        self.put(2)
        s=self.put(3,after=jid(1),also_after=[jid(2)])
        with self.assertRaisesRegex(Refused,"LINEAGE_MULTIPLE_ROOTS"):self.proof(3,s)

    def test_cycle_refused(self):
        self.put(1,after=jid(2))
        s=self.put(2,after=jid(1))
        with self.assertRaisesRegex(Refused,"LINEAGE_CYCLE"):self.proof(2,s)

    def test_cross_project_refused(self):
        self.put(1,repo=str(self.root/"other"))
        s=self.put(2,retry_of=jid(1))
        with self.assertRaisesRegex(Refused,"LINEAGE_CROSS_PROJECT"):self.proof(2,s)

    def test_caller_spec_mutation_refused(self):
        s=self.put(1)
        with self.assertRaisesRegex(Refused,"LINEAGE_CURRENT_SPEC_CHANGED"):
            self.proof(1,{**s,"depth":1})

    def test_bad_link_shape_refused(self):
        s=self.put(1,after="../escape")
        with self.assertRaisesRegex(Refused,"LINEAGE_LINK_INVALID"):self.proof(1,s)

    def test_node_bound_refused(self):
        for i in range(1,66):
            s=self.put(i,after=jid(i-1) if i>1 else None)
        with self.assertRaisesRegex(Refused,"LINEAGE_NODE_BOUND"):self.proof(65,s)

    def test_order_origin_verified_against_native_links(self):
        order="od-111111111111"
        self.put(1,order_id=order)
        s=self.put(2,order_id=order,after=jid(1))
        w={"order_id":order,"repo":str(self.repo),"jobs":{"author":jid(1),"review":jid(2)}}
        (self.root/"orders"/(order+".json")).write_text(json.dumps(w))
        e=self.proof(2,s)
        self.assertEqual((e.root_job,e.workflow_count),(jid(1),1))
        (self.root/"orders"/(order+".json")).write_text(json.dumps({**w,"note":"new revision"}))
        self.assertNotEqual(e.closure_sha256,self.proof(2,s).closure_sha256)

    def test_missing_order_refused(self):
        s=self.put(1,order_id="od-111111111111")
        with self.assertRaisesRegex(Refused,"LINEAGE_WORKFLOW_MISSING"):self.proof(1,s)

    def test_order_root_cannot_be_reset_by_omitting_edges(self):
        order="od-111111111111"
        self.put(1,order_id=order)
        s=self.put(2,order_id=order)
        w={"order_id":order,"repo":str(self.repo),"jobs":{"author":jid(1),"review":jid(2)}}
        (self.root/"orders"/(order+".json")).write_text(json.dumps(w))
        with self.assertRaisesRegex(Refused,"LINEAGE_WORKFLOW_ORIGIN_MISMATCH"):self.proof(2,s)

    def test_job_not_in_order_refused(self):
        order="od-111111111111"
        s=self.put(2,order_id=order)
        w={"order_id":order,"repo":str(self.repo),"jobs":{"author":jid(1)}}
        (self.root/"orders"/(order+".json")).write_text(json.dumps(w))
        with self.assertRaisesRegex(Refused,"LINEAGE_WORKFLOW_MEMBERSHIP"):self.proof(2,s)

    def test_plan_origin_checked_in_plans_directory(self):
        plan="pl-111111111111"
        self.put(1)
        s=self.put(2,order_id=plan,after=jid(1))
        w={"plan_id":plan,"repo":str(self.repo),"planner_job":jid(1),"jobs":{"step":jid(2)}}
        (self.root/"plans"/(plan+".json")).write_text(json.dumps(w))
        self.assertEqual(self.proof(2,s).root_job,jid(1))

    def test_route_bound_counts_input_output_all_requests(self):
        c=policy.RouteBoundContract(("codex","fixture","local","cli"),"a"*64,"b"*64,"c"*64,3,100,20)
        self.assertEqual(c.upper_bound(),360)
        with self.assertRaisesRegex(Refused,"ROUTE_HARD_BOUND_NOT_ACCEPTED"):
            policy.require_accepted_route(c)
        with self.assertRaisesRegex(Refused,"ROUTE_BOUND_LIMIT"):
            replace(c,max_requests=True).upper_bound()
        with self.assertRaisesRegex(Refused,"ROUTE_BOUND_OVERFLOW"):
            replace(c,max_input_per_request=10**12).upper_bound()

    def test_all_actual_agents_default_denied_including_local_free(self):
        self.assertEqual(len(policy.CURRENT_AGENTS),11)
        self.assertEqual(policy.ACCEPTED_HARD_BOUND_ROUTES,())
        for agent in policy.CURRENT_AGENTS:
            for kind in ("cli","local_direct"):
                for host in ("local","lenovo"):
                    self.assertEqual(policy.current_route_refusal((agent,"fixture",host,kind)),
                                     "ROUTE_HARD_BOUND_NOT_ACCEPTED")

    def test_forged_release_claim_and_zero_estimated_tokens_do_not_release_hold(self):
        s={"repo":"darpush","owner_approved":True,"budget":0,"max_turns":1,"max_tokens":1}
        with self.assertRaisesRegex(Refused,"PROJECT_OWNER_HOLD"):
            dispatch.binding_for(self.root,jid(1),s,("codex","fixture","local","cli"))

    def test_repo_less_project_target_hold(self):
        s={"project_target":"vazuf","repo":None}
        self.assertEqual(cap.project_hold_refusal(self.root,s),"PROJECT_OWNER_HOLD:DARPUSH")
        with self.assertRaisesRegex(Refused,"PROJECT_OWNER_HOLD"):
            dispatch.binding_for(self.root,jid(1),s,("local","fixture","local","local_direct"))

    def test_archived_parent_target_hold(self):
        self.put(1,"jobs-archive",project_target="VAZUF")
        self.assertEqual(cap.project_hold_refusal(self.root,{"repo":str(self.repo),"after":jid(1)}),
                         "PROJECT_OWNER_HOLD:DARPUSH")

    def test_legacy_unrelated_hestia_still_uses_existing_path(self):
        self.assertIsNone(dispatch.binding_for(self.root,jid(1),
                          {"client":"HESTIA","repo":str(self.repo)},
                          ("codex","fixture","local","cli")))
        self.assertIn("HISTORY_COVERAGE_INCOMPLETE",policy.release_blockers())
