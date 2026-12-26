"""Bounded repair for accepted repository-backed plans. All executable work is an ordinary hub job.

On by default for ACCEPTED plans with a repo and at least one failed move.
Kill switch: AIYE_PLAN_SELF_REPAIR=off (the old plan_self_repair.enabled file is not required).

The plan's original job remains the evidence anchor. Its continuation chain is the
single dependency lineage, including the mandatory independent review. A durable
intent is saved before submit; job specs carry its key for crash reconciliation.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pickle
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pipeline

SCHEMA = "AIYE_PLAN_REPAIR_v2"
MAX_ROUNDS = 3
MAX_TOTAL_SECONDS = 48 * 3600  # owner 2026-12-09: 2700 s cut every move of an accepted chain 45 min after accept (executor clips max_seconds to loop_deadline_at)
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", "INTERRUPTED"}
STOP = {"SATURATED", "BLOCKED", "NEEDS_OWNER"}
SHA = re.compile(r"[0-9a-f]{40,64}\Z")
_lock = threading.RLock()
# Plan and repair-state files already parsed: {root: {path: (mtime_ns, size, value)}}. tick() runs twice a second in the supervisor's main
# loop and used to parse every plan each time (2026-12-24). Values are shared: read-only, copy before changing.
_PARSED: dict[str, dict[str, tuple[int, int, dict[str, Any]]]] = {}


def enabled() -> bool:
    """Plan self-repair is on unless AIYE_PLAN_SELF_REPAIR=off."""
    return os.environ.get("AIYE_PLAN_SELF_REPAIR", "").strip().lower() != "off"


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return value
    except FileNotFoundError:
        pass
    return {}


def _read_cached(path: Path, known: dict[str, tuple], fresh: dict[str, tuple]) -> dict[str, Any]:
    """_read, but parsed again only when mtime or size changed. Same exceptions; a failed read is not remembered."""
    key = str(path)
    try:
        st = os.stat(key)                  # before the read: a write in between shows up on the next pass
    except FileNotFoundError:
        return {}
    hit = known.get(key)
    if hit is None or hit[:2] != (st.st_mtime_ns, st.st_size):
        hit = (st.st_mtime_ns, st.st_size, _read(path))
    fresh[key] = hit
    return hit[2]


def _settled(plan: dict[str, Any], state: dict[str, Any]) -> bool:
    """Every started move already has a final repair verdict: a pass over this plan would change nothing."""
    if state.get("schema") != SCHEMA:
        return False
    jobs, items = plan.get("jobs", {}), state.get("moves") or {}
    return all((items.get(move["id"]) or {}).get("verdict") in STOP | {"PASS"}
               for move in plan.get("moves") or [] if jobs.get(move["id"]))


def _save(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def _plan_lock(root: Path, plan_id: str):
    """Coordinate a finishing worker and a supervisor, including during handover."""
    path = root / "state" / "plan_loops" / (plan_id + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock, path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _job(root: Path, jid: str, read: Callable[[Path], Any]) -> tuple[dict, dict, dict]:
    folder = root / "jobs" / jid
    return tuple((read(folder / name) or {}) for name in ("spec.json", "status.json", "receipt.json"))


def _sha(repo: str, ref: str) -> str | None:
    if not repo or not ref or ref == "@after":
        return None
    p = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", ref + "^{commit}"],
                       capture_output=True, text=True, timeout=15)
    value = p.stdout.strip().lower()
    return value if p.returncode == 0 and SHA.fullmatch(value) else None


def _artifact_sha(root: Path, jid: str, read: Callable[[Path], Any]) -> str | None:
    spec, status, receipt = _job(root, jid, read)
    value = str(receipt.get("git_head") or "").lower()
    evidence = receipt.get("git_evidence") or {}
    if status.get("state") != "SUCCEEDED" or not SHA.fullmatch(value):
        return None
    if spec.get("mode") == "code" and (not evidence.get("committed_delta") or evidence.get("working_tree_dirty")):
        return None
    return value


def _base_tests_sha(root: Path, spec: dict, read: Callable[[Path], Any]) -> str | None:
    repo = spec.get("repo")
    for field in ("tests_ref", "ref_sha"):
        value = _sha(repo, str(spec.get(field) or ""))
        if value:
            return value
    if spec.get("job_id"):
        receipt = _job(root, spec["job_id"], read)[2]
        started = (receipt.get("git_evidence") or {}).get("git_head_at_start")
        if started and SHA.fullmatch(str(started)) and _sha(repo, started) == started:
            return started
    ref = spec.get("ref")
    if ref and ref != "@after":
        return _sha(repo, ref)
    parent = spec.get("after")
    if parent:
        p, _, _ = _job(root, parent, read)
        return _base_tests_sha(root, p, read)
    return None


def _failure(root: Path, jid: str, read: Callable[[Path], Any]) -> str | None:
    spec, status, receipt = _job(root, jid, read)
    state = status.get("state")
    if state not in TERMINAL:
        return None
    if spec.get("sensitive"):
        return "needs_owner"
    diag = (receipt.get("diagnosis") or {}).get("class") or receipt.get("error_class")
    if diag in {"needs_approval", "workspace_trust", "auth", "safety_denial", "sandbox_block", "preflight"}:
        return "needs_owner"
    if diag in {"limit", "model_decline"}:
        return "provider_blocked"
    if state != "SUCCEEDED":
        return "no_code_deliverable" if diag == "no_code_deliverable" else "agent_failed"
    if receipt.get("quality") in {"NO_CODE_DELIVERABLE", "SUSPECT_EMPTY"}:
        return "no_code_deliverable"
    if spec.get("role") == "review":
        return None if pipeline.review_verdict_of(root, jid) == "PASS" else "review_failed"
    if spec.get("mode") == "code" and spec.get("run_tests"):
        tests = receipt.get("tests") or {}
        return None if tests.get("verdict") == "PASS" and tests.get("verified_by_hub") else "tests_failed"
    return None


def _signature(root: Path, jid: str, kind: str, read: Callable[[Path], Any]) -> str:
    spec, status, receipt = _job(root, jid, read)
    tests = receipt.get("tests") or {}
    try:
        output = (root / "jobs" / jid / "stdout.log").read_text(encoding="utf-8", errors="replace")[-3000:]
    except OSError:
        output = ""
    evidence = {"kind": kind, "source": jid, "branch": receipt.get("git_branch"), "sha": receipt.get("git_head"),
                "tree": (receipt.get("git_evidence") or {}).get("git_head_at_end"),
                "tests": tests.get("commands"), "test_source": tests.get("source"),
                "error": status.get("reason") or receipt.get("reason"), "output": output,
                "verdict": pipeline.review_verdict_of(root, jid) if spec.get("role") == "review" else tests.get("verdict")}
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()


def _progress_signature(root: Path, jid: str, kind: str, read: Callable[[Path], Any]) -> str:
    """Compare the failure itself across rounds; SHA and job ID remain in _signature provenance."""
    spec, status, receipt = _job(root, jid, read)
    tests = receipt.get("tests") or {}
    detail = [(c.get("name"), c.get("exit"), c.get("output_tail")) for c in tests.get("commands") or []]
    if kind == "review_failed":
        try:
            detail = (root / "jobs" / jid / "stdout.log").read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            detail = ""
    return hashlib.sha256(json.dumps([kind, detail, status.get("reason") if status.get("state") != "SUCCEEDED" else None],
                                     sort_keys=True, default=str).encode()).hexdigest()


def _same_tests(original: dict, repaired: dict) -> bool:
    a, b = original.get("tests") or {}, repaired.get("tests") or {}
    if (b.get("verdict") != "PASS" or b.get("verified_by_hub") is not True or b.get("refused")
            or b.get("tested_head") != repaired.get("git_head") or b.get("tested_dirty") is not False):
        return False
    if not a.get("commands"):
        return bool(b.get("commands"))
    shape = lambda tests: [(c.get("name"), c.get("argv")) for c in tests.get("commands") or []]
    return a.get("source") == b.get("source") and shape(a) == shape(b)


def _find(root: Path, key: str, read: Callable[[Path], Any]) -> str | None:
    for folder in (root / "jobs").glob("jx-*"):
        if (read(folder / "spec.json") or {}).get("loop_key") == key:
            return folder.name
    return None


def _link(root: Path, from_job: str, to_job: str, read: Callable[[Path], Any], write: Callable[[Path, Any], None]) -> None:
    path = root / "jobs" / from_job / "continuation.json"
    existing = read(path) or {}
    if existing.get("retry_job") not in (None, to_job):
        raise ValueError("continuation belongs to another retry")
    write(path, {**existing, "settled": True, "retry_job": to_job, "repair_pending": False,
                 "repair_source": from_job, "repair_at": datetime.now(timezone.utc).isoformat()})


def _hold(root: Path, jid: str, read: Callable[[Path], Any], write: Callable[[Path, Any], None]) -> None:
    path = root / "jobs" / jid / "continuation.json"
    existing = read(path) or {}
    if existing.get("retry_job"):
        raise ValueError("an existing retry owns this lineage")
    write(path, {**existing, "settled": True, "repair_pending": True})


def _stop(root: Path, state: dict, move: str, reason: str, read, write) -> None:
    item = state["moves"][move]
    item["verdict"] = reason
    item["reason"] = reason
    tail = item.get("tail") or item.get("source")
    if tail:
        path = root / "jobs" / tail / "continuation.json"
        continuation = read(path) or {}
        if continuation.get("repair_pending") and not continuation.get("retry_job"):
            write(path, {**continuation, "repair_pending": False, "repair_stop": reason})


def _spec_for_fix(root: Path, plan: dict, move: dict, item: dict, read) -> dict:
    source_spec, _, source_receipt = _job(root, item["source"], read)
    policy_spec = source_spec
    if move.get("role") == "review":
        preceding = []
        for prior in plan.get("moves") or []:
            if prior["id"] == move["id"]:
                break
            if prior.get("produces") == "branch":
                preceding.append(prior)
        if not preceding:
            raise ValueError("review has no owner-approved code move")
        prior_jid = plan.get("jobs", {}).get(preceding[-1]["id"])
        if not prior_jid:
            raise ValueError("review lacks a code source")
        policy_spec = _job(root, pipeline.effective_job(root, prior_jid, read)[0], read)[0]
    repo = policy_spec.get("repo") or plan.get("repo")
    claimed_head = source_receipt.get("git_head")
    if claimed_head and not SHA.fullmatch(str(claimed_head)):
        raise ValueError("source receipt has an invalid SHA")
    if not repo or not policy_spec.get("allow_edits"):
        raise ValueError("no owner-approved code scope")
    base = item.get("base_sha")
    if not base and item.get("tail"):
        base = _artifact_sha(root, item["tail"], read)
    if not base:
        base = _artifact_sha(root, item["source"], read)
    if not base:
        for prior in reversed(plan.get("moves") or []):
            if prior["id"] == move["id"]:
                continue
            if prior.get("produces") == "branch" and plan.get("jobs", {}).get(prior["id"]):
                base = _artifact_sha(root, pipeline.effective_job(root, plan["jobs"][prior["id"]], read)[0], read)
                if base:
                    break
    base = base or _sha(repo, plan.get("ref") or "HEAD")
    tests_sha = item.get("tests_sha") or _base_tests_sha(root, policy_spec, read)
    if not base or not tests_sha:
        raise ValueError("missing exact code or test-declaration SHA")
    item["base_sha"], item["tests_sha"] = base, tests_sha
    parents = []
    for dep in [source_spec.get("after"), *(source_spec.get("also_after") or [])]:
        if not dep or dep == item["source"]:
            continue
        effective, _ = pipeline.effective_job(root, dep, read)
        _, st, _ = _job(root, effective, read)
        if st.get("state") != "SUCCEEDED" or _failure(root, effective, read):
            raise ValueError("mandatory parent has no verified success")
        parents.append(dep)
    prompt = ("Fix this accepted plan move within its original scope. Do not weaken tests or bypass permission gates.\n"
              f"Failure class: {item['failure']}; source job: {item['source']}; round: {item['round']}.\n"
              f"Source receipt: {root / 'jobs' / item['source'] / 'receipt.json'}\n"
              f"Source output: {root / 'jobs' / item['source'] / 'stdout.log'}\n"
              f"Exact starting SHA: {base}; test declaration SHA: {tests_sha}.\n"
              f"Goal: {plan.get('goal', '')}\nMove: {move.get('prompt', '')}\n")
    if item["failure"] == "review_failed":
        reviewer = item.get("last_failed_job")
        if not reviewer:
            raise ValueError("missing last reviewer feedback")
        feedback_path = root / "jobs" / reviewer / "stdout.log"
        feedback = feedback_path.read_text(encoding="utf-8", errors="replace")[-12000:]
        if not feedback.strip():
            raise ValueError("last reviewer supplied no findings")
        prompt += (f"Last failed reviewer: {reviewer}; feedback: {feedback_path}\n"
                   f"Review findings (verbatim, bounded):\n{feedback}\n"
                   "Fix every reviewer FAIL finding, then let an independent reviewer inspect the result.\n")
    fields = ("agent", "model", "model_tier", "agent_locked", "sensitive", "avoid", "acceptance_criteria",
              "expected_outputs", "effort", "required_artifacts", "required_sections",
              "project_target", "authority_pointer", "actor_mount", "require_actor_mount", "goal_doc", "goal_refs",
              "drive_tools", "tools", "allow_missing_sources", "outcome", "ticket", "decision_id", "client", "urgency", "deliver_by", "max_turns", "max_seconds")
    spec = {k: policy_spec[k] for k in fields if policy_spec.get(k) is not None}
    # A repair may inherit a historical author model; resolve its coding ceiling
    # from the same data as intake before handing the job back to submit().
    models = json.loads(Path(__file__).with_name("models.json").read_text(encoding="utf-8"))
    agent = spec.get("agent")
    ceiling = models["coding_ceiling"].get(agent, {})
    if ceiling and spec.get("model") not in ceiling["models"]:
        spec["model_tier"] = ceiling["tier"]
        spec["model"] = models["tiers"][agent][ceiling["tier"]]
    spec.update(kind="code", role="fix", mode="code", allow_edits=True, repo=repo, ref=base,
                agent_locked=True,
                run_tests=True, tests_ref=tests_sha, fix_for=item["source"],
                fix_cycles_left=0, prompt=prompt, purpose=f"Plan repair {move['id']} round {item['round']}",
                order_id=plan["plan_id"], step_id=move["id"], loop_key=item["code_key"],
                loop_source=item["source"])
    if parents:
        spec.update(after=parents[0], also_after=parents[1:], context_from_after=True)
    return spec


def _spec_for_review(root: Path, plan: dict, move: dict, item: dict, read) -> dict:
    code = item["code_job"]
    fix_spec, _, fix_receipt = _job(root, code, read)
    sha = _artifact_sha(root, code, read)
    if not sha:
        raise ValueError("fix lacks a clean committed SHA")
    reviews = [m for m in plan.get("moves") or [] if m.get("role") == "review"]
    review_id = plan.get("jobs", {}).get(reviews[-1]["id"]) if reviews else None
    original = _job(root, review_id, read)[0] if review_id else {}
    fields = ("model", "model_tier", "agent_locked", "sensitive", "acceptance_criteria", "expected_outputs", "effort", "required_artifacts", "required_sections", "project_target",
              "authority_pointer", "actor_mount", "require_actor_mount", "goal_doc", "goal_refs", "outcome",
              "ticket", "decision_id", "client", "urgency", "deliver_by", "max_turns", "max_seconds")
    spec = {k: original[k] for k in fields if original.get(k) is not None}
    agent = original.get("agent") or "auto"
    author = fix_spec.get("agent")
    if agent == author:
        if original.get("agent_locked"):
            raise ValueError("independent reviewer unavailable under owner lock")
        agent = "auto"
        spec.pop("model", None)
    spec["avoid"] = sorted(set(original.get("avoid") or []) | ({author} if author else set()))
    spec.update(agent=agent, kind="code-review", role="review", mode="audit", allow_edits=False,
                repo=plan["repo"], ref=sha, after=code, loop_review_of=code, needs_tests_pass=True,
                prompt=(f"Independently review exact commit {sha} against the accepted goal and the prior failure. "
                        "Read the source and tests. Include DIFF_FINDING: path:line: exact added source line | analysis of its effect. "
                        "End with exactly one verdict line: REVIEW_VERDICT: PASS or REVIEW_VERDICT: FAIL.\n"
                        f"Goal: {plan.get('goal', '')}\nMove: {move.get('prompt', '')}\n"
                        f"Failure evidence: {root / 'jobs' / item['source'] / 'receipt.json'}\n"),
                purpose=f"Independent review of repair {move['id']}", order_id=plan["plan_id"],
                step_id=move["id"], loop_key=item["review_key"], loop_source=item["source"])
    item["result_sha"] = sha
    return spec


def _submit_once(root: Path, item: dict, stage: str, spec: dict, submit, read, write, state_path: Path, state: dict) -> str:
    key = item[stage + "_key"]
    _save(state_path, state)  # intent before the queue mutation
    jid = item.get(stage + "_job") or _find(root, key, read)
    if not jid:
        if not _quota_available(spec):
            raise ValueError("quota budget exhausted")
        remaining = _remaining(item)
        if remaining < 20:
            raise ValueError("plan repair wall-clock budget exhausted")
        spec["max_seconds"] = max(20, min(int(spec.get("max_seconds") or 900), int(remaining)))
        if item.get("loop_deadline_at"):
            spec["loop_deadline_at"] = item["loop_deadline_at"]
        elif item.get("budget_started_at"):
            spec["loop_deadline_at"] = (datetime.fromisoformat(item["budget_started_at"]).timestamp()
                                        + MAX_TOTAL_SECONDS)
        jid = submit(root, spec)
        if stage == "review":
            chosen = _job(root, jid, read)[0].get("agent")
            author = _job(root, item["code_job"], read)[0].get("agent")
            if not chosen or chosen == "auto" or chosen == author:
                import executor
                executor.set_status(root, jid, "CANCELLED", reason="independent reviewer unavailable after routing")
                raise ValueError("independent reviewer unavailable after routing")
    item[stage + "_job"] = jid
    _save(state_path, state)
    return jid


def _quota_available(spec: dict) -> bool:
    """An explicit pinned provider must still fit the current local subscription budget."""
    import executor
    agent = str(spec.get("agent") or "auto")
    if agent == "auto":
        return True  # executor.route chooses from budget-eligible providers
    try:
        return executor.budget.assess(executor.budget_key_of(agent, str(spec.get("model") or ""))).state not in {"red", "exhausted"}
    except Exception as exc:
        raise RuntimeError(f"budget assessment failed: {type(exc).__name__}: {exc}") from exc


def _account(item: dict, jid: str, receipt: dict) -> None:
    if jid in item.setdefault("accounted", []):
        return
    try:
        elapsed = (datetime.fromisoformat(receipt["ended_at"]) - datetime.fromisoformat(receipt["started_at"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        elapsed = 0
    item["used_seconds"] += max(0, elapsed)
    item["accounted"].append(jid)


def _remaining(item: dict) -> float:
    if item.get("loop_deadline_at"):
        return float(item["loop_deadline_at"]) - datetime.now(timezone.utc).timestamp()
    started = item.get("budget_started_at")
    if started:
        try:
            return MAX_TOTAL_SECONDS - (datetime.now(timezone.utc) - datetime.fromisoformat(started)).total_seconds()
        except ValueError:
            return 0
    return MAX_TOTAL_SECONDS - item["used_seconds"]


def _lineage_started(root: Path, jid: str, read) -> str | None:
    """The budget starts with the first attempt, including technical retries."""
    seen = set()
    started = []
    while jid and jid not in seen:
        seen.add(jid)
        spec, status, receipt = _job(root, jid, read)
        timestamp = receipt.get("started_at") or status.get("started_at")
        if timestamp:
            started.append(timestamp)
        jid = spec.get("retry_of")
    return min(started) if started else None


def _terminal_ready(root: Path, jid: str, read, write) -> bool:
    """Recover a worker that died after status/receipt but before continuation."""
    _, status, receipt = _job(root, jid, read)
    if status.get("state") not in TERMINAL:
        return False
    path = root / "jobs" / jid / "continuation.json"
    continuation = read(path) or {}
    if continuation.get("settled"):
        return True
    if _finisher_alive(status):
        return False  # finishing worker still owns the terminal handover
    if not receipt:
        return False
    retry = next((folder.name for folder in (root / "jobs").glob("jx-*")
                  if (read(folder / "spec.json") or {}).get("retry_of") == jid), None)
    write(path, {**continuation, "settled": True, "retry_job": retry,
                 "recovered_after_terminal": True})
    return True


def _finisher_alive(status: dict) -> bool:
    # A supervisor hosts many workers. Its PID survives an individual worker's
    # exception; the persisted crash marker releases terminal recovery even
    # when a successor supervisor is watching the old, still-live process.
    if status.get("worker_crashed"):
        return False
    if not status.get("supervisor_pid"):
        return False
    import executor
    return executor.pid_alive(status["supervisor_pid"])


def _resume_cancelled(root: Path, source: str, read) -> None:
    import executor
    frontier = {source}
    seen = {source}
    while frontier:
        next_frontier = set()
        for folder in (root / "jobs").glob("jx-*"):
            if folder.name in seen:
                continue
            spec, status, _ = _job(root, folder.name, read)
            if not frontier.intersection([spec.get("after"), *(spec.get("also_after") or [])]):
                continue
            if status.get("state") == "CANCELLED" and str(status.get("reason") or "").startswith("dependency "):
                with contextlib.suppress(ValueError):
                    executor.requeue(root, folder.name)
            seen.add(folder.name)
            next_frontier.add(folder.name)
        frontier = next_frontier


def _review_read_source(root: Path, item: dict, jid: str, read) -> bool:
    """A bare or echoed PASS is no source review. Require a changed path in substantive findings."""
    _, _, receipt = _job(root, jid, read)
    try:
        answer = (root / "jobs" / jid / "stdout.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if len(answer.strip()) < 100 or receipt.get("quality") in {"SUSPECT_EMPTY", "NO_CODE_DELIVERABLE"}:
        return False
    code_receipt = _job(root, item["code_job"], read)[2]
    evidence = code_receipt.get("git_evidence") or {}
    before, after = evidence.get("git_head_at_start"), evidence.get("git_head_at_end")
    if not before or not after or not SHA.fullmatch(before) or not SHA.fullmatch(after):
        return False
    repo = _job(root, item["code_job"], read)[0].get("repo")
    try:
        diff = subprocess.run(["git", "-C", repo, "diff", "--name-only", before, after],
                              capture_output=True, text=True, timeout=15, check=True)
        paths = diff.stdout.splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if not paths:
        return False
    # Match a structured finding to an added line at its actual new-file line
    # number. A path and an unrelated quotation cannot establish a source read.
    try:
        changed = subprocess.run(["git", "-C", repo, "diff", "--unified=0", before, after],
                                 capture_output=True, text=True, timeout=15, check=True).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    findings = answer.rsplit("REVIEW_VERDICT:", 1)[0]
    added = set()
    current_path = None
    lineno = None
    for line in changed.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:]
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            lineno = int(match.group(1)) if match else None
        elif line.startswith("+") and not line.startswith("+++") and lineno is not None:
            if current_path in paths and len(line[1:].strip()) >= 12:
                added.add((current_path, lineno, line[1:].strip()))
            lineno += 1
    for match in re.finditer(r"(?m)^DIFF_FINDING: (.+?):(\d+): (.+?) \| (.+)$", findings):
        path, number, quote, analysis = match.groups()
        if ((path, int(number), quote.strip()) in added and len(analysis.strip()) >= 30
                and len(set(re.findall(r"\w+", analysis.lower()))) >= 6):
            return True
    return False


def _advance(root: Path, plan: dict, move: dict, state: dict, state_path: Path, read, write, submit) -> None:
    mid = move["id"]
    item = state["moves"][mid]
    if item.get("verdict") in STOP | {"PASS"}:
        return
    if _remaining(item) <= 0:
        _stop(root, state, mid, "SATURATED", read, write)
        _save(state_path, state)
        return
    source = item["source"]
    if item.get("stage") == "code":
        spec = _spec_for_fix(root, plan, move, item, read)
        jid = _submit_once(root, item, "code", spec, submit, read, write, state_path, state)
        effective, _ = pipeline.effective_job(root, jid, read)
        if item["tail"] not in (jid, effective):
            _link(root, item["tail"], jid, read, write)
        item["tail"] = jid
        _save(state_path, state)
        if effective != jid:
            item["tail"] = effective
            _save(state_path, state)
            jid = effective
        _, status, receipt = _job(root, jid, read)
        if not _terminal_ready(root, jid, read, write):
            if status.get("state") in TERMINAL and not _finisher_alive(status):
                _stop(root, state, mid, "BLOCKED", read, write)
                _save(state_path, state)
            return
        if (read(root / "jobs" / jid / "continuation.json") or {}).get("retry_job"):
            return
        item["code_job"] = jid
        _account(item, jid, receipt)
        failure = _failure(root, jid, read)
        if failure:
            _next_round(root, plan, move, item, state, state_path, jid, failure, read, write)
            return
        original = _job(root, source, read)[2]
        if not _same_tests(original, receipt) or not _artifact_sha(root, jid, read):
            _stop(root, state, mid, "BLOCKED", read, write)
            _save(state_path, state)
            return
        item["stage"] = "review"
        item["review_key"] = f"{plan['plan_id']}:{mid}:review:{item['round']}"
        _hold(root, jid, read, write)
        _save(state_path, state)
    if item.get("stage") == "review":
        spec = _spec_for_review(root, plan, move, item, read)
        jid = _submit_once(root, item, "review", spec, submit, read, write, state_path, state)
        effective, _ = pipeline.effective_job(root, jid, read)
        if item["tail"] not in (jid, effective):
            _link(root, item["tail"], jid, read, write)
        item["tail"] = jid
        _save(state_path, state)
        if effective != jid:
            item["tail"] = effective
            _save(state_path, state)
            jid = effective
        _, status, receipt = _job(root, jid, read)
        if not _terminal_ready(root, jid, read, write):
            if status.get("state") in TERMINAL and not _finisher_alive(status):
                _stop(root, state, mid, "BLOCKED", read, write)
                _save(state_path, state)
            return
        if (read(root / "jobs" / jid / "continuation.json") or {}).get("retry_job"):
            return
        item["review_job"] = jid
        _account(item, jid, receipt)
        if _remaining(item) <= 0:
            _stop(root, state, mid, "SATURATED", read, write)
            _save(state_path, state)
            return
        reviewer = _job(root, jid, read)[0].get("agent")
        author = _job(root, item["code_job"], read)[0].get("agent")
        failure = _failure(root, jid, read)
        if failure in {"needs_owner", "provider_blocked"} or not reviewer or reviewer == author:
            _next_round(root, plan, move, item, state, state_path, jid,
                        failure if failure in {"needs_owner", "provider_blocked"} else "needs_owner", read, write)
            return
        if (status.get("state") == "SUCCEEDED" and pipeline.review_verdict_of(root, jid) == "PASS"
                and receipt.get("git_head") == item.get("result_sha")
                and receipt.get("mode") == "audit" and receipt.get("git_status_short", "") == ""
                and _review_read_source(root, item, jid, read)):
            item["verdict"] = "PASS"
            item["stage"] = "done"
            _save(state_path, state)
            _resume_cancelled(root, source, read)
            return
        _next_round(root, plan, move, item, state, state_path, jid, "review_failed", read, write)


def _next_round(root, plan, move, item, state, path, failed, failure, read, write):
    signature = _progress_signature(root, failed, failure, read)
    if failure in {"needs_owner", "provider_blocked"}:
        _stop(root, state, move["id"], "NEEDS_OWNER", read, write)
    elif signature == item.get("progress_signature"):
        _stop(root, state, move["id"], "SATURATED", read, write)
    elif item["round"] >= MAX_ROUNDS or _remaining(item) < 20:
        _stop(root, state, move["id"], "SATURATED", read, write)
    else:
        item["last_signature"] = _signature(root, failed, failure, read)
        item["progress_signature"] = signature
        item["failure"] = failure
        item["last_failed_job"] = failed
        item["round"] += 1
        item["stage"] = "code"
        item["base_sha"] = _artifact_sha(root, item.get("code_job") or "", read) or item.get("result_sha") or item.get("base_sha")
        item["code_job"] = None
        item["review_job"] = None
        item["code_key"] = f"{plan['plan_id']}:{move['id']}:code:{item['round']}"
        _hold(root, failed, read, write)
    _save(path, state)


def tick(root: Path, submit: Callable[[Path, dict], str], read: Callable[[Path], Any],
         write: Callable[[Path, Any], None]) -> list[dict]:
    """Idempotent scan; called after terminal receipt and before scheduler dispatch."""
    root = Path(root)
    if not enabled():
        return []
    result = []
    known, fresh = _PARSED.get(str(root), {}), {}
    for path in sorted((root / "plans").glob("pl-*.json")):
        try:
            plan = _read_cached(path, known, fresh)
        except Exception as exc:
            pid = path.stem
            blocked_path = root / "state" / "plan_loops" / (pid + ".blocked.json")
            _save(blocked_path, {"schema": SCHEMA, "plan_id": pid, "verdict": "BLOCKED",
                                 "reason": f"corrupt plan file: {type(exc).__name__}"})
            continue
        if plan.get("state") != "ACCEPTED" or not plan.get("repo"):
            continue
        pid = plan.get("plan_id") or path.stem
        try:
            if _settled(plan, _read_cached(root / "state" / "plan_loops" / (pid + ".json"), known, fresh)):
                continue
        except (ValueError, OSError):
            pass                           # a corrupt state is reported below, under the lock
        plan = pickle.loads(pickle.dumps(plan))
        with _plan_lock(root, pid):
            state_path = root / "state" / "plan_loops" / (pid + ".json")
            blocked_path = root / "state" / "plan_loops" / (pid + ".blocked.json")
            if blocked_path.exists():
                continue
            try:
                state = _read(state_path)
            except (ValueError, OSError) as exc:
                _save(blocked_path, {"schema": SCHEMA, "plan_id": pid, "verdict": "BLOCKED",
                                     "reason": f"corrupt repair state: {type(exc).__name__}"})
                continue
            if state_path.exists() and state.get("schema") != SCHEMA:
                _save(blocked_path, {"schema": SCHEMA, "plan_id": pid, "verdict": "BLOCKED",
                                     "reason": "unsupported repair state schema"})
                continue
            if not state:
                state = {"schema": SCHEMA, "plan_id": pid, "moves": {}}
            for move in plan.get("moves") or []:
                mid = move["id"]
                source = plan.get("jobs", {}).get(mid)
                if not source:
                    continue
                item = state["moves"].get(mid)
                if not item:
                    effective, _ = pipeline.effective_job(root, source, read)
                    _, status, _ = _job(root, effective, read)
                    if status.get("state") not in TERMINAL:
                        continue
                    continuation = read(root / "jobs" / effective / "continuation.json") or {}
                    if not _terminal_ready(root, effective, read, write):
                        if status.get("state") in TERMINAL and not _finisher_alive(status):
                            state["moves"][mid] = {"source": effective, "verdict": "BLOCKED",
                                                   "reason": "terminal job has no receipt or continuation"}
                            _save(state_path, state)
                        continue
                    if (read(root / "jobs" / effective / "continuation.json") or {}).get("retry_job"):
                        continue
                    failure = _failure(root, effective, read)
                    if not failure:
                        continue
                    if failure in {"needs_owner", "provider_blocked"}:
                        state["moves"][mid] = {"source": effective, "verdict": "NEEDS_OWNER", "reason": failure}
                        _save(state_path, state)
                        continue
                    source_spec, source_status, source_receipt = _job(root, effective, read)
                    source_tests = source_receipt.get("tests") or {}
                    item = {"source": effective, "tail": effective, "round": 1, "stage": "code",
                            "failure": failure, "last_failed_job": effective if failure == "review_failed" else None,
                            "used_seconds": 0, "verdict": "RUNNING",
                            "loop_deadline_at": source_spec.get("loop_deadline_at"),
                            "budget_started_at": (_lineage_started(root, effective, read)
                                                  or datetime.now(timezone.utc).isoformat()),
                            "source_branch": source_receipt.get("git_branch"),
                            "source_sha": source_receipt.get("git_head"),
                            "source_test_source": source_tests.get("source"),
                            "source_reason": source_status.get("reason") or source_receipt.get("reason"),
                            "last_signature": _signature(root, effective, failure, read),
                            "progress_signature": _progress_signature(root, effective, failure, read),
                            "code_key": f"{pid}:{mid}:code:1"}
                    state["moves"][mid] = item
                    _save(state_path, state)
                    try:
                        _hold(root, effective, read, write)
                    except ValueError:
                        _stop(root, state, mid, "BLOCKED", read, write)
                        _save(state_path, state)
                        continue
                if item.get("verdict") in STOP | {"PASS"}:
                    continue
                try:
                    _advance(root, plan, move, state, state_path, read, write, submit)
                    result.append({"plan_id": pid, "move": mid, "stage": item["stage"], "verdict": item["verdict"]})
                except Exception as exc:
                    item["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                    _stop(root, state, mid, "SATURATED" if "budget exhausted" in str(exc) else
                          "NEEDS_OWNER" if "independent reviewer unavailable" in str(exc) else "BLOCKED", read, write)
                    _save(state_path, state)
    _PARSED[str(root)] = fresh             # deleted plans drop out
    return result
