"""Strict preflight for project release, without a production release path.

The current owner HOLD is authoritative. This module never interprets a job
label, a boolean in a spec, or a file supplied by a worker as owner approval.
A structurally valid proof is not an authenticated decision. No hard-bounded
provider adapter or independent custody has been accepted at this revision.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from project_budget_dispatch import _canonical_path, _native_json, _sha
from project_token_ledger import Refused, _require, _job, _digest, _integer

MAX_NODES=64
MAX_EDGES=256
LINKS=("parent","retry_of","fix_for","loop_review_of","after",
       "artifact_parent","supersedes","loop_source","also_after")
AREAS=("jobs","jobs-archive")
CURRENT_AGENTS=("claude","cursor","codex","codex2","opencode","openrouter",
                "tyumgu","anthropic","kimi","mai","local")
# Closed, code-owned inventory. Changing this is an independently reviewed
# code change, not a configuration flag, guessed reservation or caller input.
ACCEPTED_HARD_BOUND_ROUTES=()


def require_legacy_or_refuse(root,spec):
    from daily_token_cap import project_hold_refusal
    refusal=project_hold_refusal(root,spec)
    if refusal:
        raise Refused(refusal)


def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode("utf-8")


def _read_optional(root,path):
    try:path.lstat()
    except FileNotFoundError:return None
    return _native_json(root,path)


@dataclass(frozen=True)
class LineageEvidence:
    job_id:str
    root_job:str
    spec_sha256:str
    closure_sha256:str
    graph_depth:int
    declared_call_depth:int
    node_count:int
    edge_count:int
    workflow_count:int


def derive_lineage(root:Path,jid:str,spec:dict,*,canonical_repo:str):
    """Conservative native graph proof for a managed candidate.

    Read all reachable native specs, compare retained duplicates, prove
    same physical repo, exact workflow references, no missing edges or
    cycles, and a single unambiguous root. Distinct roots are refused,
    not silently assigned a new budget. Graph depth is NOT the Hub's
    caller-declared nesting depth. This is a structural proof within
    protected native storage, not proof that unrecorded links do not exist.
    """
    _require(_job(jid),"LINEAGE_JOB_ID")
    root=Path(root).resolve(strict=True)
    repo=_canonical_path(canonical_repo)
    nodes={}
    workflows={}
    edges=[]
    visiting=set()
    depths={}
    origins={}
    def read_job(key):
        copies=[]
        for area in AREAS:
            got=_read_optional(root,root/area/key/"spec.json")
            if got is not None:copies.append(got)
        _require(bool(copies),"LINEAGE_SPEC_MISSING")
        _require(all(x[0]==copies[0][0] for x in copies),"LINEAGE_DUPLICATE_CONFLICT")
        return copies[0]
    def walk(key):
        _require(key not in visiting,"LINEAGE_CYCLE")
        if key in depths:return depths[key],origins[key]
        _require(len(nodes)<MAX_NODES,"LINEAGE_NODE_BOUND")
        visiting.add(key)
        raw,obj=read_job(key)
        _require(obj.get("job_id") in (None,key),"LINEAGE_SPEC_ID")
        _require(_canonical_path(obj.get("repo"))==repo,"LINEAGE_CROSS_PROJECT")
        _require(_digest(obj.get("prompt_sha256")),"LINEAGE_PROMPT_ID")
        depth=obj.get("depth",0)
        _require(_integer(depth,64),"LINEAGE_CALL_DEPTH")
        if key==jid:_require(obj==spec,"LINEAGE_CURRENT_SPEC_CHANGED")
        nodes[key]={"spec_sha256":_sha(raw),"call_depth":depth}
        oid=obj.get("order_id")
        if oid:
            _require(isinstance(oid,str) and re.fullmatch(r"(?:od|pl)-[0-9a-f]{12}",oid) is not None,
                     "LINEAGE_WORKFLOW_ID")
            area,id_key=("plans","plan_id") if oid.startswith("pl-") else ("orders","order_id")
            rec=_read_optional(root,root/area/(oid+".json"))
            _require(rec is not None,"LINEAGE_WORKFLOW_MISSING")
            wraw,w=rec
            _require(w.get(id_key)==oid and _canonical_path(w.get("repo"))==repo,"LINEAGE_WORKFLOW_IDENTITY")
            members=w.get("jobs")
            _require(isinstance(members,dict) and len(members)<=MAX_NODES and
                     all(isinstance(k,str) and _job(v) for k,v in members.items()),"LINEAGE_WORKFLOW_MEMBERSHIP")
            origin=w.get("planner_job") if area=="plans" else members.get("author")
            _require(_job(origin),"LINEAGE_WORKFLOW_ORIGIN")
            _require(key in set(members.values())|{origin},"LINEAGE_WORKFLOW_MEMBERSHIP")
            pin={"sha256":_sha(wraw),"origin":origin}
            _require(oid not in workflows or workflows[oid]==pin,"LINEAGE_WORKFLOW_CHANGED")
            workflows[oid]=pin
        parents=[]
        for kind in LINKS:
            v=obj.get(kind)
            if v is None or v=="":continue
            values=v if kind=="also_after" else [v]
            _require(isinstance(values,list) and len(values)<=MAX_NODES and all(_job(x) for x in values),
                     "LINEAGE_LINK_INVALID")
            for target in sorted(set(values)):
                _require(len(edges)<MAX_EDGES,"LINEAGE_EDGE_BOUND")
                edges.append((key,kind,target))
                parents.append(target)
        # Order/plan provenance is a constraint, not an invented dependency.
        child=[walk(target) for target in sorted(set(parents))]
        height=max((v[0]+1 for v in child),default=0)
        roots=set().union(*(v[1] for v in child)) if child else {key}
        _require(len(roots)==1,"LINEAGE_MULTIPLE_ROOTS")
        if oid:_require(workflows[oid]["origin"] in roots,"LINEAGE_WORKFLOW_ORIGIN_MISMATCH")
        visiting.remove(key)
        depths[key]=height
        origins[key]=roots
        return height,roots
    height,roots=walk(jid)
    # Retry/fix paths must not mint a new lineage by erasing the ancestor
    # record: missing native referenced evidence refuses above. A complete
    # authenticated submission authority is still required to rule out
    # deliberate omission of links before spec persistence.
    closure={"schema":"hub.project-lineage.v1","repo":repo,"job_id":jid,
             "nodes":nodes,"edges":sorted(edges),"workflows":workflows}
    return LineageEvidence(jid,next(iter(roots)),nodes[jid]["spec_sha256"],
             hashlib.sha256(_canonical(closure)).hexdigest(),height,
             nodes[jid]["call_depth"],len(nodes),len(edges),len(workflows))


@dataclass(frozen=True)
class RouteBoundContract:
    """Arithmetic contract for an independently enforced route.

    The bound is for every metered input/output token across the entire
    invocation, including retries, hidden context and nested calls. These
    integers alone do not establish enforcement. No currently accepted
    implementation exists. This type is for reviewing a candidate contract.
    """
    route:tuple[str,str,str,str]
    invocation_sha256:str
    adapter_sha256:str
    enforcement_receipt_sha256:str
    max_requests:int
    max_input_per_request:int
    max_output_per_request:int

    def upper_bound(self):
        _require(isinstance(self.route,tuple) and len(self.route)==4 and
                 all(isinstance(x,str) and x for x in self.route),"ROUTE_BOUND_IDENTITY")
        _require(all(_digest(x) for x in (self.invocation_sha256,self.adapter_sha256,self.enforcement_receipt_sha256)),
                 "ROUTE_BOUND_EVIDENCE")
        _require(_integer(self.max_requests,10000,1) and
                 _integer(self.max_input_per_request,minimum=1) and
                 _integer(self.max_output_per_request,minimum=1),"ROUTE_BOUND_LIMIT")
        amount=self.max_requests*(self.max_input_per_request+self.max_output_per_request)
        _require(_integer(amount,minimum=1),"ROUTE_BOUND_OVERFLOW")
        return amount


def require_accepted_route(contract:RouteBoundContract):
    _require(isinstance(contract,RouteBoundContract),"ROUTE_BOUND_CONTRACT_MISSING")
    amount=contract.upper_bound()
    _require((contract.route,contract.adapter_sha256,contract.enforcement_receipt_sha256)
             in ACCEPTED_HARD_BOUND_ROUTES,"ROUTE_HARD_BOUND_NOT_ACCEPTED")
    return amount


def current_route_refusal(route):
    """Actual stage8 release verdict. Never infer a total bound from CLI
    turns, wall time, output cap, past usage, free tier, or caller claims.
    """
    if not isinstance(route,tuple) or len(route)!=4 or not all(isinstance(v,str) and v for v in route):
        return "ROUTE_IDENTITY_INCOMPLETE"
    if route[0] not in CURRENT_AGENTS:return "ROUTE_UNREGISTERED"
    if route[3] not in ("cli","local_direct"):return "ROUTE_KIND_UNREGISTERED"
    return "ROUTE_HARD_BOUND_NOT_ACCEPTED"


def release_blockers():
    """Facts of this revision, not caller-provided booleans.
    Kept separate from legacy admission, no grant can be minted here.
    """
    return ("PROJECT_OWNER_HOLD","OWNER_RELEASE_AUTHORITY_NOT_PROVISIONED",
            "HISTORY_COVERAGE_INCOMPLETE","INDEPENDENT_CUSTODY_NOT_ACCEPTED",
            "AUTHENTICATED_LINEAGE_AUTHORITY_NOT_ACCEPTED",
            "ROUTE_HARD_BOUND_NOT_ACCEPTED","INDEPENDENT_ACCEPTANCE_NOT_COMPLETED")
