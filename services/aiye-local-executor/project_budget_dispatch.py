"""Trusted internal bridge between Hub dispatch and project budget ledger.

No release API or nonzero production policy exists in this stage. The internal
binding factory returns None for legacy un-managed work. daily_token_cap keeps
the emergency project HOLD before invoking this bridge. A future owner-approved
factory must prove route bound, project/lineage, migration and terminal custody.
No field in a job spec, client label, environment variable or ticket enables it.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from project_token_ledger import ProjectTokenLedger, Refused


def _require(ok, reason):
    if not ok:
        raise Refused(reason)


def _native_json(root: Path, path: Path):
    """Read only a bounded regular artifact beneath the trusted root.

    These checks do not replace trusted directory ACL or protect against an
    attacker allowed to replace files concurrently. Custody is a factory gate.
    """
    base = root.resolve(strict=True)
    _require(path.is_relative_to(root), "ARTIFACT_PATH_ESCAPE")
    cur = root
    for part in path.relative_to(root).parts:
        cur = cur / part
        st = cur.lstat()
        _require(not stat.S_ISLNK(st.st_mode) and not getattr(st, "st_file_attributes", 0) & 0x400,
                 "ARTIFACT_LINK")
    _require(path.resolve(strict=True).is_relative_to(base), "ARTIFACT_PATH_ESCAPE")
    st = path.stat()
    _require(stat.S_ISREG(st.st_mode) and st.st_size <= 2 * 1024 * 1024, "ARTIFACT_SIZE_OR_TYPE")
    with path.open("rb") as f:
        raw = f.read(2 * 1024 * 1024 + 1)
    _require(len(raw) <= 2 * 1024 * 1024, "ARTIFACT_SIZE_OR_TYPE")
    def unique(pairs):
        out = {}
        for key, value in pairs:
            _require(key not in out, "DUPLICATE_JSON_KEY")
            out[key] = value
        return out
    d = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    _require(isinstance(d, dict), "ARTIFACT_NOT_OBJECT")
    return raw, d


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical_path(value):
    _require(isinstance(value, str) and bool(value) and Path(value).is_absolute(), "REPO_NOT_CANONICAL")
    return os.path.normcase(str(Path(value).resolve(strict=True)))


@dataclass(frozen=True)
class TrustedBudgetBinding:
    """Internal output of an authority/custody verifier, never deserialized
    from a caller. verifier returns the authenticated measured input+output
    for these exact final receipt bytes or None if unverified.
    """
    ledger: ProjectTokenLedger
    repo: str
    spec_sha256: str
    lineage: str
    depth: int
    route: tuple[str, str, str, str]  # agent, model, actual host, route kind
    upper_bound: int
    verify_dispatch_claim: Callable[[str, str, tuple[str, str, str, str]], bool]
    verify_terminal: Callable[[str, str, str, bytes], int | None]


class SeshatBudgetReadback:
    """Verifier callbacks for a future trusted binding.

    Client MUST be built by the existing SID-pinned issuer transport, not
    supplied by a job. The service verifies MACs; the Hub holds no issuer key.
    This adapter is read-only and cannot replace a successful one-shot
    admit_and_claim call. It does not authenticate the actual host or prove
    a route's maximum token consumption. Those remain separate gates.
    """
    def __init__(self, client, jid, request_digest, spec_sha256, route):
        from project_token_ledger import _job, _digest
        _require(_job(jid) and _digest(request_digest) and _digest(spec_sha256),
                 "BAD_SESHAT_READBACK_IDENTITY")
        _require(isinstance(route,tuple) and len(route)==4 and all(isinstance(v,str) and v for v in route)
                 and route[3]=="cli","BAD_SESHAT_READBACK_ROUTE")
        self._client=client
        self.jid=jid
        self.request_digest=request_digest
        self.spec_sha256=spec_sha256
        self.route=route
        self._dispatch=None

    def _read(self, receipt_sha256=None):
        from project_token_ledger import _digest
        result=self._client.read_budget_evidence(job_id=self.jid,request_digest=self.request_digest,
                 spec_sha256=self.spec_sha256,receipt_sha256=receipt_sha256)
        expected={"schema":"SESHAT_BUDGET_EVIDENCE_v1","job_id":self.jid,
                  "request_digest":self.request_digest,"spec_sha256":self.spec_sha256,
                  "provider":self.route[0],"model":self.route[1]}
        _require(isinstance(result,dict) and all(result.get(k)==v for k,v in expected.items()) and
                 result.get("dispatch_claim_verified") is True,"SESHAT_READBACK_MISMATCH")
        keys=("launch_digest","admission_digest","dispatch_claim_sha256")
        _require(all(_digest(result.get(k)) for k in keys),"SESHAT_READBACK_DIGEST_MISSING")
        chain=tuple(result[k] for k in keys)
        if receipt_sha256 is None:
            _require(set(result)==set(expected)|set(keys)|{"dispatch_claim_verified"},"SESHAT_READBACK_SHAPE")
            return chain
        _require(set(result)==set(expected)|set(keys)|{"dispatch_claim_verified","terminal_digest","receipt_sha256","measured_usage_tokens"},
                 "SESHAT_TERMINAL_READBACK_SHAPE")
        _require(_digest(result.get("terminal_digest")) and result.get("receipt_sha256")==receipt_sha256 and
                 type(result.get("measured_usage_tokens")) is int and 0<=result["measured_usage_tokens"]<=2*10**12,
                 "SESHAT_TERMINAL_READBACK_MISMATCH")
        _require(self._dispatch is not None and chain==self._dispatch,"SESHAT_CHAIN_CHANGED")
        return result["measured_usage_tokens"]

    def verify_dispatch_claim(self, jid, spec_sha256, route):
        _require((jid,spec_sha256,route)==(self.jid,self.spec_sha256,self.route),"SESHAT_READBACK_BINDING_MISMATCH")
        _require(self._dispatch is None,"SESHAT_READBACK_ALREADY_CONSUMED")
        self._dispatch=self._read()
        return True

    def verify_terminal(self, jid, spec_sha256, receipt_sha256, raw):
        _require((jid,spec_sha256)==(self.jid,self.spec_sha256) and _sha(raw)==receipt_sha256,
                 "SESHAT_TERMINAL_BINDING_MISMATCH")
        return self._read(receipt_sha256)


def binding_for(root: Path, jid: str, spec: dict, route: tuple[str, str, str, str]):
    """Legacy unrelated jobs retain their existing path. Held/managed work
    can never obtain the legacy unmetered None by calling this seam directly.
    No production release authority or verified hard-bounded route exists.
    """
    import project_budget_policy
    project_budget_policy.require_legacy_or_refuse(root, spec)
    return None


@dataclass
class DispatchAttempt:
    root: Path
    jid: str
    spec_sha256: str
    identity: dict
    binding: TrustedBudgetBinding
    claimed: bool = False

    def cancel_unclaimed(self):
        _require(not self.claimed, "POSSIBLE_DISPATCH")
        self.binding.ledger.cancel_unclaimed(self.jid, self.spec_sha256)

    def claim(self):
        raw, current = _native_json(self.root, self.root / "jobs" / self.jid / "spec.json")
        _require(_sha(raw) == self.spec_sha256, "SPEC_CHANGED_AFTER_RESERVATION")
        _require(self.binding.verify_dispatch_claim(self.jid, self.spec_sha256, self.binding.route) is True,
                 "DISPATCH_AUTHORIZATION_UNVERIFIED")
        self.binding.ledger.claim(self.jid, self.spec_sha256)
        self.claimed = True

    def settle_final(self):
        """Only a completed accounting claim can settle. Failed verification
        becomes UNKNOWN even when usage_tokens contains a plausible number.
        Any unreadable evidence stops the epoch while retaining the claim.
        """
        if not self.claimed:
            return "NOT_CLAIMED"
        ledger = self.binding.ledger
        try:
            raw, receipt = _native_json(self.root, self.root / "jobs" / self.jid / "receipt.json")
            valid = receipt.get("job_id") == self.jid and all(
                receipt.get(k) == v for k, v in self.identity.items())
            valid = valid and receipt.get("state") in ("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED")
            usage = None
            if valid:
                try:
                    verified = self.binding.verify_terminal(self.jid, self.spec_sha256, _sha(raw), raw)
                except Exception:
                    verified = None
                tokens = receipt.get("tokens")
                if (isinstance(tokens, dict) and tokens.get("source") == "measured"
                        and all(type(tokens.get(k)) is int and tokens[k] >= 0 for k in ("input", "output"))
                        and type(verified) is int and verified == tokens["input"] + tokens["output"]):
                    usage = verified
            return ledger.settle(self.jid, self.spec_sha256, _sha(raw), usage)
        except Exception:
            ledger.stop()
            raise


def reserve_for_dispatch(root: Path, jid: str, spec: dict, *, actual_host: str, route_kind: str):
    """This function is called before existing SESHAT authorization; it never
    authorizes a provider. No reserve for legacy non-managed dispatch.
    """
    route = (str(spec.get("agent") or ""), str(spec.get("model") or ""), actual_host, route_kind)
    bound = binding_for(root, jid, spec, route)
    if bound is None:
        return None
    _require(isinstance(bound, TrustedBudgetBinding), "UNTRUSTED_BINDING")
    _require(route == bound.route and all(route), "ROUTE_BINDING_MISMATCH")
    _require(route_kind == "cli", "MANAGED_LOCAL_DIRECT_NOT_AUTHORIZED")
    _require(type(bound.upper_bound) is int and bound.upper_bound > 0, "ROUTE_BOUND_MISSING")
    _require(callable(bound.verify_dispatch_claim), "DISPATCH_VERIFIER_MISSING")
    _require(callable(bound.verify_terminal), "TERMINAL_VERIFIER_MISSING")
    import re
    _require(isinstance(jid, str) and bool(re.fullmatch(r"jx-[0-9a-f]{12}", jid)), "BAD_JOB_ID")
    raw, saved = _native_json(root, root / "jobs" / jid / "spec.json")
    digest = _sha(raw)
    _require(saved == spec and digest == bound.spec_sha256, "SPEC_IDENTITY_MISMATCH")
    _require(_canonical_path(saved.get("repo")) == _canonical_path(bound.repo), "PROJECT_REPO_MISMATCH")
    depth = saved.get("depth", 0)
    _require(type(depth) is int and depth == bound.depth, "DEPTH_MISMATCH")
    identity = {k: saved.get(k) for k in ("repo", "agent", "model", "prompt_sha256")}
    identity["host"] = actual_host
    _require(all(isinstance(v, str) and v for v in identity.values()), "INCOMPLETE_SPEC_IDENTITY")
    bound.ledger.reserve(jid, bound.lineage, digest, bound.upper_bound, bound.depth)
    return DispatchAttempt(root, jid, digest, identity, bound)
