"""Plans: GOAL -> planner job -> MOVES -> forecast -> the owner's ONE decision -> a cascade of ordinary hub jobs.

Flow (owner 2026-10-13: the goal, references and scenarios come from the chat/Hestia; then planning; then split into moves,
parallel work and a cascade - cheap workers do the bulk, a stronger model assembles and checks on the way back up):
  1. create_plan   the caller gives goal (+references, scenarios, repo, urgency). A normal hub job (role=plan, mode=audit) is queued
                   and asked to answer with a JSON plan. No goal -> GOAL_REQUIRED (restore it or ask the owner in the caller's chat).
  2. ingest        when the planner job has finished the plan is parsed and validated; the hub adds forecasts. State PROPOSED
                   (or PLAN_INVALID with the reasons). Called lazily by plan_status; nothing runs in the background.
  3. accept        ONE decision (by the owner, passed on by the caller): the moves become jobs with `after`/`also_after`, workers on
                   cheap rungs, the final assembler/reviewer on a stronger rung and on another agent where possible.

Honest limits of this first version: durations come from the hub's own job statistics (median seconds per agent/model/role) and fall
back to a stated default; token counts are NOT forecast (no per-job token record exists for every CLI). Code moves must form ONE chain
on one branch (each code move continues from the previous one); parallel moves are analysis/text moves.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

MAX_MOVES = 12
ROLES = ("implement", "fix", "review", "analyze", "plan", "classify")
HINT_AGENTS = ("claude", "cursor", "codex", "codex2", "opencode", "openrouter")   # the planner may suggest; the hub still validates and may refuse
WORKER_ROLES = ("implement", "fix", "classify")
ASSEMBLER_ROLES = ("review", "analyze", "plan")
DEFAULT_SECONDS = 600
PLAN_ID = re.compile(r"pl-[a-f0-9]{12}")
# Kill switch: AIYE_PLAN_ASSEMBLY_REVIEW=0 restores the one-line REVIEW_VERDICT-only final review.
ASSEMBLY_REVIEW_ENV = "AIYE_PLAN_ASSEMBLY_REVIEW"
PLAN_REPAIR_SCHEMA = "AIYE_PLAN_REPAIR_v2"

PLANNER_INSTRUCTIONS = """You are the PLANNER. You have NO tools in this job and the files named under REFERENCES are NOT readable by you: do not try to
explore, read or list anything (a first trial on 2026-10-13 spent its whole turn looking for a file and never answered). Plan from the text of
this order alone, and make the first move of the plan the one that reads the references. Your entire answer is the JSON block below. Do not write code. Split the goal into MOVES that cheaper models can execute one by one, and
answer with ONE JSON object inside a ```json fenced block, nothing after it:
{"moves": [{"id": "m1", "title": "short", "prompt": "complete, self-contained instructions for this move (the executor sees only this
and the order brief)", "role": "implement|fix|review|analyze|plan|classify", "depends_on": [], "produces": "branch|text", "agent": "optional hint"}],
 "notes": "assumptions, risks, what is unknown"}
Rules: at most 10 moves; each move small enough for a cheap model (about 15 minutes); ids unique; depends_on lists ids of earlier moves;
moves with no dependency between them run in parallel, so use that for analysis/research; "branch" moves change the repository and must
form ONE chain (each continues the previous branch move); the LAST move must be role review (assemble and verify everything above it).
State acceptance checks inside the prompts. "agent" is an optional hint: respect caller restrictions and omit hints for voluntary selection; the final review should be on a DIFFERENT agent than the workers; leave it out when unsure. FEASIBILITY FIRST: before the moves, check what the goal needs that may not exist yet or cannot answer during a run (an actor or agent that must reply or approve, a file, access, a running service). Never plan a move that waits for something that is not there: either make an early move that prepares it, or plan the work as "can be produced, cannot be verified here": say in notes exactly what cannot be checked and who has to check it. Open questions with your default answers belong in notes and are an acceptable outcome. If the goal is too vague to plan, answer {"moves": [], "notes": "what is missing"}."""


VERDICT_SUFFIX = ("End your answer with exactly one last line: REVIEW_VERDICT: PASS (everything above meets the goal) or REVIEW_VERDICT: FAIL "
                  "(anything is missing, wrong or could not be verified).")


def assembly_review_enabled() -> bool:
    """Final-review assembly check is on by default; set AIYE_PLAN_ASSEMBLY_REVIEW=0 to kill it."""
    return os.environ.get(ASSEMBLY_REVIEW_ENV, "1") != "0"


def normalize_acceptance_criteria(raw: Any) -> list[dict[str, str]]:
    """Light plan criteria: {id, description}. Strings become c1..cN. Empty / invalid -> []."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            cid = str(item.get("id") or "").strip()
            desc = str(item.get("description") or item.get("text") or cid).strip()
        elif isinstance(item, str) and item.strip():
            cid, desc = f"c{i + 1}", item.strip()
        else:
            continue
        if not cid or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", cid) or cid in seen or not desc:
            continue
        seen.add(cid)
        out.append({"id": cid, "description": desc[:500]})
        if len(out) >= 30:
            break
    return out


def assembly_review_suffix(criteria: list[dict[str, str]]) -> str:
    """Prompt block for the plan's final review move: criterion lines plus REVIEW_VERDICT."""
    listed = "\n".join(f"- {c['id']}: {c['description']}" for c in criteria)
    return (
        "Diff against the GOAL's acceptance_criteria. Check each criterion. "
        "Confirm with `CRITERION <id>: PASS|FAIL` lines and `REVIEW_VERDICT: PASS|FAIL`.\n"
        "Acceptance criteria:\n" + listed + "\n"
        "End your answer with one `CRITERION <id>: PASS|FAIL` line per criterion above, then exactly one last line: "
        "REVIEW_VERDICT: PASS (everything above meets the goal) or REVIEW_VERDICT: FAIL "
        "(anything is missing, wrong or could not be verified)."
    )


def _loop_state_path(root: Path, plan_id: str) -> Path:
    return root / "state" / "plan_loops" / (plan_id + ".json")


def _store_assembly(root: Path, plan_id: str, assembly: dict[str, Any]) -> None:
    """Persist assembly under state/plan_loops/<plan_id>.json without breaking plan_self_repair schema."""
    path = _loop_state_path(root, plan_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}
    if not existing:
        existing = {"schema": PLAN_REPAIR_SCHEMA, "plan_id": plan_id, "moves": {}}
    elif existing.get("schema") not in (None, PLAN_REPAIR_SCHEMA):
        # Unsupported repair schema: do not mutate moves; still record assembly for plan_status.
        pass
    elif "moves" not in existing or not isinstance(existing.get("moves"), dict):
        existing.setdefault("schema", PLAN_REPAIR_SCHEMA)
        existing.setdefault("plan_id", plan_id)
        existing["moves"] = existing.get("moves") if isinstance(existing.get("moves"), dict) else {}
    existing["assembly"] = assembly
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_assembly(root: Path, plan_id: str) -> dict[str, Any] | None:
    path = _loop_state_path(root, plan_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    asm = data.get("assembly") if isinstance(data, dict) else None
    return asm if isinstance(asm, dict) else None


class PlanError(ValueError):
    pass


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dir(root: Path) -> Path:
    d = root / "plans"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(root: Path, plan_id: str) -> Path:
    if not PLAN_ID.fullmatch(plan_id or ""):
        raise PlanError("unknown plan")
    return _dir(root) / f"{plan_id}.json"


def _save(root: Path, rec: dict[str, Any]) -> None:
    p = _path(root, rec["plan_id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _load(root: Path, plan_id: str) -> dict[str, Any]:
    p = _path(root, plan_id)
    if not p.exists():
        raise PlanError("unknown plan")
    return json.loads(p.read_text(encoding="utf-8"))


def extract_plan_json(text: str) -> dict[str, Any] | None:
    """The LAST parseable JSON object with a `moves` list in the planner's answer (fenced block first, then any object)."""
    candidates = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if not candidates:
        start = text.rfind('{"moves"')
        if start >= 0:
            candidates = [text[start:]]
    for raw in reversed(candidates):
        for end in range(len(raw), 0, -1):          # tolerate trailing noise after the object
            if raw[end - 1] != "}":
                continue
            try:
                obj = json.loads(raw[:end])
            except ValueError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("moves"), list):
                return obj
            break
    return None


def validate_moves(obj: dict[str, Any], has_repo: bool) -> tuple[list[dict[str, Any]], list[str]]:
    """Clean moves + the reasons the plan is unusable. The hub appends a final reviewer if the planner forgot it."""
    errors: list[str] = []
    raw = obj.get("moves") or []
    if not raw:
        return [], ["the planner returned no moves" + (": " + str(obj.get("notes"))[:300] if obj.get("notes") else "")]
    if len(raw) > MAX_MOVES:
        return [], [f"too many moves ({len(raw)} > {MAX_MOVES}): split the goal into separate orders"]
    moves, seen = [], set()
    for i, m in enumerate(raw):
        if not isinstance(m, dict):
            errors.append(f"move {i + 1} is not an object")
            continue
        mid = str(m.get("id") or f"m{i + 1}")
        role = str(m.get("role") or "").lower()
        deps = [str(d) for d in (m.get("depends_on") or [])]
        produces = str(m.get("produces") or ("branch" if role in ("implement", "fix") and has_repo else "text")).lower()
        if mid in seen:
            errors.append(f"duplicate move id {mid}")
        if role not in ROLES:
            errors.append(f"move {mid}: role must be one of {', '.join(ROLES)}")
        if produces not in ("branch", "text"):
            errors.append(f"move {mid}: produces must be branch or text")
        if produces == "branch" and not has_repo:
            produces = "text"          # a model naturally says "branch" for writing work: with no repository the result is the text of its report
        if not str(m.get("prompt") or "").strip():
            errors.append(f"move {mid}: empty prompt")
        bad = [d for d in deps if d not in seen]
        if bad:
            errors.append(f"move {mid}: depends_on {bad} must name EARLIER moves")
        seen.add(mid)
        hint = str(m.get("agent") or "").lower()
        moves.append({"id": mid, "title": str(m.get("title") or mid)[:120], "prompt": str(m.get("prompt") or ""), "role": role,
                      "depends_on": deps, "produces": produces, **({"agent_hint": hint} if hint in HINT_AGENTS else {})})
    branch = [m for m in moves if m["produces"] == "branch"]
    for k, m in enumerate(branch):
        if k and not any(d == branch[k - 1]["id"] or d in _ancestors(moves, branch[k - 1]["id"]) or branch[k - 1]["id"] in _ancestors(moves, m["id"])
                         for d in m["depends_on"] + [None]):
            errors.append(f"branch move {m['id']} must continue the previous branch move {branch[k - 1]['id']} (one chain)")
    if errors:
        return moves, errors
    dependents = {d for m in moves for d in m["depends_on"]}
    sinks = [m for m in moves if m["id"] not in dependents]
    if not all(m["role"] in ASSEMBLER_ROLES for m in sinks):
        moves.append({"id": "final-review", "title": "Assemble and verify (added by the hub)", "role": "review", "produces": "text",
                      "depends_on": [m["id"] for m in sinks], "added_by_hub": True,
                      "prompt": "Assemble the results of all previous moves into one answer for the owner and verify them against the GOAL "
                                "and its acceptance_criteria (diff, accumulation, repository state): "
                                "what is done, what is not, what is wrong. Treat every earlier move's claims as unverified."})
    return moves, errors


def _ancestors(moves: list[dict[str, Any]], mid: str) -> set[str]:
    by = {m["id"]: m for m in moves}
    out: set[str] = set()
    stack = list(by.get(mid, {}).get("depends_on", []))
    while stack:
        d = stack.pop()
        if d not in out:
            out.add(d)
            stack.extend(by.get(d, {}).get("depends_on", []))
    return out


def forecast(moves: list[dict[str, Any]], estimate: Callable[[dict[str, Any]], dict[str, Any]], parallel: int,
             urgency: str, deliver_by: str | None) -> dict[str, Any]:
    """Per-move duration/agent estimates and the plan's critical path. `estimate(move)` is supplied by the hub."""
    est = {m["id"]: estimate(m) for m in moves}
    eff = lambda e, key="expected_seconds": e.get(key, e["seconds"])        # rework-aware when the estimator supplies it, else the plain duration
    finish: dict[str, float] = {}
    best: dict[str, float] = {}
    for m in moves:                                   # moves are in dependency order (validated)
        start = max((finish[d] for d in m["depends_on"]), default=0.0)
        finish[m["id"]] = start + eff(est[m["id"]])
        best[m["id"]] = max((best[d] for d in m["depends_on"]), default=0.0) + est[m["id"]]["seconds"]
    total = sum(eff(e) for e in est.values())
    critical = max(finish.values(), default=0.0)
    makespan = max(critical, total / max(1, parallel))
    optimistic = max(max(best.values(), default=0.0), sum(e["seconds"] for e in est.values()) / max(1, parallel))
    warnings = []
    for m in moves:
        e = est[m["id"]]
        if e.get("budget_state") in ("red", "exhausted"):
            warnings.append(f"{m['id']}: {e['agent']} budget is {e['budget_state']}")
        if e.get("basis") == "default":
            pass
    if any(e.get("basis") == "default" for e in est.values()):
        warnings.append(f"some durations are a default of {DEFAULT_SECONDS // 60} min (no job history for that agent/model/role)")
    if deliver_by:
        with_by = None
        try:
            with_by = (datetime.fromisoformat(deliver_by) - datetime.now(timezone.utc)).total_seconds()
        except ValueError:
            pass
        if with_by is not None and makespan > with_by:
            warnings.append(f"estimated {round(makespan / 60)} min but deliver_by is in {max(0, round(with_by / 60))} min")
    if any("expected_seconds" in e for e in est.values()):
        warnings.append(f"the estimate counts on rework (first-pass odds per move in per_move): {round(makespan / 60)} min expected vs "
                        f"{round(optimistic / 60)} min if everything worked the first time")
    return {"per_move": est, "sequential_seconds": round(total), "critical_path_seconds": round(critical),
            "estimated_seconds": round(makespan), "optimistic_seconds": round(optimistic), "parallel_assumed": parallel, "warnings": warnings,
            "tokens": "not forecast: no per-job token record exists for every CLI"}


def scoped_estimate(estimate, pool):
    """Forecast inside the caller's pool. No forecast grants an assignment."""
    if not pool:
        return estimate

    def bounded(move):
        options = [estimate(dict(move, agent_hint=a)) for a in pool]
        eligible = [e for e in options if e.get("agent") in pool
                    and e.get("budget_state") not in ("exhausted", "red")]
        if not eligible:
            return dict(agent=None, model="", seconds=DEFAULT_SECONDS, basis="default",
                        budget_state="exhausted", pool=pool)
        return dict(max(eligible, key=lambda e: e.get("expected_seconds", e["seconds"])),
                    pool=pool, advisory_only=True)
    return bounded


def create_plan(root: Path, req: dict[str, Any], submit: Callable[[Path, dict[str, Any]], str], goal_error: type[Exception]) -> dict[str, Any]:
    if len(str(req.get("goal") or "").strip()) < 20:
        raise goal_error("GOAL_REQUIRED")
    import pipeline
    import ticket_gate
    ticket_gate.check(req.get("ticket"), req.get("goal"))
    if ticket_gate.required() and not req.get("ticket"):
        req = {**req, "ticket": ticket_gate.find(None, req.get("goal"))}
    brief = pipeline._brief(req)                                         # same owner brief as an order
    pid = "pl-" + uuid.uuid4().hex[:12]
    where = ("REPOSITORY: " + str(req["repo"]) + " (moves may produce a branch)") if req.get("repo") else (
        "REPOSITORY: none. Every move produces text: its result is the answer in the job's report. Use produces=text everywhere.")
    planner = {"agent": req.get("planner_agent") or "auto", "kind": "reasoning", "role": "plan", "mode": "audit", "allow_edits": False,
               "prompt": brief + where + "\n\n" + PLANNER_INSTRUCTIONS, "client": req.get("client") or "PLAN", "ticket": req.get("ticket"),
               "decision_id": req.get("decision_id"), "max_seconds": 900, "max_turns": 6, "order_id": pid, "step_id": "planner",
               "urgency": req.get("urgency"), "deliver_by": req.get("deliver_by")}
    if req.get("repo"):
        planner.update(repo=req["repo"], ref=req.get("ref"))
    for k in ("swarm_pool","swarm_brief"):
        if req.get(k):
            planner[k]=req[k]
    planner = {k: v for k, v in planner.items() if v is not None}
    job = submit(root, planner)
    planner_spec_path = root / "jobs" / job / "spec.json"
    planner_spec = json.loads(planner_spec_path.read_text(encoding="utf-8")) if planner_spec_path.is_file() else {}
    criteria = normalize_acceptance_criteria(req.get("acceptance_criteria"))
    if not planner_spec and req.get("repo"):
        import swarm_native
        preview=swarm_native.board_for(root,job).root/"request.json"
        if preview.is_file():
            planner_spec=json.loads(preview.read_text(encoding="utf8"))["swarm_call"]
    rec = {"schema": "AIYE_PLAN_v0.1", "plan_id": pid, "state": "PLANNING", "created_at": _utc(), "planner_job": job,
           "goal": req["goal"], "references": req.get("references") or [], "scenarios": req.get("scenarios") or [],
           "acceptance_criteria": criteria,
           "repo": req.get("repo") or None, "ref": req.get("ref"), "base_sha": planner_spec.get("base_sha"),
           "ticket": req.get("ticket"), "client": req.get("client") or "PLAN",
           "urgency": req.get("urgency") or "now", "deliver_by": req.get("deliver_by"), "decision_id": req.get("decision_id"),
           "moves": [], "forecast": None, "errors": [], "jobs": {}}
    for k in ("swarm_pool", "swarm_brief"):
        if req.get(k):
            rec[k] = req[k]
    _save(root, rec)
    return rec


def ingest(root: Path, plan_id: str, job_state: Callable[[str], str], job_answer: Callable[[str], str],
           estimate: Callable[[dict[str, Any]], dict[str, Any]], parallel: int) -> dict[str, Any]:
    rec = _load(root, plan_id)
    if rec["state"] != "PLANNING":
        return rec
    state = job_state(rec["planner_job"])
    if state == "?" and _age_seconds(rec.get("created_at")) > MISSING_PLANNER_GRACE_SECONDS:
        # no job folder and no status.json long after creation (6 of 31 plans, 2026-11-24): it will never appear; do not wait forever
        state = "MISSING"
    if state in ("QUEUED", "RUNNING", "?"):
        return rec
    if state != "SUCCEEDED":
        rec.update(state="PLAN_INVALID", errors=[f"the planner job ended {state}"])
    else:
        obj = extract_plan_json(job_answer(rec["planner_job"]))
        if obj is None:
            rec.update(state="PLAN_INVALID", errors=["the planner answered without a JSON plan (a block with a `moves` list)"])
        else:
            moves, errors = validate_moves(obj, bool(rec["repo"]))
            if errors:
                rec.update(state="PLAN_INVALID", errors=errors, moves=moves)
            else:
                rec.update(state="PROPOSED", moves=moves, notes=str(obj.get("notes") or "")[:1000], errors=[],
                           forecast=forecast(moves, scoped_estimate(estimate, rec.get("swarm_pool")), parallel, rec["urgency"], rec.get("deliver_by")))
    rec["updated_at"] = _utc()
    _save(root, rec)
    return rec


MISSING_PLANNER_GRACE_SECONDS = 600


def _age_seconds(created_at: Any) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(str(created_at))).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def sweep(root: Path, refresh: Callable[[str], dict[str, Any]]) -> list[str]:
    """Ingest every plan still PLANNING (owner 2026-11-24: 15 of 31 plans sat in PLANNING for good because ingest ran only when a caller asked
    for plan_status; 6 planner jobs had SUCCEEDED, 3 had FAILED). Returns the ids whose state changed. One bad plan never stops the sweep."""
    changed: list[str] = []
    for p in sorted(_dir(root).glob("pl-*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            if rec.get("state") != "PLANNING":
                continue
            if refresh(rec["plan_id"]).get("state") != "PLANNING":
                changed.append(rec["plan_id"])
        except Exception:  # noqa: BLE001 - see docstring
            continue
    return changed


def pending_follow_ups(root: Path) -> list[str]:
    """Plans made from an order that still need the hub's step (see follow_up)."""
    out = []
    for p in sorted(_dir(root).glob("pl-*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if rec.get("auto_accept") and (rec.get("state") == "PROPOSED" or
                                       (rec.get("state") == "PLAN_INVALID" and rec.get("fallback_order") and not rec.get("fallback_order_id"))):
            out.append(rec["plan_id"])
    return out


def follow_up(root: Path, plan_id: str, submit: Callable[[Path, dict[str, Any]], str],
              reorder: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """A plan the hub made FROM an order (pipeline._divert_order_to_plan sets auto_accept = order id) must end in work
    (owner 2026-12-09; before, 29 of 42 plans sat PROPOSED and 3 of 5 diverted orders died with their planner):
    PROPOSED -> the hub accepts it; PLAN_INVALID -> the original order goes once to one ordinary author (no re-split).
    Plans a caller asked for directly still wait for the owner's accept."""
    rec = _load(root, plan_id)
    order_id = rec.get("auto_accept")
    if not order_id:
        return rec
    if rec["state"] == "PROPOSED":
        return accept(root, plan_id, submit, f"hub: order {order_id} was already ordered by its caller")
    if rec["state"] == "PLAN_INVALID" and rec.get("fallback_order") and not rec.get("fallback_order_id"):
        order = {**rec["fallback_order"], "auto_plan_if_oversized": False, "idempotency_key": f"plan-fallback:{order_id}"}
        new = reorder(order)
        rec.update(fallback_order_id=new.get("order_id"), updated_at=_utc())
        _save(root, rec)
        order_path = root / "orders" / f"{order_id}.json"
        try:
            old = json.loads(order_path.read_text(encoding="utf-8"))
            old.update(fallback_order_id=new.get("order_id"),
                       note=f"planner failed ({'; '.join(rec.get('errors') or [])[:200]}); the order went to one author as {new.get('order_id')}")
            order_path.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError):
            pass
    return rec


def accept(root: Path, plan_id: str, submit: Callable[[Path, dict[str, Any]], str], decided_by: str) -> dict[str, Any]:
    """The owner's ONE decision: turn the moves into a chain of ordinary hub jobs."""
    rec = _load(root, plan_id)
    if rec["state"] != "PROPOSED":
        raise PlanError(f"plan is {rec['state']}, only a PROPOSED plan can be accepted")
    import hub_plan_loop
    import pipeline
    brief = pipeline._brief(rec)
    repo, jobs = rec["repo"], {}
    by_id = {m["id"]: m for m in rec["moves"]}
    last_branch: str | None = None
    reviews = [m["id"] for m in rec["moves"] if m["role"] == "review"]
    final_review_id = reviews[-1] if reviews else None
    criteria = normalize_acceptance_criteria(rec.get("acceptance_criteria"))
    use_assembly = bool(assembly_review_enabled() and criteria and final_review_id)
    repair_on = hub_plan_loop.enabled()
    for m in rec["moves"]:
        deps = [jobs[d] for d in m["depends_on"]]
        spec: dict[str, Any] = {
            "agent": ("auto" if (root/"swarm-live.enabled").is_file() and not (root/"swarm-v2.off").exists()
                      else m.get("agent_hint") or "auto"), "kind": "code" if m["produces"] == "branch" else ("code-review" if m["role"] == "review" else "reasoning"),
            "role": m["role"], "prompt": brief + m["prompt"], "client": rec["client"], "ticket": rec["ticket"],
            "decision_id": rec["decision_id"], "order_id": plan_id, "step_id": m["id"], "purpose": m["title"][:200],
            "urgency": rec["urgency"], "deliver_by": rec["deliver_by"], "max_seconds": 900, "max_turns": 100,
        }
        for k in ("swarm_pool", "swarm_brief"):
            if rec.get(k):
                spec[k] = rec[k]
        if deps:
            spec.update(after=deps[0], also_after=deps[1:], context_from_after=True)
        if m["produces"] == "branch":
            spec.update(repo=repo, mode="code", allow_edits=True, ref="@after" if last_branch else rec.get("base_sha") or rec["ref"],
                        run_tests=True)
            if last_branch:
                spec["after"] = last_branch if last_branch in deps else (deps[0] if deps else last_branch)
                spec["also_after"] = [d for d in deps if d != spec["after"]]
                if last_branch not in deps and last_branch != spec["after"]:
                    spec["also_after"].append(last_branch)
        else:
            spec.update(mode="audit", allow_edits=False)
            if repo:
                spec.update(repo=repo, ref="@after" if (deps and _is_branch(by_id, m, jobs, deps)) else rec.get("base_sha") or rec["ref"])
        if m["role"] == "review":
            if use_assembly and m["id"] == final_review_id:
                spec["prompt"] += "\n\n" + assembly_review_suffix(criteria)
            else:
                spec["prompt"] += "\n\n" + VERDICT_SUFFIX
        spec = {k: v for k, v in spec.items() if v is not None}
        if m.get("expected_outputs"):
            spec["expected_outputs"] = m["expected_outputs"]
        if m["role"] == "review" and repo and "after" in spec:
            spec["needs_tests_pass"] = True
        if repo and repair_on:
            # One absolute budget for the original attempt and all continuations.
            spec["loop_deadline_at"] = datetime.now(timezone.utc).timestamp() + hub_plan_loop.MAX_TOTAL_SECONDS
        jobs[m["id"]] = submit(root, spec)
        if m["produces"] == "branch":
            last_branch = jobs[m["id"]]
    rec.update(state="ACCEPTED", accepted_at=_utc(), accepted_by=decided_by[:80], jobs=jobs)
    _save(root, rec)
    return rec


def _is_branch(by_id: dict[str, dict[str, Any]], move: dict[str, Any], jobs: dict[str, str], deps: list[str]) -> bool:
    """A repo-bound analysis move reads the committed branch only when its first dependency is a branch move."""
    first = next((k for k, v in jobs.items() if v == deps[0]), None)
    return bool(first and by_id[first]["produces"] == "branch")


def _refresh_assembly(root: Path, rec: dict[str, Any], review_job_id: str) -> dict[str, Any] | None:
    """Parse CRITERION lines from the final review job, store them, return assembly summary (or None when inactive)."""
    import verdicts
    if not assembly_review_enabled():
        return _load_assembly(root, rec["plan_id"])
    criteria = normalize_acceptance_criteria(rec.get("acceptance_criteria"))
    if not criteria:
        return _load_assembly(root, rec["plan_id"])
    try:
        text = (root / "jobs" / review_job_id / "stdout.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    parsed = verdicts.parse_assembly_criteria(text)
    assembly = verdicts.assembly_counts([c["id"] for c in criteria], parsed)
    assembly["job_id"] = review_job_id
    _store_assembly(root, rec["plan_id"], assembly)
    return assembly


def _review_verdict(root: Path, rec: dict[str, Any], steps: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Jobs that exit 0 do not make a green plan (2026-10-13 trial: every move stopped for a missing file and the plan still looked ready).
    The last review move must end with REVIEW_VERDICT: PASS|FAIL, which the hub reads from its answer.
    Any CRITERION FAIL forces REVIEW_FAILED even when REVIEW_VERDICT is PASS (assembly review).
    Declared criteria with no CRITERION line stay MISSING and force REVIEW_NOT_STRUCTURED."""
    import pipeline                                    # one reading of a verdict for plans and orders (line-anchored, see pipeline.FINAL_VERDICT_RE)
    reviews = [m["id"] for m in rec["moves"] if m["role"] == "review"]
    if not reviews:
        return "READY_FOR_HUMAN_ACCEPTANCE", None
    job_id = steps[reviews[-1]]["job_id"]              # steps carry the effective (retried) job
    found = pipeline.review_verdict_of(root, job_id)
    assembly = _refresh_assembly(root, rec, job_id)
    if assembly_review_enabled() and assembly:
        if int(assembly.get("fail") or 0) > 0:
            return "REVIEW_FAILED", assembly
        criteria = assembly.get("criteria") or {}
        missing = len(criteria) - int(assembly.get("pass") or 0) - int(assembly.get("fail") or 0)
        if missing > 0:
            return "REVIEW_NOT_STRUCTURED", assembly
    verdict = {"PASS": "READY_FOR_HUMAN_ACCEPTANCE", "FAIL": "REVIEW_FAILED"}.get(found or "", "REVIEW_NOT_STRUCTURED")
    return verdict, assembly


def status(root: Path, plan_id: str, read_json: Callable[[Path], Any]) -> dict[str, Any]:
    import pipeline
    rec = _load(root, plan_id)
    steps, terminal = {}, bool(rec["jobs"])
    for mid, jid in rec["jobs"].items():
        view = pipeline.step_view(root, jid, read_json)     # the retried job that finally carries the move, not its first attempt
        terminal &= view["state"] in pipeline.TERMINAL_STATES
        steps[mid] = {**{k: view[k] for k in ("job_id", "state", "evidence", "tests", "report", "attempts")},
                      "agent": (read_json(root / "jobs" / view["job_id"] / "spec.json") or {}).get("agent"),
                      **({"first_job": view["first_job"]} if "first_job" in view else {})}
    verdict = rec["state"]
    assembly: dict[str, Any] | None = _load_assembly(root, plan_id)
    if rec["state"] == "ACCEPTED":
        failed = [m for m, s in steps.items() if s["state"] in ("FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED")]
        if not terminal:
            verdict = "RUNNING"
        elif failed:
            verdict = "DONE_WITH_PROBLEMS"
        else:
            verdict, assembly = _review_verdict(root, rec, steps)
        loop_path = root / "state" / "plan_loops" / (plan_id + ".json")
        loop_blocked = (root / "state" / "plan_loops" / (plan_id + ".blocked.json")).exists()
        if loop_blocked:
            verdict = "DONE_WITH_PROBLEMS"
        if loop_path.is_file() and not loop_blocked:
            try:
                loop_rows = (json.loads(loop_path.read_text(encoding="utf-8")).get("moves") or {}).values()
                loop_verdicts = [row.get("verdict") for row in loop_rows]
                if any(v in ("SATURATED", "BLOCKED", "NEEDS_OWNER") for v in loop_verdicts):
                    verdict = "DONE_WITH_PROBLEMS"
                elif any(v != "PASS" for v in loop_verdicts):
                    verdict = "RUNNING"
            except (OSError, ValueError, TypeError):
                verdict = "DONE_WITH_PROBLEMS"  # corrupt repair evidence cannot become ready
    out: dict[str, Any] = {
        "plan_id": plan_id, "verdict": verdict, "state": rec["state"], "goal": rec["goal"], "errors": rec["errors"],
        "moves": [{k: m[k] for k in ("id", "title", "role", "depends_on", "produces")} for m in rec["moves"]],
        "forecast": rec["forecast"], "notes": rec.get("notes"), "steps": steps, "planner_job": rec["planner_job"],
        "next": {"PLANNING": "wait: the planner job is running; ask again",
                 "PROPOSED": "show the moves and the forecast to the owner; on his yes call accept (one decision)",
                 "PLAN_INVALID": "fix the cause (see errors) and create a new plan; nothing was started"}.get(rec["state"], "")
        if rec["state"] != "ACCEPTED" else {"REVIEW_FAILED": "the final reviewer says FAIL: read its report (steps.<id>.report), do not hand this result on",
                                            "REVIEW_NOT_STRUCTURED": "the final reviewer gave no REVIEW_VERDICT line: read its report yourself",
                                            "DONE_WITH_PROBLEMS": "some moves failed or were cancelled: see steps",
                                            "READY_FOR_HUMAN_ACCEPTANCE": "tests (if any) were run by the hub and the reviewer said PASS; still not acceptance - the owner decides"}.get(verdict, "")}
    if assembly is not None:
        out["assembly"] = {"pass": int(assembly.get("pass") or 0), "fail": int(assembly.get("fail") or 0),
                           "criteria": assembly.get("criteria") or {}}
    return out
