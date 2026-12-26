"""Hub queue adapters for bounded review, acceptance, and manual backlog loops."""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

import loop_engine
import pipeline
import verdicts


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, obj: dict[str, Any]) -> None:
    loop_engine._rotate_write(path, obj)


def _findings(text: str, marker: str) -> str:
    text = re.sub(rf"(?im)^\s*{marker}:\s*(?:PASS|FAIL|rework|accepted)\s*$", "", text)
    return text.strip()[-6000:]


REVIEW_ONLY = "You are a reviewer: do not implement or change anything. Read the code and report concrete findings with evidence."


def _original_review(root: Path, rec: dict[str, Any], current_id: str) -> dict[str, Any]:
    original_id = rec.get("original_review_job") or rec.get("jobs", {}).get("review-before-1") or current_id
    try:
        return _read(root / "jobs" / original_id / "spec.json")
    except OSError:
        return {}


def _review_prompt(root: Path, rec: dict[str, Any], current_id: str, findings: str, fix_id: str) -> str:
    original = _original_review(root, rec, current_id)
    original_prompt = str(original.get("prompt") or "").replace(verdicts.VERDICT_SUFFIX, "").strip()
    # The original prompt already contains the order brief for normal orders. Include
    # the current record as well, so older orders and later rounds retain its scope.
    brief = pipeline._brief(rec).strip()
    return (f"[ORIGINAL REVIEW INSTRUCTIONS]\n{original_prompt}\n\n{brief}\n\n"
            f"[PRIOR REVIEW FINDINGS: verify each one against the repaired code]\n{findings}\n\n"
            f"[FIX REPORT]\nRead the report and summary of fix job {fix_id}; the hub attaches it when this review starts. "
            "Check its claims against the actual diff.\n\n"
            f"{REVIEW_ONLY}\n\n{verdicts.VERDICT_SUFFIX}")


def _base(spec: dict[str, Any]) -> dict[str, Any]:
    keys = ("repo", "client", "ticket", "decision_id", "urgency", "deliver_by",
            "loop_deadline_at", "loop_scope", "loop_token_budget")
    return {k: spec[k] for k in keys if spec.get(k) is not None}


def _limits(state: dict[str, Any]) -> dict[str, Any]:
    remaining = int(state["deadline_at"] - time.time())
    if remaining < 20:
        raise ValueError("loop deadline expired before job submission")
    return {"max_seconds": min(600, remaining), "loop_deadline_at": state["deadline_at"]}


def _witness(root: Path, reference: str, criterion: dict[str, Any], candidate_job: str) -> bool:
    """Accept only a hash-bound hub job artifact whose bytes satisfy the declared checks."""
    match = re.fullmatch(r"job:(jx-[a-f0-9]{12})/(stdout\.log|stderr\.log|receipt\.json)#sha256=([a-f0-9]{64})", reference)
    if not match or match[1] != candidate_job:
        return False
    path = root / "jobs" / match[1] / match[2]
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if not data or hashlib.sha256(data).hexdigest() != match[3]:
        return False
    content = data.decode("utf-8", errors="replace")
    required = criterion.get("required_output_fragments") or []
    forbidden = criterion.get("forbidden_output_fragments") or []
    if not isinstance(required, list) or not required or not all(
            isinstance(s, str) and s in content for s in required):
        return False
    if not isinstance(forbidden, list) or any(not isinstance(s, str) or s in content for s in forbidden):
        return False
    if criterion.get("machine_check") == "hub_tests":
        if match[2] != "receipt.json":
            return False
        try:
            receipt = json.loads(content)
            tests = receipt.get("tests") or {}
        except ValueError:
            return False
        if (tests.get("verdict") != "PASS" or tests.get("verified_by_hub") is not True or
                tests.get("tested_head") != receipt.get("git_head") or tests.get("tested_dirty") is not False):
            return False
    return True


def _queued_step(root: Path, oid: str, step: str) -> str | None:
    for folder in (root / "jobs").glob("jx-*"):
        try:
            spec = _read(folder / "spec.json")
        except (OSError, ValueError):
            continue
        if spec.get("order_id") == oid and spec.get("step_id") == step:
            return folder.name
    return None


def _escalate(root: Path, state: dict[str, Any], source: str, reason: str,
              event: Callable[..., None]) -> None:
    state["phase"], state["reason"] = "ESCALATED", reason
    loop_engine.strict_record(root, state)
    event(root, "LOOP_ESCALATED", source, order_id=state["order_id"], reason=reason,
          evidence=str(loop_engine._strict_path(root, state["order_id"], state["kind"])))


def review_terminal(root: Path, jid: str, spec: dict[str, Any], status: str,
                    submit: Callable[[Path, dict[str, Any]], str], event: Callable[..., None]) -> None:
    if not loop_engine.loops_enabled() or spec.get("role") != "review" or not spec.get("order_id"):
        return
    oid = spec["order_id"]
    path = root / "orders" / f"{oid}.json"
    if not path.exists():
        return
    rec = _read(path)
    if rec.get("jobs", {}).get("review") != jid:
        return
    prior = loop_engine._strict_load(root, oid, "review")
    resuming = prior.get("pending_source") == jid
    if jid in prior.get("sources", {}) and not resuming:
        return
    stdout = (root / "jobs" / jid / "stdout.log").read_text(encoding="utf-8", errors="replace")
    verdict = verdicts.parse_verdict(stdout) if status == "SUCCEEDED" else None
    # Judge whether a review actually reviewed the code before interpreting its
    # verdict. An implementation refusal with PASS/FAIL/ no verdict is invalid.
    if status == "SUCCEEDED" and verdicts.invalid_review(stdout):
        state = loop_engine._strict_load(root, oid, "review")
        if jid in state.get("invalid_reviews", []):
            return
        invalid = list(state.get("invalid_reviews", [])) + [jid]
        if len(invalid) > 1:
            loop_engine.strict_record(root, state, invalid_reviews=invalid)
            _escalate(root, state, jid, "REVIEW_INVALID", event)
            return
        step = "review-retry-1"
        retry_id = _queued_step(root, oid, step)
        if not retry_id:
            retry = {**_base(spec), "agent": spec["agent"], "kind": "code-review", "role": "review",
                     "mode": "audit", "allow_edits": False, "repo": rec["repo"], "ref": "@after",
                     "after": spec["after"], "context_from_after": True,
                     "needs_tests_pass": bool(rec.get("tests")), "order_id": oid, "step_id": step,
                     "purpose": "Fresh review after invalid review",
                     "prompt": _review_prompt(
                         root, rec, jid,
                         rec.get("last_review_findings") or
                         "Previous review was invalid; review the full brief and code.",
                         spec["after"])}
            retry_id = submit(root, retry)
        rec.setdefault("original_review_job", rec.get("jobs", {}).get("review-before-1") or jid)
        rec["jobs"]["review-invalid-1"] = jid
        rec["jobs"]["review"] = retry_id
        _write(path, rec)
        loop_engine.strict_record(root, state, invalid_reviews=invalid,
                                  budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [retry_id])))
        event(root, "REVIEW_INVALID", jid, order_id=oid, retry_job=retry_id)
        return
    if verdict == "accepted":
        if rec.get("acceptance_criteria"):
            queue_verifier(root, jid, spec, rec, submit, event)
        else:
            state = loop_engine._strict_load(root, oid, "review")
            loop_engine.strict_record(root, state, phase="READY_FOR_HUMAN_ACCEPTANCE", accepted_review=jid)
        return
    state = loop_engine._strict_load(root, oid, "review")
    findings = _findings(stdout, "REVIEW_VERDICT") if verdict == "rework" else ""
    if not findings:
        _escalate(root, state, jid, "UNKNOWN_REVIEW_FINDINGS", event)
        return
    source_receipt = _read(root / "jobs" / jid / "receipt.json")
    candidate_sha = source_receipt.get("git_head")
    if not candidate_sha:
        _escalate(root, state, jid, "UNKNOWN_CANDIDATE_SHA", event)
        return
    failure = [{"id": "review", "diagnostic": findings, "error_class": "REWORK"}]
    if rec.get("tests") and pipeline.fix_rounds_used(rec) >= pipeline.fix_cycles(rec):
        _escalate(root, state, jid, "ROUND_CAP", event)
        return
    state, decision = (prior, "ENQUEUE") if resuming else loop_engine.strict_decide(root, oid, "review", jid, failure)
    if decision != "ENQUEUE":
        if decision != "ENQUEUE" and state["phase"] == "ESCALATED":
            event(root, "LOOP_ESCALATED", jid, order_id=oid, reason=state.get("reason"))
        return
    # A pending intent is persisted before either queue operation. Queue receipts
    # and the order binding are saved immediately after each successful submit.
    author_id = rec["jobs"].get("author")
    author = _read(root / "jobs" / author_id / "spec.json")
    rung = state["rung"]
    limits = _limits(state)
    fix = {**_base(author), "agent": "auto" if rung == "premium" else author["agent"], "kind": "code", "role": "fix",
           "model_tier": "standard" if rung == "premium" else rung, "mode": "code", "allow_edits": True,
           "run_tests": bool(rec.get("tests", True)),
           **({"path_scope": author["path_scope"]} if author.get("path_scope") else {}),
           **({"avoid": [author["agent"]]} if rung == "premium" else {}),
           **limits,
           "repo": rec["repo"], "ref": "@after", "after": spec["after"],
           "fix_for": spec["after"], "fix_cycles_left": max(0, pipeline.fix_cycles(rec) - pipeline.fix_rounds_used(rec) - 1),
           "review_rework_fix": True, "tests_ref": author.get("tests_ref") or author.get("ref_sha") or author.get("ref"),
           "order_id": oid, "step_id": f"review-fix-{state['round']}",
           "escalation_reason": f"{spec['after']}: prior lower-rung work needs review rework" if rung == "premium" else None,
           "purpose": f"Review rework round {state['round']}: {rec['goal'][:140]}",
           "prompt": f"GOAL: {rec['goal']}\nCandidate SHA: {candidate_sha}\nFix these review findings within the existing scope:\n{findings}\n"}
    fix_id = (state.get("fix_job") if state.get("fix_job_round") == state["round"] else None) or _queued_step(root, oid, fix["step_id"])
    if not fix_id:
        fix_id = submit(root, fix)
    loop_engine.strict_record(root, state, fix_job=fix_id, fix_job_round=state["round"],
                              budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [fix_id])))
    review = {**_base(spec), "agent": "auto", "kind": "code-review",
              "role": "review", "mode": "audit", "allow_edits": False,
              **limits,
              "repo": rec["repo"], "ref": "@after", "after": fix_id,
              "context_from_after": True, "needs_tests_pass": bool(rec.get("tests")),
              "order_id": oid, "step_id": f"review-{state['round']}",
              "avoid": sorted(set(spec.get("avoid") or []) | {author["agent"]}),
              "purpose": f"Fresh review round {state['round']}: {rec['goal'][:140]}",
              "prompt": _review_prompt(root, rec, jid, findings, fix_id)}
    review_id = (state.get("review_job") if state.get("review_job_round") == state["round"] else None) or _queued_step(root, oid, review["step_id"])
    if not review_id:
        review_id = submit(root, review)
    rec["jobs"][f"review-before-{state['round']}"] = jid
    rec.setdefault("original_review_job", rec["jobs"].get("review-before-1") or jid)
    rec["last_review_findings"] = findings
    rec["jobs"][f"review-fix-{state['round']}"] = fix_id
    rec["last_code_step"] = f"review-fix-{state['round']}"
    rec["jobs"]["review"] = review_id
    _write(path, rec)
    loop_engine.strict_record(root, state, review_job=review_id, review_job_round=state["round"], pending_source=None,
                              budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [review_id])))
    event(root, "REVIEW_REWORK_QUEUED", jid, order_id=oid, fix_job=fix_id, review_job=review_id, rung=rung)


def rework_tests_terminal(root: Path, jid: str, spec: dict[str, Any], tests: dict[str, Any],
                          submit: Callable[[Path, dict[str, Any]], str], event: Callable[..., None]) -> None:
    """Retry a review fix on a distinct hub test failure; stop before a third identical failure."""
    if not loop_engine.loops_enabled() or not str(spec.get("step_id") or "").startswith("review-fix-"):
        return
    if tests.get("verdict") == "PASS":
        return
    oid = spec["order_id"]
    state = loop_engine._strict_load(root, oid, "review")
    if jid in state.get("sources", {}):
        return
    failures = [{"id": str(c.get("name") or "test"), "error_class": str(c.get("exit") or tests.get("verdict")),
                 "diagnostic": str(c.get("output_tail") or "")} for c in tests.get("commands", []) if c.get("exit") != 0]
    if not failures:
        _escalate(root, state, jid, "UNKNOWN_HUB_TEST_FAILURE", event)
        return
    state, decision = loop_engine.strict_decide(root, oid, "review", jid, failures)
    if decision != "ENQUEUE":
        event(root, "LOOP_ESCALATED", jid, order_id=oid, reason=state.get("reason"))
        return
    rec_path = root / "orders" / f"{oid}.json"
    rec = _read(rec_path)
    review_id = rec["jobs"].get("review")
    review_spec = _read(root / "jobs" / review_id / "spec.json")
    diagnostic = "\n".join(f"{f['id']}: {f['diagnostic']}" for f in failures)
    rung = state["rung"]
    limits = _limits(state)
    fix = {**_base(spec), "agent": "auto" if rung == "premium" else spec["agent"], "kind": "code", "role": "fix", "model_tier": "standard" if rung == "premium" else rung,
           **({"avoid": [spec["agent"]]} if rung == "premium" else {}),
           "mode": "code", "allow_edits": True, "run_tests": True, **limits,
           **({"path_scope": spec["path_scope"]} if spec.get("path_scope") else {}),
           "repo": rec["repo"], "ref": "@after", "after": jid, "fix_for": jid,
           "fix_cycles_left": 0, "tests_ref": spec.get("tests_ref") or spec.get("ref_sha") or spec.get("ref"),
           "order_id": oid, "step_id": f"review-fix-{state['round']}",
           "escalation_reason": f"{jid}: prior lower-rung work failed hub tests" if rung == "premium" else None,
           "purpose": "Fix hub test failure in review rework", "prompt": f"GOAL: {rec['goal']}\nHub test failure:\n{diagnostic}"}
    fix_id = submit(root, fix)
    loop_engine.strict_record(root, state, fix_job=fix_id,
                              budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [fix_id])))
    review = {**_base(review_spec), "agent": "auto", "kind": "code-review", "role": "review",
              "mode": "audit", "allow_edits": False, **limits,
              "repo": rec["repo"], "ref": "@after", "after": fix_id, "context_from_after": True,
              "needs_tests_pass": True, "order_id": oid, "step_id": f"review-{state['round']}",
              "purpose": "Fresh review after hub test repair",
              "prompt": _review_prompt(root, rec, review_id, diagnostic, fix_id)}
    next_review = submit(root, review)
    rec["jobs"][f"review-before-{state['round']}"] = review_id
    rec.setdefault("original_review_job", rec.get("jobs", {}).get("review-before-1") or review_id)
    rec["jobs"][f"review-fix-{state['round']}"] = fix_id
    rec["jobs"]["review"] = next_review
    _write(rec_path, rec)
    loop_engine.strict_record(root, state, review_job=next_review, pending_source=None,
                              budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [next_review])))
    event(root, "REWORK_TEST_RETRY_QUEUED", jid, order_id=oid, fix_job=fix_id, review_job=next_review)


def queue_verifier(root: Path, jid: str, spec: dict[str, Any], rec: dict[str, Any],
                   submit: Callable[[Path, dict[str, Any]], str], event: Callable[..., None]) -> None:
    oid = rec["order_id"]
    if rec["jobs"].get("verifier"):
        return
    criteria = rec.get("acceptance_criteria")
    if not isinstance(criteria, list) or not criteria:
        return
    state = loop_engine._strict_load(root, oid, "acceptance")
    if (len({str(c.get("id")) for c in criteria if isinstance(c, dict)}) != len(criteria) or
            any(not isinstance(c, dict) or
                not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(c.get("id") or "")) or
                not isinstance(c.get("required_output_fragments"), list) or
                not c["required_output_fragments"] for c in criteria)):
        _escalate(root, state, jid, "INVALID_CRITERIA_SNAPSHOT", event)
        return
    candidate = _read(root / "jobs" / spec["after"] / "receipt.json")
    tests = candidate.get("tests") or {}
    if rec.get("tests") and (tests.get("verdict") != "PASS" or not tests.get("verified_by_hub")):
        _escalate(root, state, jid, "MISSING_HUB_TEST_WITNESS", event)
        return
    sha = candidate.get("git_head")
    if not sha:
        _escalate(root, state, jid, "UNKNOWN_CANDIDATE_SHA", event)
        return
    criteria_hash = hashlib.sha256(json.dumps(criteria, sort_keys=True).encode()).hexdigest()
    state, decision = loop_engine.strict_decide(root, oid, "acceptance", jid,
        [{"id": "criteria", "diagnostic": criteria_hash}], jobs_to_reserve=1)
    if decision != "ENQUEUE":
        return
    prompt = (f"Read-only acceptance audit for order {oid}. Candidate SHA: {sha}. Criteria hash: {criteria_hash}. "
              "Check the current diff against each criterion below. Report one line per criterion as "
              "CRITERION <id>: PASS | evidence: job:<job_id>/<stdout.log|stderr.log|receipt.json>#sha256=<64 hex>. "
              "The referenced artifact must exist and contain every required_output_fragment and no forbidden_output_fragment. "
              "Use receipt.json with verified_by_hub PASS for machine_check=hub_tests. End with exactly one line "
              "ACCEPTANCE_VERDICT: PASS or ACCEPTANCE_VERDICT: FAIL. PASS is a proposal for human acceptance.\n"
              + json.dumps(criteria, ensure_ascii=False, indent=2))
    # Re-evaluate the review route against the candidate author. The current
    # reviewer's named carrier may only offer a weaker default model.
    raw = {**_base(spec), "agent": "auto", "kind": "code-review", "role": "review",
           "mode": "audit", "allow_edits": False,
           **_limits(state),
           "repo": rec["repo"], "ref": "@after", "after": spec["after"],
           "order_id": oid, "step_id": "verifier", "context_from_after": True,
           "purpose": "Read-only order acceptance audit", "prompt": prompt}
    if (spec.get("extra_high") or spec.get("model_tier") == "extra"
            or (spec.get("review_policy") or {}).get("wanted", 0) >= 50):
        raw["extra_high"] = True
    verifier_id = submit(root, raw)
    rec["jobs"]["verifier"] = verifier_id
    _write(root / "orders" / f"{oid}.json", rec)
    loop_engine.strict_record(root, state, verifier_job=verifier_id, candidate_job=spec["after"], candidate_sha=sha,
                              criteria_hash=criteria_hash, pending_source=None,
                              budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [verifier_id])))
    event(root, "ACCEPTANCE_VERIFIER_QUEUED", jid, order_id=oid, verifier_job=verifier_id)


def verifier_terminal(root: Path, jid: str, spec: dict[str, Any], status: str,
                      event: Callable[..., None]) -> None:
    if not loop_engine.loops_enabled() or spec.get("step_id") != "verifier" or not spec.get("order_id"):
        return
    oid = spec["order_id"]
    state = loop_engine._strict_load(root, oid, "acceptance")
    if state.get("phase") != "ACTIVE":
        return
    text = (root / "jobs" / jid / "stdout.log").read_text(encoding="utf-8", errors="replace")
    match = re.search(r"(?im)^ACCEPTANCE_VERDICT:[ \t]*(PASS|FAIL)[ \t]*\Z", text.strip())
    verdict = match.group(1).upper() if match and status == "SUCCEEDED" else None
    rec = _read(root / "orders" / f"{oid}.json")
    criteria = rec.get("acceptance_criteria") or []
    checks = re.findall(r"(?im)^CRITERION\s+([A-Za-z0-9_.-]+):\s*(PASS|FAIL|UNKNOWN)\s*\|\s*evidence:\s*(\S+)\s*$", text)
    declared = {c["id"] for c in criteria if isinstance(c, dict) and "id" in c}
    current = _read(root / "jobs" / jid / "receipt.json")
    try:
        candidate_receipt = _read(root / "jobs" / state["candidate_job"] / "receipt.json") if state.get("candidate_job") else {}
    except (OSError, ValueError):
        candidate_receipt = {}
    evidence_ok = (bool(declared) and len(checks) == len(declared) and
                   {c[0] for c in checks} == declared and all(c[1].upper() == "PASS" for c in checks) and
                   all(_witness(root, ref, next(c for c in criteria if c["id"] == key), state.get("candidate_job"))
                       for key, _, ref in checks) and
                   current.get("git_head") == state.get("candidate_sha") and
                   candidate_receipt.get("git_head") == state.get("candidate_sha") and
                   hashlib.sha256(json.dumps(criteria, sort_keys=True).encode()).hexdigest() == state.get("criteria_hash"))
    if verdict == "PASS" and evidence_ok:
        state["phase"] = "READY_FOR_HUMAN_ACCEPTANCE"
        loop_engine.strict_record(root, state, verifier_job=jid)
        event(root, "ACCEPTANCE_AUDIT_READY", jid, order_id=oid, verdict="PASS")
    else:
        _escalate(root, state, jid, "ACCEPTANCE_FAIL" if verdict == "FAIL" else "UNKNOWN_ACCEPTANCE", event)


def backlog_pull(root: Path, backlog: Path, item: str,
                 create_order: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Explicit CLI pull. READY requires an owner-authored JSON order block."""
    if not loop_engine.loops_enabled():
        raise ValueError("AIYE_LOOPS=off")
    text = backlog.read_text(encoding="utf-8")
    heading = re.search(rf"(?m)^##\s+{re.escape(item)}(?:\.|\b)[^\n]*", text)
    if not heading:
        raise ValueError("backlog item not found")
    section = text[heading.start():]
    section = section.split("\n## ", 1)[0]
    if not re.search(r"(?im)^STATUS:\s*READY\s*$", section):
        raise ValueError("backlog item is not READY")
    block = re.search(r"```json\s*(\{.*?\})\s*```", section, re.S)
    if not block:
        raise ValueError("READY item needs an owner-authored JSON order block")
    order = json.loads(block.group(1))
    required = ("goal", "references", "scenarios", "acceptance_criteria", "repo", "ref", "scope", "edit_grant", "route", "budget", "author")
    if any(not order.get(key) for key in required) or order["edit_grant"] is not True:
        raise ValueError("READY order lacks required fields or edit grant")
    if not isinstance(order["author"], dict) or not order["author"].get("prompt"):
        raise ValueError("READY order needs author.prompt")
    scope, route, budget = order["scope"], order["route"], order["budget"]
    if (not isinstance(scope, list) or not scope or
            any(not isinstance(p, str) or not p or p.startswith(("/", "\\")) or
                ".." in Path(p).parts or ":" in p for p in scope)):
        raise ValueError("READY scope must be a nonempty list of relative paths")
    if (not isinstance(route, dict) or route.get("agent") not in
            ("auto", "claude", "codex", "cursor", "opencode") or
            route.get("model_tier") not in ("cheap", "standard", "premium", "extra") or
            set(route) - {"agent", "model_tier"}):
        raise ValueError("READY route must specify agent and model_tier")
    if (not isinstance(budget, dict) or set(budget) != {"max_seconds", "max_tokens", "max_rounds"} or
            any(type(budget[k]) is not int or budget[k] <= 0 for k in budget) or
            budget["max_seconds"] < 20 or budget["max_rounds"] > 3):
        raise ValueError("READY budget needs positive max_seconds, max_tokens and max_rounds")
    if order["author"].get("agent", route["agent"]) != route["agent"] or \
            order["author"].get("model_tier", route["model_tier"]) != route["model_tier"]:
        raise ValueError("READY author conflicts with route")
    if order.get("review") and (not isinstance(order["review"], dict) or
                                order["review"].get("agent", route["agent"]) != route["agent"] or
                                order["review"].get("model_tier", route["model_tier"]) != route["model_tier"]):
        raise ValueError("READY review conflicts with route")
    order["author"].update(route)
    order["loop_deadline_at"] = time.time() + budget["max_seconds"]
    digest = hashlib.sha256(block.group(1).encode()).hexdigest()
    binding = root / "state" / "loops" / "backlog-bindings.json"
    bindings = _read(binding) if binding.exists() else {}
    key = f"{item}:{digest}"
    if key in bindings:
        if bindings[key].get("state") != "ENQUEUED":
            raise ValueError("backlog pull has an unresolved pending intent; reconcile before retry")
        return bindings[key]
    if any(k.startswith(item + ":") for k in bindings):
        raise ValueError("active order already bound; explicit supersession required")
    bindings[key] = {"item": item, "revision": digest, "state": "PENDING_INTENT"}
    loop_engine._rotate_write(binding, bindings)
    result = create_order(order)
    bindings[key] = {"item": item, "revision": digest, "order_id": result["order_id"], "state": "ENQUEUED"}
    loop_engine._rotate_write(binding, bindings)
    return bindings[key]
