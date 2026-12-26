"""Pipeline orders: author -> hub-run tests -> review -> (publish, stage 2), ordered with ONE call.

Why: the hub only started one CLI; everything after it (tests, commit, review hand-off) was done by the caller through the tiny
RDC budget, so callers wrote their own orchestrators and bypassed the hub. An ORDER describes the whole chain; the hub runs it.

Tests are run BY THE HUB, never by the agent and never taken on the agent's word. Where the commands come from (owner decision
2026-10-13): the project declares them in `.aiye/pipeline.json` as committed at the BASE ref (never from the author's branch:
an agent must not be able to choose what the hub executes); if the project declares nothing the hub falls back to its own short
list of well-known commands (pipeline_defaults.json) detected from the files in the worktree. Nothing declared and nothing
detected is reported honestly as NO_TESTS_DECLARED, not as a pass. Commands run with a scrubbed environment (no keys, no
AIYE_* tuning the project did not ask for), a timeout, a hidden window, and only executables from a fixed allowlist.

A job without a repository (for example "write a text with codex and give it back") is a legal order: the result is the text in
the job's report; there are no tests and nothing to publish.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import loop_engine
import verdicts


def job_folder(root: Path, jid: str) -> Path:
    """<root>/jobs/<jid>, or <root>/jobs-archive/<jid> once scripts/hub-archive-jobs.py has moved it (executor.job_dir falls back the same way).
    The order code read the hot path only, so an open order whose jobs had been archived showed every step as '?' and could not advance
    (od-49dc48790b24, found 2026-12-07)."""
    hot = Path(root) / "jobs" / str(jid)
    if hot.exists():
        return hot
    archived = Path(root) / "jobs-archive" / str(jid)
    return archived if archived.exists() else hot
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
DEFAULTS = HERE / "pipeline_defaults.json"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PROJECT_CONFIG = ".aiye/pipeline.json"
ALLOWED_EXE = {"python", "python3", "py", "node", "npm", "npx", "cargo", "powershell", "pwsh"}
ALLOWED_BASENAMES = {"node.exe", "npm.cmd", "npx.cmd", "cargo.exe", "powershell.exe", "pwsh.exe", "py.exe"}
DEFAULT_TIMEOUT, MAX_TIMEOUT, TOTAL_CAP = 900, 1800, 2400
TAIL = 3000
TUNING_PREFIX = "AIYE_"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git_show(repo: Path, ref: str, rel: str) -> str | None:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{rel}"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=NO_WINDOW, timeout=60)
    return p.stdout if p.returncode == 0 else None


def _detected(worktree: Path) -> list[dict[str, Any]]:
    """The hub's own well-known commands, chosen by looking at the files (argv comes from our list, never from the repo)."""
    table = json.loads(DEFAULTS.read_text(encoding="utf-8"))
    out = []
    for rule in table["rules"]:
        if all((worktree / f).exists() for f in rule.get("all_files", [])) and \
                (not rule.get("any_files") or any((worktree / f).exists() for f in rule["any_files"])):
            out.append({"name": rule["name"], "argv": rule["argv"], "timeout": rule.get("timeout", DEFAULT_TIMEOUT),
                        "cwd": rule.get("cwd", ".")})
            if rule.get("stop"):
                break
    return out


def resolve_commands(repo: Path, base_ref: str, worktree: Path) -> dict[str, Any]:
    """Which test commands apply: the project's declaration at the base ref, else the hub's detected defaults."""
    raw = _git_show(repo, base_ref, PROJECT_CONFIG)
    if raw is not None:
        try:
            cfg = json.loads(raw.lstrip("﻿"))
            top_python = cfg.get("python")
            cmds = [{"name": c.get("name") or f"test-{i + 1}", "argv": list(c["argv"]), "timeout": int(c.get("timeout", DEFAULT_TIMEOUT)),
                     "cwd": c.get("cwd", "."), "env": c.get("env", {}), "python": c.get("python", top_python)}
                    for i, c in enumerate(cfg.get("tests", []))]
            return {"source": f"project {PROJECT_CONFIG} at {base_ref[:12]}", "commands": cmds}
        except (ValueError, KeyError, TypeError) as exc:
            return {"source": f"project {PROJECT_CONFIG} at {base_ref[:12]} (unreadable: {type(exc).__name__})", "commands": [],
                    "error": "project pipeline config is not valid"}
    return {"source": "hub defaults (project declares nothing)", "commands": _detected(worktree)}


def project_python_refusal(value: Any, worktree: Path) -> str | None:
    """Why a project's declared interpreter (`"python"` in .aiye/pipeline.json) is not acceptable (None = fine).

    Declared at the BASE ref, so the author of a branch cannot choose it. Still: an absolute path to an existing file
    named python, python3 or python3.N (with or without .exe), never relative and never inside the job's worktree
    (the interpreter must not be code under test).
    """
    if not isinstance(value, str) or not value.strip():
        return "declared python must be a non-empty path string"
    path = Path(value)
    if not path.is_absolute():
        return "declared python must be an absolute path"
    if not re.fullmatch(r"python(\d+(\.\d+)*)?(\.exe)?", path.name.lower()):
        return f"declared python '{path.name}' is not named python / python3 / python3.N[.exe]"
    if not path.is_file():
        return f"declared python does not exist: {value}"
    if worktree.resolve() in path.resolve().parents:
        return "declared python must not live inside the job's worktree"
    return None


def _resolve_exe(argv: list[str], worktree: Path, python: str | None = None) -> tuple[list[str] | None, str | None]:
    """Map the first element to a real executable from the allowlist; return (argv, refusal).

    `python`: the project's declared interpreter for python/python3 commands (see project_python_refusal); without it the
    hub's own interpreter is used, as before. `py` (the launcher) is never redirected.
    """
    if not argv or not all(isinstance(a, str) for a in argv):
        return None, "empty or non-string argv"
    name = Path(argv[0]).name.lower().removesuffix(".exe").removesuffix(".cmd")
    if name not in ALLOWED_EXE:
        return None, f"executable '{argv[0]}' is not on the hub allowlist ({', '.join(sorted(ALLOWED_EXE))})"
    if name.startswith("python") or name == "py":
        if name != "py" and python is not None:
            why_py = project_python_refusal(python, worktree)
            if why_py:
                return None, why_py
            exe = str(Path(python))
        else:
            exe = sys.executable if name != "py" else (shutil.which("py") or sys.executable)
    else:
        exe = shutil.which(argv[0]) or shutil.which(name)
        if not exe or Path(exe).name.lower() not in ALLOWED_BASENAMES:
            return None, f"'{name}' is not installed or resolved to an unexpected binary"
    rest = list(argv[1:])
    if name in ("powershell", "pwsh"):
        lowered = [a.lower() for a in rest]
        if "-file" not in lowered or any(a in lowered for a in ("-command", "-c", "-encodedcommand", "-e")):
            return None, "powershell is allowed only as `-File <script inside the repository>`"
        script = Path(rest[lowered.index("-file") + 1])
        target = (worktree / script).resolve() if not script.is_absolute() else script.resolve()
        if worktree.resolve() not in target.parents:
            return None, "powershell -File must point inside the job's worktree"
    return [exe, *rest], None


def declared_env_refusal(declared: dict[str, Any]) -> str | None:
    """Why a project's `env` declaration is not acceptable (None = fine).

    Only repository-local import paths and the project's own AIYE_* tuning are configurable: never let a
    test declaration restore keys or point Python at code outside this worktree.
    """
    if not isinstance(declared, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                             for key, value in declared.items()):
        return "test env must be a mapping of strings to strings"
    unknown = sorted(key for key in declared if key != "PYTHONPATH" and not key.upper().startswith(TUNING_PREFIX))
    if unknown:
        return f"only PYTHONPATH and {TUNING_PREFIX}* may be declared in test env (refused: {', '.join(unknown)})"
    return None


def sanitised_env(env: dict[str, str], declared: dict[str, str]) -> dict[str, str]:
    """The environment a test command runs with: no inherited AIYE_* tuning except what the project declared.

    Why (HUB-TEST-ENV-001, owner 2026-10-22): the hub's test commands inherit the supervisor's environment
    through ``executor.child_env``, which on Windows also refills names from HKCU\\Environment. A machine-wide
    tuning value - AIYE_RESERVE_TOP=0.10 during the burn, AIYE_CODING_CEILING, ... - then reaches a project's
    own tests and turns a correct order into TESTS_FAILED. Declared values are passed through verbatim: they
    come from `.aiye/pipeline.json` AT THE BASE REF, which the author of the branch cannot change.
    """
    out = {k: v for k, v in env.items() if not k.upper().startswith(TUNING_PREFIX)}
    out.update({k: v for k, v in declared.items() if k.upper().startswith(TUNING_PREFIX)})
    return out


# A failing command whose output is only a temp-directory permission error (pytest basetemp, TemporaryFile cleanup) says nothing
# about the project's tests (issue #73: three METAXY candidates got a false TESTS_FAILED and their reviewers were cancelled).
_TEMP_INFRA = re.compile(r"PermissionError.{0,200}(pytest-of-|basetemp|[\/]Temp[\/]|/tmp/)|_TemporaryFileCloser", re.I)
_REAL_FAILURE = re.compile(r"\d+ failed|^FAILED |AssertionError|^FAIL: ", re.M)


_WT_PATH = re.compile(r"worktrees[\/](jx-[0-9a-f]{6,})", re.I)


def foreign_worktrees(out: str, worktree: Path) -> list[str]:
    """Other jobs' worktree ids that appear in test output (a traceback through them = cross-worktree import)."""
    mine = worktree.resolve().name.lower()
    return sorted({m.lower() for m in _WT_PATH.findall(out)} - {mine})[:5]


def infra_setup_failure(out: str) -> bool:
    """True when a nonzero exit is explained by a temp-dir permission error and no test failure line is present."""
    return bool(_TEMP_INFRA.search(out)) and not _REAL_FAILURE.search(out)


def run_tests(plan: dict[str, Any], worktree: Path, env: dict[str, str], log_path: Path | None = None,
              deadline_at: float | None = None) -> dict[str, Any]:
    """Run the resolved commands in the worktree; the verdict is PASS only if at least one command ran and all exited 0.

    Every run gets its own writable temp root (TEMP/TMP/TMPDIR, beside the log; removed afterwards) so concurrent jobs and a
    locked system temp cannot produce a PermissionError; a failure that is only such an error is INFRA_SETUP_FAILED, not FAIL.
    """
    started = time.monotonic()
    results, refused = [], []
    import tempfile
    try:
        tmp_root = Path(tempfile.mkdtemp(prefix="test-tmp-", dir=str(log_path.parent) if log_path else None))
    except OSError:
        tmp_root = None
    log = log_path.open("w", encoding="utf-8") if log_path else None
    try:
        for cmd in plan.get("commands", []):
            argv, why = _resolve_exe(cmd["argv"], worktree, cmd.get("python"))
            if why:
                refused.append({"name": cmd["name"], "argv": cmd["argv"], "refused": why})
                continue
            cwd = (worktree / cmd.get("cwd", ".")).resolve()
            if worktree.resolve() not in [cwd, *cwd.parents]:
                refused.append({"name": cmd["name"], "argv": cmd["argv"], "refused": "cwd outside the worktree"})
                continue
            declared_env = cmd.get("env", {})
            why_env = declared_env_refusal(declared_env)
            if why_env:
                refused.append({"name": cmd["name"], "argv": cmd["argv"], "refused": why_env})
                continue
            test_env = sanitised_env(env, declared_env)
            # Import isolation (issue #61 F21): an inherited PYTHONPATH from the supervisor or another job can point at a DIFFERENT
            # worktree, so the project's tests import foreign code. Unless the project declares its own (checked below), the tests
            # see only this worktree (its src/ first, then its root).
            inherited_pp = test_env.pop("PYTHONPATH", "")
            own = [str(worktree.resolve() / "src")] if (worktree / "src").is_dir() else []
            test_env["PYTHONPATH"] = os.pathsep.join([*own, str(worktree.resolve())])
            test_env["PYTHONDONTWRITEBYTECODE"] = "1"
            if tmp_root is not None:
                test_env.update({"TEMP": str(tmp_root), "TMP": str(tmp_root), "TMPDIR": str(tmp_root)})
            if "PYTHONPATH" in declared_env:
                parts = declared_env["PYTHONPATH"].split(os.pathsep)
                paths = [(cwd / part).resolve() for part in parts if part and not Path(part).is_absolute()]
                if len(paths) != len(parts) or any(worktree.resolve() not in [path, *path.parents] for path in paths):
                    refused.append({"name": cmd["name"], "argv": cmd["argv"], "refused": "PYTHONPATH must contain nonempty paths inside the worktree"})
                    continue
                test_env["PYTHONPATH"] = os.pathsep.join(map(str, paths))
            left = min(TOTAL_CAP - (time.monotonic() - started),
                       float("inf") if deadline_at is None else deadline_at - time.time())
            if left <= 5:
                results.append({"name": cmd["name"], "argv": cmd["argv"], "exit": None, "seconds": 0, "output_tail": "skipped: total time cap reached"})
                continue
            timeout = min(int(cmd.get("timeout") or DEFAULT_TIMEOUT), MAX_TIMEOUT, int(left))
            t0 = time.monotonic()
            try:
                p = run_capture(argv, cwd=str(cwd), env=test_env, timeout=timeout)
                code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
            except subprocess.TimeoutExpired as exc:
                code, out = None, f"TIMEOUT after {timeout}s\n" + ((exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
            except OSError as exc:
                code, out = None, f"could not start: {type(exc).__name__}: {exc}"
            if log:
                log.write(f"=== {cmd['name']}: {' '.join(cmd['argv'])}\n{out}\n")
            results.append({"name": cmd["name"], "argv": cmd["argv"], "exit": code, "seconds": round(time.monotonic() - t0, 1),
                            "pythonpath": test_env["PYTHONPATH"],
                            **({"inherited_pythonpath_dropped": inherited_pp} if inherited_pp and "PYTHONPATH" not in declared_env else {}),
                            **({"foreign_worktrees_in_output": foreign} if (foreign := foreign_worktrees(out, worktree)) else {}),
                            "output_tail": out[-TAIL:], **({"infra": True} if code not in (0, None) and infra_setup_failure(out) else {})})
    finally:
        if log:
            log.close()
        if tmp_root is not None:
            shutil.rmtree(tmp_root, ignore_errors=True)
    if results and not refused and all(r["exit"] == 0 for r in results):
        verdict = "PASS"
    elif any(r["exit"] != 0 and not r.get("infra") for r in results):
        verdict = "FAIL"
    elif any(r.get("infra") for r in results):
        verdict = "INFRA_SETUP_FAILED"
    elif refused:
        verdict = "REFUSED"
    else:
        verdict = "NO_TESTS_DECLARED"
    return {"verdict": verdict, "source": plan.get("source"), "ran_at": _utc(), "seconds": round(time.monotonic() - started, 1),
            "commands": results, "refused": refused, "error": plan.get("error"), "verified_by_hub": True}


def run_capture(argv: list[str], *, cwd: str, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output, timeout) that cannot hang. Its own timeout path kills only the child and then waits for the pipes to close:
    a grandchild the test left running keeps them open, so the wait never ends (hub job jx-92a3f28a61cc sat RUNNING for hours with a dead agent).
    Here a timeout kills the whole process tree and the final read is bounded; what could not be read is dropped."""
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
        proc.kill()
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired as late:
            out, err = late.stdout, late.stderr
            for pipe in (proc.stdout, proc.stderr):
                with contextlib.suppress(Exception):
                    pipe.close()
        raise subprocess.TimeoutExpired(argv, timeout, output=(out or "").encode("utf-8", "replace") if isinstance(out, str) else out,
                                        stderr=err) from None


def context_block(pred: dict[str, Any], pred_id: str, answer: str = "") -> str:
    """Facts about the previous step, prepended to the next step's prompt so a reviewer starts from evidence, not from hope."""
    o = pred.get("outcome") or {}
    t = pred.get("tests") or {}
    lines = [f"[HUB CONTEXT: facts about the previous step, job {pred_id}; produced by the hub, not by the author]",
             f"- evidence: {o.get('evidence')}; files modified {o.get('files_modified')}, new {o.get('files_untracked')}, "
             f"lines +{o.get('insertions')}/-{o.get('deletions')}; snapshot commit by hub: {o.get('snapshot_by_hub') or 'none'}"]
    if pred.get("quality") == "DELIVERED_UNVERIFIED":
        lines.append("- DELIVERED_UNVERIFIED: the author could not run shell commands (tests/commit) in its own session; "
                     "the hub committed a snapshot of its edits, unreviewed and untested by a human. Review the diff as unverified work.")
    if t:
        lines.append(f"- tests RUN BY THE HUB: {t.get('verdict')} ({t.get('source')})")
        for r in t.get("commands", []):
            lines.append(f"  - {r['name']}: exit {r['exit']} in {r['seconds']}s" + ("" if r["exit"] == 0 else "\n    " + r["output_tail"][-600:].replace("\n", "\n    ")))
    else:
        lines.append("- tests: the hub did not run any for this step")
    status = (pred.get("git_status_short") or "").strip()
    if status:
        lines.append("- changed paths:\n    " + status[:1200].replace("\n", "\n    "))
    if answer.strip():
        lines.append("- the previous step's answer (its last lines, unverified):\n    " + answer.strip()[-3000:].replace("\n", "\n    "))
    lines.append("Review the actual diff in your worktree; treat the author's own claims as unverified.\n")
    return "\n".join(lines) + "\n---\n\n"


# ---------------------------------------------------------------------------------------------------------------- orders

def _orders_dir(root: Path) -> Path:
    d = root / "orders"
    d.mkdir(parents=True, exist_ok=True)
    return d


class GoalRequired(ValueError):
    """An order without a goal is refused: the caller must restore it itself or ask the owner IN ITS OWN CHAT (never here)."""
    HELP = ("The order has no goal. Do not guess and do not drop it. (1) Restore it from your own context: the owner's last statement of what "
            "he wants, the ticket, the project's README/AGENTS. (2) If you cannot, ASK THE OWNER in your own chat for: the GOAL (what must be "
            "true at the end), REFERENCES (files, links, examples) and USAGE SCENARIOS (who uses the result and how). Then resubmit with "
            "goal, references[], scenarios[].")


def _ref_line(r: Any) -> str:
    """A reference is either a pointer (string; the executor can NOT read it unless it lies inside the order's repository) or an inline
    excerpt {name, text} supplied by the caller (who has the file); inline text is the only reliable way for a repo-less order."""
    if isinstance(r, dict) and r.get("text"):
        return f"{str(r.get('name') or 'excerpt')[:120]} (inline):{chr(10)}{str(r['text'])[:12000]}"
    return str(r.get("name") if isinstance(r, dict) else r)[:300] + " (pointer only: NOT readable here unless inside the repository)"


def _brief(order: dict[str, Any]) -> str:
    refs = [_ref_line(r) for r in (order.get("references") or [])][:20]
    scen = [str(s)[:300] for s in (order.get("scenarios") or [])][:20]
    out = ["[ORDER BRIEF - from the owner, via the caller]", "GOAL: " + str(order["goal"]).strip()[:2000]]
    if refs:
        out.append("REFERENCES:\n" + "\n".join("- " + r for r in refs))
    if scen:
        out.append("USAGE SCENARIOS:\n" + "\n".join("- " + s for s in scen))
    if loop_engine.loops_enabled() and order.get("loop_deadline_at") and order.get("scope"):
        out.append("AUTHORIZED EDIT PATHS:\n" + "\n".join("- " + p for p in order["scope"]))
    return "\n".join(out) + "\n---\n\n"


def forecast_gate_enabled() -> bool:
    return os.environ.get("AIYE_FORECAST_GATE", "on").strip().lower() not in {"off", "0", "false", "no"}


def _forecast_gate_cfg() -> dict[str, Any]:
    return json.loads((HERE / "routing_rules.json").read_text(encoding="utf-8")).get("forecast_gate") or {}


def forecast_gate(root: Path, a: dict[str, Any], repo: str | None, chosen_agent: str | None, chosen_model: str | None) -> dict[str, Any] | None:
    """HUB-FORECAST-GATE-001: we buy compute, so we optimise cost per ACCEPTED result, not per attempt. A coding
    author with enough reviewed history (`min_reviewed`) and a poor first-pass rate (`p_first_pass < min_p`) is moved
    to the cheapest-per-ACCEPTED-result `candidates` entry (routing_rules.json) that is actually stronger; a candidate
    with no confirmed output price cannot be ranked and is honestly skipped. An order whose author names an explicit
    agent is never moved this way - only advised, so the caller's pin is read, never silently overridden. Returns the
    advice entry for the caller to attach to the submitted job (validate() recomputes `clean["advice"]` from scratch,
    so it cannot be pre-set on `a`; mutates `a["agent"]`/`a["model"]`/`a["model_tier"]` when the author is not
    explicit, which submit() DOES honour), or None when the gate does not fire. `AIYE_FORECAST_GATE=off` disables this."""
    if not repo or not chosen_agent or not forecast_gate_enabled():
        return None
    cfg = _forecast_gate_cfg()
    min_p, min_reviewed = float(cfg.get("min_p", 0.15)), int(cfg.get("min_reviewed", 8))
    import executor as ex
    import jobstats
    import rework
    role = a["role"]
    rows = jobstats.summarize(jobstats.load_records(root), include_experiments=False)
    fp = rework.first_pass(rows, chosen_agent, chosen_model, role)
    if fp["n"] < min_reviewed or fp["p"] >= min_p:
        return None                      # strong enough, or too little evidence to judge: the choice stands
    price_now = ex.price_out(chosen_agent, chosen_model)
    best = None
    for cand in cfg.get("candidates") or []:
        c_agent, c_model = cand.get("agent"), cand.get("model") or ""
        if not c_agent:
            continue
        if (c_agent, c_model) == (chosen_agent, chosen_model or ""):
            continue
        price_c = ex.price_out(c_agent, c_model)
        if price_c is None:
            continue                     # unconfirmed price (e.g. gpt-5.6-sol today): cannot be ranked by cost, honestly skipped
        fp_c = rework.first_pass(rows, c_agent, c_model, role)
        if fp_c["p"] <= fp["p"]:
            continue                     # must be a genuinely stronger rung, not a lateral move
        cost_c = rework.quality_cost(price_c, fp_c["p"])
        if best is None or cost_c < best[0]:
            best = (cost_c, c_agent, c_model, fp_c)
    if best is None:
        return None
    cost_best, best_agent, best_model, fp_best = best
    cost_now = rework.quality_cost(price_now, fp["p"]) if price_now is not None else None
    cost_note = (f"; ~{cost_best / cost_now:.0%} of the cost per accepted result" if cost_now
                 else "; current price unknown, ranked on first-pass odds alone")
    explicit = str(a.get("agent") or "auto").lower() != "auto"
    message = (f"{chosen_agent}/{chosen_model or 'default'} as {role} passed review first time only {fp['p']:.0%} of "
               f"{fp['n']} reviewed job(s) ({fp['basis']}); {best_agent}/{best_model} does better at {fp_best['p']:.0%} "
               f"({fp_best['basis']}){cost_note}."
               + (" The author is explicit: advice only, nothing was changed." if explicit else f" Author moved to {best_agent}/{best_model}."))
    entry = {"code": "author_upgraded_by_forecast", "level": "info", "message": message, "applied": not explicit,
             "from": {"agent": chosen_agent, "model": chosen_model, "p_first_pass": fp["p"], "n": fp["n"]},
             "to": {"agent": best_agent, "model": best_model, "p_first_pass": fp_best["p"], "n": fp_best["n"]}}
    if not explicit:
        a["agent"], a["model"], a["model_tier"] = best_agent, best_model, "standard"
    return entry


DERIVED_KEY_WINDOW_SECONDS = 900


def order_idempotency_key(order: dict[str, Any]) -> tuple[str, str]:
    """(key, source): the caller's explicit idempotency_key, else a content hash (goal, prompts, ticket, repo, ref)."""
    explicit = str(order.get("idempotency_key") or "").strip()
    if explicit:
        return explicit[:200], "explicit"
    import hashlib
    basis = json.dumps([order.get("goal"), (order.get("author") or {}).get("prompt"), (order.get("review") or {}).get("prompt"),
                        order.get("ticket"), order.get("repo"), order.get("ref")], ensure_ascii=False, sort_keys=True)
    return "content:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32], "derived"


def find_existing_order(root: Path, key: str, source: str) -> dict[str, Any] | None:
    """The order already created for this key (issue #59): a retry after a failed CLI/heartbeat must return it, not make new jobs.
    Explicit keys match forever; derived (content) keys only within DERIVED_KEY_WINDOW_SECONDS so a deliberate resubmit later works."""
    for path in sorted(_orders_dir(root).glob("od-*.json"), key=lambda q: q.stat().st_mtime, reverse=True):
        if source == "derived" and time.time() - path.stat().st_mtime > DERIVED_KEY_WINDOW_SECONDS:
            break
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if rec.get("idempotency_key") == key:
            return {**rec, "idempotent_replay": True}
    return None


def create_order(root: Path, order: dict[str, Any], submit: Callable[[Path, dict[str, Any]], str],
                 read_spec: Callable[[Path, str], dict[str, Any]], estimate: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Turn one order into a chain of ordinary hub jobs (same queue, same governance) and record it."""
    if not isinstance(order, dict) or not isinstance(order.get("author"), dict) or not str(order["author"].get("prompt") or "").strip():
        raise ValueError("order needs author.prompt")
    if len(str(order.get("goal") or "").strip()) < 20:
        raise GoalRequired("GOAL_REQUIRED: " + GoalRequired.HELP)
    import ticket_gate
    import toobig
    ticket_gate.check(order.get("ticket"), order.get("goal"), order["author"].get("prompt"))
    if order.get("after_pr") is not None or order.get("after_ticket") is not None:
        import pr_continuation
        from executor import json_write
        return pr_continuation.register(root, order, json_write)
    idem_key, idem_source = order_idempotency_key(order)
    existing = find_existing_order(root, idem_key, idem_source)
    if existing:
        return existing
    brief = _brief(order)
    repo = order.get("repo") or None
    ticket = ticket_gate.find(order.get("ticket"), order.get("goal"), order["author"].get("prompt")) if ticket_gate.required() else order.get("ticket")
    common = {"client": order.get("client") or "ORDER", "ticket": ticket, "decision_id": order.get("decision_id"),
              "urgency": order.get("urgency"), "deliver_by": order.get("deliver_by"),
              "branch_exception_id": order.get("branch_exception_id"),
              "branch_requested_by": order.get("branch_requested_by"),
              "branch_work_id": order.get("branch_work_id"),
              # a per-job kill switch: false = never idle-kill these jobs (K12, owner 2026-12-22)
              "idle_kill": order.get("idle_kill")}
    for k in ("swarm_pool", "swarm_brief"):
        if order.get(k):
            common[k] = order[k]
    common = {k: v for k, v in common.items() if v is not None or k in ("ticket", "decision_id")}
    oid = "od-" + uuid.uuid4().hex[:12]
    size_estimate = toobig.estimate_order_size(order, toobig.order_size_config(root))
    if toobig.should_auto_plan_order(root, order, size_estimate):
        return _divert_order_to_plan(root, order, oid, ticket, common, repo, size_estimate, submit)
    tests = bool(order.get("tests", True)) and bool(repo)
    a = {k: v for k, v in order["author"].items() if v is not None}
    a.setdefault("role", "implement" if repo else "plan")
    # A repo-less order produces text.  Calling it ``code`` makes the coding
    # ceiling apply to its plan-role author and can reject an otherwise valid
    # text job merely because the plan ladder uses a strong review model.
    a.setdefault("kind", "code" if repo else "reasoning")
    a["prompt"] = brief + str(a["prompt"])
    a["order_size_estimate"] = size_estimate
    a.update(common, order_id=oid, step_id="author", purpose=a.get("purpose") or str(order.get("goal") or "")[:200])
    if order.get("path_scope") is not None:
        # The changed-path gate belongs to the code-producing lineage. A read-only reviewer
        # has no write scope and validate() intentionally rejects path_scope on audit jobs.
        a["path_scope"] = order["path_scope"]
    if a.get("expected_outputs") or order.get("expected_outputs"):
        a["expected_outputs"] = a.get("expected_outputs") or order.get("expected_outputs")
    if loop_engine.loops_enabled() and order.get("loop_deadline_at"):
        budget = order["budget"]
        a.update(loop_deadline_at=order["loop_deadline_at"], loop_scope=order["scope"],
                 loop_token_budget=budget["max_tokens"],
                 max_seconds=min(int(a.get("max_seconds") or 900), budget["max_seconds"]))
    if repo:
        a.update(repo=repo, mode="code", allow_edits=True, run_tests=tests, fix_cycles_left=fix_cycles(order) if tests else 0)
        if order.get("ref"):
            a["ref"] = order["ref"]
    else:
        a.update(mode="audit", allow_edits=False)
    explicit_author = str(a.get("agent") or "auto").lower() != "auto"
    forecast = None
    gate_entry = None
    if estimate is not None:
        try:
            from plan import scoped_estimate
            e = scoped_estimate(estimate, a.get("swarm_pool"))({"produces": "branch" if repo else "text", "role": a["role"], "prompt": str(a.get("prompt") or "")})
            tests_s = 60 if tests else 0
            forecast = {"author_agent": e.get("agent"), "author_model": e.get("model"), "author_seconds": e["seconds"],
                        "p_first_pass": e.get("p_first_pass"), "p_basis": e.get("p_basis"),
                        "tests_seconds": tests_s, "optimistic_seconds": e.get("optimistic_seconds", e["seconds"]) + tests_s,
                        "expected_seconds": e.get("expected_seconds", e["seconds"]) + tests_s, "pessimistic_seconds": e.get("pessimistic_seconds", e["seconds"]) + tests_s,
                        "note": "expected counts on rework: with probability 1-p the reviewer sends the work back and a fix-and-review cycle follows; tokens are not forecast"}
            gate_agent = a.get("agent") if explicit_author else e.get("agent")
            gate_model = a.get("model") if explicit_author else e.get("model")
            free = not explicit_author and (root/"swarm-live.enabled").is_file() and not (root/"swarm-v2.off").exists()
            gate_entry = forecast_gate(root, dict(a) if free else a, repo, gate_agent, gate_model)
            if free and gate_entry:
                forecast["advisory_only"]=gate_entry
                gate_entry=None
            if gate_entry:
                forecast["forecast_gate"] = gate_entry
        except Exception as exc:  # noqa: BLE001 - a missing forecast must not stop an order
            forecast = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
            gate_entry = None
    author_id = submit(root, a)
    if gate_entry:
        # validate() recomputes the job's own "advice" from scratch (it is not read from the raw spec), so the
        # gate's advice entry is attached to the saved spec.json here, after the agent/model it already set took effect.
        import executor as ex
        spec_path = ex.job_dir(root, author_id) / "spec.json"
        saved = ex.json_read(spec_path)
        saved.setdefault("advice", []).append(gate_entry)
        ex.json_write(spec_path, saved)
    jobs = {"author": author_id, "review": None}
    review = order.get("review")
    if review:
        import swarm_native
        spec_a = {} if swarm_native.waiting_state(root,author_id) else read_spec(root, author_id)
        r = {k: v for k, v in review.items() if v is not None}
        r.setdefault("role", "review")
        r.setdefault("kind", "code-review")
        r.setdefault("agent", "auto")
        r["prompt"] = brief + str(r["prompt"])
        r.update(common, order_id=oid, step_id="review", mode="audit", allow_edits=False, after=author_id,
                 context_from_after=True, needs_tests_pass=tests, avoid=sorted(set(r.get("avoid") or []) | ({spec_a["agent"]} if spec_a else set())),
                 purpose=r.get("purpose") or ("Review of " + str(order.get("goal") or author_id))[:200])
        if r.get("expected_outputs"):
            r["expected_outputs"] = r["expected_outputs"]
        if loop_engine.loops_enabled() and order.get("loop_deadline_at"):
            r.update(order["route"])
            if r["agent"] != "auto":
                r["avoid"] = [agent for agent in r["avoid"] if agent != r["agent"]]
            r.update(loop_deadline_at=order["loop_deadline_at"], loop_scope=order["scope"],
                     loop_token_budget=order["budget"]["max_tokens"],
                     max_seconds=min(int(r.get("max_seconds") or 900), order["budget"]["max_seconds"]))
        if repo:
            r.update(repo=repo, ref="@after")
        try:
            jobs["review"] = submit(root, r)
        except Exception as exc:
            # the author job already exists: record the order (no orphan), then report the failure with the order id
            (_orders_dir(root) / f"{oid}.json").write_text(json.dumps(
                {"schema": "AIYE_ORDER_v0.1", "order_id": oid, "idempotency_key": idem_key, "idempotency_source": idem_source,
                 "created_at": _utc(), "ticket": ticket, "client": common["client"], "repo": repo, "goal": order["goal"],
                 "jobs": jobs, "tests": tests, "fix_cycles": 0, "publish": {"mode": "none"}, "outcome": order.get("outcome"),
                 "partial": f"review submit failed: {type(exc).__name__}: {str(exc)[:200]}"}, ensure_ascii=False, indent=2), encoding="utf-8")
            raise type(exc)(f"{exc} (PARTIAL: order {oid} with author {author_id} was recorded; do not resubmit)") from exc
    record = {"schema": "AIYE_ORDER_v0.1", "order_id": oid, "idempotency_key": idem_key, "idempotency_source": idem_source,
              **{k: common[k] for k in ("swarm_pool", "swarm_brief") if common.get(k)},
              "forecast": forecast, "created_at": _utc(), "ticket": ticket, "client": common["client"],
              "repo": repo, "outcome": order.get("outcome"), "goal": order["goal"],
              "references": order.get("references") or [], "scenarios": order.get("scenarios") or [],
              "acceptance_criteria": order.get("acceptance_criteria") or [],
              "urgency": order.get("urgency"), "deliver_by": order.get("deliver_by"),
              "decision_id": order.get("decision_id"),
              "tests": tests, "fix_cycles": fix_cycles(order) if tests else 0, "jobs": jobs,
              "size_estimate": size_estimate,
              "publish": order.get("publish") or {"mode": "none"},
              "note": "publication (draft PR in the project's own repository) is stage 2: recorded, not yet executed"}
    if loop_engine.loops_enabled() and order.get("loop_deadline_at"):
        record.update(scope=order["scope"], route=order["route"], budget=order["budget"],
                      loop_deadline_at=order["loop_deadline_at"])
    (_orders_dir(root) / f"{oid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def _divert_order_to_plan(root: Path, order: dict[str, Any], oid: str, ticket: str | None,
                          common: dict[str, Any], repo: str | None, size_estimate: dict[str, Any],
                          submit: Callable[[Path, dict[str, Any]], str]) -> dict[str, Any]:
    """Oversized ORDER: do not queue an author. Hand the original goal to executor_plan."""
    import plan
    import executor as ex
    rec_plan = plan.create_plan(root, {
        **{k: order[k] for k in ("swarm_pool", "swarm_brief") if order.get(k)},
        "goal": order["goal"],
        "repo": repo,
        "ref": order.get("ref"),
        "ticket": ticket,
        "client": common.get("client") or "ORDER",
        "urgency": order.get("urgency"),
        "deliver_by": order.get("deliver_by"),
        "decision_id": order.get("decision_id"),
        "references": order.get("references") or [],
        "scenarios": order.get("scenarios") or [],
        "acceptance_criteria": order.get("acceptance_criteria") or [],
    }, submit, GoalRequired)
    # Owner 2026-12-09: the caller already ordered this work, so the hub accepts the plan itself (plan.follow_up), and a failed
    # planner hands the original order back to one ordinary author instead of leaving it dead.
    rec_plan.update(auto_accept=oid, fallback_order=order)
    plan._save(root, rec_plan)
    advice = [{"code": "order_oversized", "level": "warn", "message": size_estimate["reason"],
               "use": "executor_plan"}]
    record = {"schema": "AIYE_ORDER_v0.1", "order_id": oid, "forecast": None, "created_at": _utc(),
              "ticket": ticket, "client": common.get("client") or "ORDER",
              "repo": repo, "outcome": order.get("outcome"), "goal": order["goal"],
              "references": order.get("references") or [], "scenarios": order.get("scenarios") or [],
              "acceptance_criteria": order.get("acceptance_criteria") or [],
              "tests": False, "fix_cycles": 0,
              "jobs": {"author": None, "review": None, "planner": rec_plan["planner_job"]},
              "size_estimate": size_estimate, "advice": advice,
              "diverted_to_plan": rec_plan["plan_id"], "plan_id": rec_plan["plan_id"],
              "planner_job": rec_plan["planner_job"],
              "publish": order.get("publish") or {"mode": "none"},
              "note": "order classified oversized at intake; planner job queued, no author spent"}
    (_orders_dir(root) / f"{oid}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        ex.event(root, "ORDER_DIVERTED_TO_PLAN", rec_plan["planner_job"], order_id=oid,
                 plan_id=rec_plan["plan_id"], reason=size_estimate.get("reason", "")[:300])
    except Exception:  # noqa: BLE001 - a missing event must not hide the diversion
        pass
    return record


# ------------------------------------------------------------------------------------------------ until green (B18)

FIX_CYCLES_DEFAULT = 2
FIX_CYCLES_MAX = 3


def fix_cycles(order: dict[str, Any]) -> int:
    try:
        return max(0, min(FIX_CYCLES_MAX, int(order.get("fix_cycles", FIX_CYCLES_DEFAULT))))
    except (TypeError, ValueError):
        return FIX_CYCLES_DEFAULT


def fix_scope_from(changed: list[str] | None) -> list[str]:
    """Directories (or single files in the repo root) the failed step touched: the fix may edit only there (bug-01MAAAGH280X).
    A global pipeline red outside that area (other services' tests) is a pre-existing failure, not this order's to repair."""
    out: list[str] = []
    for raw in changed or []:
        p = str(raw).replace("\\", "/").strip("/")
        if not p:
            continue
        d = p.rsplit("/", 1)[0] if "/" in p else p
        if d not in out:
            out.append(d)
    if len(out) > 50:  # collapse to the first two path components
        out = list(dict.fromkeys("/".join(d.split("/")[:2]) for d in out))[:50]
    return out


def fix_prompt(rec: dict[str, Any], tests: dict[str, Any], failed_job: str, round_no: int, left: int,
               scope: list[str] | None = None) -> str:
    out = [_brief(rec), f"[HUB: AUTOMATIC FIX, round {round_no}. The tests the HUB ran on the previous step (job {failed_job}) FAILED.",
           "The code of that step is already in your worktree. Make the failing tests pass by fixing the CODE. Do not weaken, skip or delete a test "
           "unless the test itself is wrong, and then say so in your answer. Keep the goal above in mind; do not widen the scope. "
           f"{left} more automatic fix round(s) remain after this one, then a human decides.]", ""]
    if scope:
        out += ["[HUB: EDIT SCOPE. Edit only inside: " + ", ".join(scope) + ". A failing test OUTSIDE these paths was already red before this order "
                "(a baseline failure of other code): do NOT edit it or the code it tests; leave it and say in your answer which failures are not yours. "
                "An edit outside the scope fails the job and a human decides.]", ""]
    for r in tests.get("commands", []):
        if r.get("exit") != 0:
            out += [f"FAILING COMMAND {r.get('name')}: exit {r.get('exit')}", str(r.get("output_tail") or "")[-3500:], ""]
    return chr(10).join(out)


def spawn_fix(root: Path, spec: dict[str, Any], jid: str, tests: Any, submit: Callable[[Path, dict[str, Any]], str],
              read_json: Callable[[Path], Any], write_json: Callable[[Path, Any], None],
              changed_paths: list[str] | None = None) -> str | None:
    """A code step FAILED the hub's tests: queue a fix and move the queued review behind it.
    Call this BEFORE the failed job is marked SUCCEEDED, otherwise the review is already cancelled by the tests gate. Returns the fix job id or None."""
    oid, step = spec.get("order_id"), str(spec.get("step_id") or "")
    left = int(spec.get("fix_cycles_left") or 0)
    review_rework = loop_engine.loops_enabled() and (step.startswith("review-fix-") or spec.get("review_rework_fix"))
    if not oid or not (step == "author" or step.startswith("fix-") or review_rework):
        return None
    if not isinstance(tests, dict) or tests.get("verdict") != "FAIL":
        return None
    path = _orders_dir(root) / f"{oid}.json"
    rec = read_json(path)
    if not isinstance(rec, dict):
        return None
    if review_rework:
        # Review rework and test repairs spend the same order-wide fix budget.
        left = max(0, fix_cycles(rec) - fix_rounds_used(rec))
        failures = [{"id": str(c.get("name") or "test"), "error_class": str(c.get("exit")),
                     "diagnostic": str(c.get("output_tail") or "")} for c in tests.get("commands", []) if c.get("exit") != 0]
        signature = loop_engine.failure_signature("hub-tests", failures)
        state = loop_engine._strict_load(root, oid, "review")
        reason = "UNKNOWN_EVIDENCE" if not signature else None
        reason = reason or ("NO_PROGRESS" if rec.get("last_rework_test_failure") == signature else None)
        reason = reason or ("ROUND_CAP" if left <= 0 else None)
        if reason:
            loop_engine.strict_record(root, state, phase="ESCALATED", reason=reason)
            rec["review_rework_test_escalated"] = reason
            write_json(path, rec)
            return None
        # Test repair is another strict review round. The decision checks phase,
        # measured spend, token and time budgets, and the configured round cap.
        # It also turns an empty diagnostic into UNKNOWN_EVIDENCE.
        state, decision = loop_engine.strict_decide(
            root, oid, "review", jid, failures, jobs_to_reserve=1,
            round_limit=min(3, fix_cycles(rec)))
        if decision != "ENQUEUE":
            rec["review_rework_test_escalated"] = state.get("reason") or decision
            write_json(path, rec)
            return None
        rec["last_rework_test_failure"] = signature
    elif left <= 0:
        return None
    else:
        # The ordinary author/fix -> fix path had no stop rule but the cycle count (2026-12-09, D05): a fix was queued even when the
        # tests failed exactly as before, or without any diagnostic, or after the order had spent its token budget.
        stop = ordinary_fix_stop(root, rec, tests, read_json)
        if stop:
            rec["fix_stopped"] = stop
            write_json(path, rec)
            return None
        rec["last_test_failure"] = _tests_signature(tests)
    n = 1 + sum(1 for k in rec["jobs"] if k.startswith("fix-"))
    fix = {k: spec[k] for k in ("repo", "client", "ticket", "decision_id", "urgency", "deliver_by", "kind", "model_tier") if spec.get(k) is not None}
    # The order's budget follows every fix, not only fixes of a deadline loop (2026-12-09, D03).
    fix.update({k: spec[k] for k in ("loop_scope", "loop_token_budget", "loop_deadline_at", "max_seconds")
                if spec.get(k) is not None})
    at_ceiling = spec.get("model_tier") in ("standard", "premium", "extra")
    fix_scope = list(spec.get("fix_scope") or []) or fix_scope_from(changed_paths)   # inherited, so later rounds cannot widen it
    if fix_scope:
        fix["fix_scope"] = fix_scope
    # An author that the router picked (agent_locked false) gets its fix routed too: a fix pinned to the author's provider died with that
    # provider's 429 and ended the order FIX_FAILED (bug-01MA5KB2NV8N: gemini free quota); auto-routed jobs retry on the next provider.
    fix.update(agent="auto" if (at_ceiling or not spec.get("agent_locked")) else spec["agent"], role="implement", mode="code", allow_edits=True, run_tests=True, ref="@after", after=jid, order_id=oid,
               model_tier="standard" if at_ceiling else spec.get("model_tier", "cheap"),
               avoid=[spec["agent"]] if at_ceiling else [],
               escalation_reason=None,
               step_id=f"fix-{n}", fix_for=jid, fix_cycles_left=left - 1,
               tests_ref=spec.get("tests_ref") or spec.get("ref_sha") or spec.get("ref"),
               purpose=f"Fix after failed hub tests (round {n}): " + str(rec.get("goal") or "")[:150], prompt=fix_prompt(rec, tests, jid, n, left - 1, fix_scope))
    if review_rework:
        fix["review_rework_fix"] = True
    fix_id = submit(root, fix)
    if review_rework:
        loop_engine.strict_record(root, state, pending_source=None,
                                  budget_jobs=list(dict.fromkeys(state.get("budget_jobs", []) + [fix_id])))
    rec["jobs"][f"fix-{n}"] = fix_id
    rec["last_code_step"] = f"fix-{n}"
    review_id = rec["jobs"].get("review")
    if review_id:
        rspec_path = job_folder(root, review_id) / "spec.json"
        rspec, rstatus = read_json(rspec_path), read_json(job_folder(root, review_id) / "status.json") or {}
        # The review's `after` is the author job it was ordered behind, which is the FIRST attempt of the step; the job whose tests failed may be
        # a later retry of it. Compare through the retry lineage (order od-5a549abf67b6, 2026-10-14: author attempt 1 hit a usage limit, attempt 2
        # failed the hub tests, the review still pointed at attempt 1, was not moved behind the fix and was CANCELLED by the tests gate).
        behind = rspec.get("after") if isinstance(rspec, dict) else None
        if behind and rstatus.get("state") == "QUEUED" and (behind == jid or effective_job(root, behind, read_json)[0] == jid):
            rspec["after"] = fix_id
            write_json(rspec_path, rspec)
    write_json(path, rec)
    return fix_id


def _tests_signature(tests: dict[str, Any]) -> str | None:
    failures = [{"id": str(c.get("name") or "test"), "error_class": str(c.get("exit")),
                 "diagnostic": str(c.get("output_tail") or "")} for c in tests.get("commands", []) if c.get("exit") != 0]
    return loop_engine.failure_signature("hub-tests", failures)


def order_tokens(root: Path, rec: dict[str, Any], read_json: Callable[[Path], Any]) -> int:
    """Ordinary tokens (input + output, or the CLI's own figure) measured so far on all jobs of an order; unmeasured jobs add 0."""
    import cost_line
    total = 0
    for jid in dict.fromkeys((rec.get("jobs") or {}).values()):
        r = read_json(job_folder(root, str(jid)) / "receipt.json")
        if isinstance(r, dict):
            # Legacy receipts may retain counters without measurement provenance. They cannot prove a
            # loss-rate target, but must still spend the repair budget rather than buy free retries.
            t = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
            reported = int(t.get("input") or 0) + int(t.get("output") or 0)
            total += max(cost_line.job_cost(r)["ordinary"], reported)
    return total


def ordinary_fix_stop(root: Path, rec: dict[str, Any], tests: dict[str, Any], read_json: Callable[[Path], Any]) -> str | None:
    """Why the next ordinary test-fix must not be queued, or None: the same failure again (NO_PROGRESS), a failure with no
    diagnostic to work from (UNKNOWN_EVIDENCE: a blind fix is a guess), or the order's token budget spent (BUDGET)."""
    signature = _tests_signature(tests)
    if not signature:
        return "UNKNOWN_EVIDENCE"
    if rec.get("last_test_failure") == signature:
        return "NO_PROGRESS"
    limit = (rec.get("budget") or {}).get("max_tokens") if isinstance(rec.get("budget"), dict) else None
    if limit and order_tokens(root, rec, read_json) >= int(limit):
        return "BUDGET"
    return None


def fix_rounds_used(rec: dict[str, Any]) -> int:
    return sum(bool(re.fullmatch(r"(?:fix|review-fix)-\d+", key)) for key in rec.get("jobs", {}))


def clear_rework_test_failure(root: Path, spec: dict[str, Any], tests: Any,
                              read_json: Callable[[Path], Any], write_json: Callable[[Path, Any], None]) -> None:
    if not loop_engine.loops_enabled() or not spec.get("review_rework_fix") or not isinstance(tests, dict) or tests.get("verdict") != "PASS":
        return
    path = _orders_dir(root) / f"{spec['order_id']}.json"
    rec = read_json(path)
    if isinstance(rec, dict) and rec.pop("last_rework_test_failure", None):
        write_json(path, rec)


# A review counts only by its own verdict line (the hub appends verdicts.VERDICT_SUFFIX to every review prompt). Line-anchored on purpose:
# 2026-10-13 (issue #24) an opencode reviewer stopped at "I will plan the review" and its log held only the echoed instruction
# "Last line of output: exactly `REVIEW_VERDICT: PASS` or ..."; a free-text search read that as a verdict, and order_status did not even look.
FINAL_VERDICT_RE = re.compile(r"^[\s>*_`#-]*REVIEW_VERDICT:\s*[*_`]*\s*(PASS|FAIL)\b[*_`.\s]*$", re.I | re.M)
TERMINAL_STATES = ("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED")


def final_review_verdict(text: str) -> str | None:
    """PASS / FAIL from the reviewer's last verdict line, None when there is none (no verdict is never a pass)."""
    found = FINAL_VERDICT_RE.findall(text or "")
    return found[-1].upper() if found else None


def review_verdict_of(root: Path, job_id: str) -> str | None:
    try:
        return final_review_verdict((job_folder(root, job_id) / "stdout.log").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def effective_job(root: Path, job_id: str, read_json: Callable[[Path], Any]) -> tuple[str, int]:
    """The job that finally carries a step after automatic retries (continuation.retry_job chain) and the number of attempts.
    Reports must show this one: before 2026-10-14 plan and order status showed the FIRST attempt, so a step that failed and was then retried
    successfully looked FAILED while its dependents ran correctly from the retry - and chats concluded that dependencies were broken."""
    seen, jid = set(), job_id
    while jid not in seen:
        seen.add(jid)
        nxt = (read_json(job_folder(root, jid) / "continuation.json") or {}).get("retry_job")
        if not nxt:
            break
        jid = nxt
    return jid, len(seen)


def step_view(root: Path, job_id: str, read_json: Callable[[Path], Any]) -> dict[str, Any]:
    eff, attempts = effective_job(root, job_id, read_json)
    folder = job_folder(root, eff)
    import swarm_native
    st = read_json(folder / "status.json") or swarm_native.waiting_state(root,eff)
    receipt = read_json(folder / "receipt.json") or {}
    view = {"job_id": eff, "state": st.get("state", "?"), "reason": st.get("reason") or receipt.get("reason"),
            "evidence": (receipt.get("outcome") or {}).get("evidence"), "quality": receipt.get("quality"),
            "tests": (receipt.get("tests") or {}).get("verdict"), "report": str(folder / "report.md"), "attempts": attempts}
    if eff != job_id:
        view["first_job"] = job_id
    if st.get("state") not in (None, "SUCCEEDED") and (st.get("worker_crashed") or st.get("state") == "FAILED"):
        # issue #61 F22: a report written before the crash may say "REVIEW_VERDICT: PASS"; status.json is the authority.
        # The report stays as provenance but is flagged so nobody reads it as an accepted review.
        view["report_untrusted"] = f"job state is {st.get('state')}" + (" (worker crashed)" if st.get("worker_crashed") else "")
    return view


def _acceptance_blocker(root: Path, order_id: str, rec: dict[str, Any], steps: dict[str, Any]) -> str | None:
    """Criteria that tests cannot check are verified by an audit job (loop engine). Off with AIYE_LOOPS=off: then an order never waits for it."""
    if not loop_engine.loops_enabled() or not rec.get("acceptance_criteria"):
        return None
    verifier = steps.get("verifier")
    if not verifier or verifier["state"] != "SUCCEEDED":
        return "ACCEPTANCE_AUDIT_PENDING"
    if loop_engine._strict_load(root, order_id, "acceptance").get("phase") != "READY_FOR_HUMAN_ACCEPTANCE":
        return "ACCEPTANCE_AUDIT_UNRESOLVED"
    return None


def maybe_salvage_replan(
    root: Path, spec: dict[str, Any], jid: str, status: str, diag: dict[str, Any] | None,
    worktree: str, diff: str, *,
    submit: Callable[[Path, dict[str, Any]], str],
    snapshot_fn: Callable[[Path, str], str],
    child_env: Callable[..., dict[str, str]],
    event: Callable[..., None],
    read_json: Callable[[Path], Any],
    write_json: Callable[[Path, Any], None],
) -> dict[str, Any] | None:
    """After an order author dies on max_turns/timeout with uncommitted work: snapshot, test, replan once.

    A second salvageable failure on the same order records AUTHOR_FAILED_SPLIT_EXHAUSTED
    and does not queue another planner.
    """
    import diagnose as dg
    if not dg.salvageable(diag, spec):
        return None
    if not worktree or not spec.get("repo"):
        return None
    dirty = bool((diff or "").strip())
    if not dirty:
        return None
    oid = spec["order_id"]
    path = _orders_dir(root) / f"{oid}.json"
    rec = read_json(path)
    if not isinstance(rec, dict):
        return None
    if rec.get("salvage_replan"):
        rec["split_exhausted"] = True
        rec["split_exhausted_reason"] = f"second {diag.get('class')} after salvage-and-replan"
        write_json(path, rec)
        event(root, "ORDER_SPLIT_EXHAUSTED", jid, order_id=oid,
              plan_id=(rec.get("salvage_replan") or {}).get("plan_id"),
              diagnosis=diag.get("class"))
        return rec
    sha = ""
    snapshot_error = ""
    try:
        sha = snapshot_fn(Path(worktree), jid) or ""
    except Exception as exc:  # noqa: BLE001 - preserve the author's failure and worktree evidence
        snapshot_error = f"{type(exc).__name__}: {str(exc)[:160]}"
    if not sha:
        failure = {
            "from_job": jid,
            "diagnosis": diag.get("class"),
            "author_state": status,
            "worktree": str(Path(worktree)),
            "error": snapshot_error or "snapshot_commit returned an empty SHA",
            "at": _utc(),
        }
        rec["salvage_snapshot_failed"] = failure
        rec["snapshot_failed"] = failure
        write_json(path, rec)
        folder = job_folder(root, jid)
        receipt = read_json(folder / "receipt.json")
        if isinstance(receipt, dict):
            receipt["salvage_snapshot_failed"] = failure
            write_json(folder / "receipt.json", receipt)
        event(root, "ORDER_SALVAGE_SNAPSHOT_FAILED", jid, order_id=oid,
              worktree=failure["worktree"], error=failure["error"])
        return rec
    rec.pop("salvage_snapshot_failed", None)
    rec.pop("snapshot_failed", None)
    tests: dict[str, Any]
    try:
        tests_source = spec.get("base_sha") or spec.get("ref_sha") or spec.get("ref") or "HEAD"
        plan_cmds = resolve_commands(Path(spec["repo"]), str(tests_source), Path(worktree))
        tests = run_tests(plan_cmds, Path(worktree), child_env({}),
                          job_folder(root, jid) / "salvage-tests.log")
        tests = {**tests, "informational": True}
    except Exception as exc:  # noqa: BLE001 - tests are for information only
        tests = {"verdict": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                 "verified_by_hub": True, "informational": True, "commands": [], "refused": []}
    import plan as plan_mod
    plan_rec = plan_mod.create_plan(root, {
        **{k: rec[k] for k in ("swarm_pool", "swarm_brief") if rec.get(k)},
        "goal": rec["goal"],
        "repo": rec.get("repo") or spec.get("repo"),
        "ref": sha or spec.get("base_sha") or spec.get("ref"),
        "ticket": rec.get("ticket"),
        "client": rec.get("client") or "ORDER",
        "urgency": rec.get("urgency"),
        "deliver_by": rec.get("deliver_by"),
        "decision_id": rec.get("decision_id"),
        "references": rec.get("references") or [],
        "scenarios": rec.get("scenarios") or [],
        "acceptance_criteria": rec.get("acceptance_criteria") or [],
    }, submit, GoalRequired)
    plan_rec["auto_accept"] = oid              # 2026-12-09: the order was already ordered; the hub accepts the plan of the rest
    plan_mod._save(root, plan_rec)
    rec["salvage_replan"] = {
        "plan_id": plan_rec["plan_id"],
        "planner_job": plan_rec["planner_job"],
        "snapshot_sha": sha or None,
        "tests": tests,
        "from_job": jid,
        "diagnosis": diag.get("class"),
        "author_state": status,
        "at": _utc(),
    }
    rec["plan_id"] = plan_rec["plan_id"]
    write_json(path, rec)
    folder = job_folder(root, jid)
    receipt = read_json(folder / "receipt.json")
    if isinstance(receipt, dict) and sha:
        receipt.pop("salvage_snapshot_failed", None)
        outcome = dict(receipt.get("outcome") or {})
        outcome["evidence"] = "COMMITTED_BY_HUB"
        outcome["snapshot_by_hub"] = sha
        receipt["outcome"] = outcome
        receipt["salvage_tests"] = tests
        write_json(folder / "receipt.json", receipt)
    event(root, "ORDER_SALVAGE_REPLAN", jid, order_id=oid, plan_id=plan_rec["plan_id"],
          snapshot_sha=sha, diagnosis=diag.get("class"), tests=tests.get("verdict"))
    return rec


def order_status(root: Path, order_id: str, read_json: Callable[[Path], Any]) -> dict[str, Any]:
    if order_id.startswith("pc-"):
        import pr_continuation
        return pr_continuation.status(root, order_id)
    path = _orders_dir(root) / f"{order_id}.json"
    if not re.fullmatch(r"od-[a-f0-9]{12}", order_id) or not path.exists():
        raise ValueError("unknown order")
    rec = json.loads(path.read_text(encoding="utf-8"))
    jobs = rec["jobs"]
    if not loop_engine.loops_enabled():
        jobs = {name: jid for name, jid in jobs.items()
                if name in ("author", "review", "planner") or re.fullmatch(r"fix-\d+", name)}
        if rec["jobs"].get("review-before-1"):
            jobs["review"] = rec["jobs"]["review-before-1"]
    steps = {name: step_view(root, jid, read_json) for name, jid in jobs.items() if jid}
    extras = {k: rec[k] for k in ("plan_id", "diverted_to_plan", "size_estimate", "salvage_replan",
                                  "salvage_snapshot_failed", "snapshot_failed", "split_exhausted")
              if rec.get(k)}
    if rec.get("salvage_snapshot_failed"):
        failure = rec["salvage_snapshot_failed"]
        return {**{k: rec[k] for k in ("order_id", "ticket", "repo", "outcome", "publish")},
                "verdict": "AUTHOR_FAILED_SNAPSHOT_FAILED",
                "fix_rounds_used": fix_rounds_used(rec) if loop_engine.loops_enabled() else 0,
                "steps": steps, **extras,
                "note": ("the author's uncommitted work could not be saved; no plan was created; "
                         f"the worktree remains at {failure.get('worktree')}")}
    if rec.get("split_exhausted"):
        return {**{k: rec[k] for k in ("order_id", "ticket", "repo", "outcome", "publish")},
                "verdict": "AUTHOR_FAILED_SPLIT_EXHAUSTED", "fix_rounds_used": fix_rounds_used(rec) if loop_engine.loops_enabled() else 0,
                "steps": steps, **extras,
                "note": "a second max_turns/timeout after salvage-and-replan; no further spend"}
    if rec.get("diverted_to_plan"):
        return {**{k: rec[k] for k in ("order_id", "ticket", "repo", "outcome", "publish")},
                "verdict": "DIVERTED_TO_PLAN", "fix_rounds_used": 0, "steps": steps, **extras,
                "note": (rec.get("size_estimate") or {}).get("reason") or "order handed to executor_plan at intake"}
    if rec.get("salvage_replan"):
        return {**{k: rec[k] for k in ("order_id", "ticket", "repo", "outcome", "publish")},
                "verdict": "SPLIT_TO_PLAN", "fix_rounds_used": fix_rounds_used(rec) if loop_engine.loops_enabled() else 0,
                "steps": steps, **extras,
                "note": "author hit max_turns/timeout; hub salvaged the worktree and handed the original goal to executor_plan"}
    terminal = all(s["state"] in TERMINAL_STATES for s in steps.values()) if steps else False
    fixes = [steps[k] for k in sorted((k for k in steps if re.fullmatch(r"fix-\d+", k)), key=lambda k: int(k[4:]))]
    last_code = rec.get("last_code_step") if loop_engine.loops_enabled() else None
    if last_code not in steps:
        last_code = list((k for k in steps if re.fullmatch(r"(?:fix|review-fix)-\d+", k)))[-1:] or ["author"]
        last_code = last_code[0]
    a, r = steps[last_code], steps.get("review")
    if r and r["state"] == "SUCCEEDED":
        r["verdict"] = review_verdict_of(root, r["job_id"])
        if loop_engine.loops_enabled() and r["verdict"] == "FAIL":
            import verdicts
            try:
                answer = (job_folder(root, r["job_id"]) / "stdout.log").read_text(encoding="utf-8", errors="replace")
            except OSError:
                answer = ""
            if verdicts.invalid_review(answer):
                r["verdict"] = "REVIEW_INVALID"
    if not terminal:
        verdict = "RUNNING"
    elif steps["author"]["state"] != "SUCCEEDED":
        verdict = "AUTHOR_FAILED"
    elif loop_engine.loops_enabled() and rec.get("review_rework_test_escalated"):
        verdict = "ESCALATED"
    elif a["state"] != "SUCCEEDED":
        verdict = "FIX_FAILED"
    elif a["tests"] == "FAIL":
        verdict = "TESTS_FAILED"
    elif rec.get("tests") and a["tests"] != "PASS":
        verdict = "TESTS_NOT_RUN"           # tests were ordered; NO_TESTS_DECLARED / ERROR / missing is no evidence, not a pass
    elif r and r["state"] != "SUCCEEDED":
        verdict = "REVIEW_NOT_DONE"
    elif loop_engine.loops_enabled() and loop_engine._strict_load(root, order_id, "review").get("phase") == "ESCALATED":
        verdict = "ESCALATED"               # the review-rework loop ran out of rounds (or hit a stop rule): the owner decides
    elif r and r.get("verdict") == "FAIL":
        verdict = "REVIEW_FAILED"
    elif r and r.get("verdict") == "REVIEW_INVALID":
        verdict = "REVIEW_INVALID"
    elif r and r.get("verdict") != "PASS":
        verdict = "REVIEW_NOT_STRUCTURED"   # the reviewer finished without a verdict line: its answer is not evidence
    elif _acceptance_blocker(root, order_id, rec, steps):
        verdict = _acceptance_blocker(root, order_id, rec, steps)
    elif a["evidence"] in ("COMMITTED", "COMMITTED_BY_HUB") or a["evidence"] == "ANSWER_ONLY":
        verdict = "READY_FOR_HUMAN_ACCEPTANCE"
    else:
        verdict = "NEEDS_ATTENTION"
    return {**{k: rec[k] for k in ("order_id", "ticket", "repo", "outcome", "publish")}, "verdict": verdict,
            "fix_rounds_used": fix_rounds_used(rec) if loop_engine.loops_enabled() else len(fixes), "steps": steps,
            **extras,
            "note": "READY_FOR_HUMAN_ACCEPTANCE is not acceptance: tests were run by the hub, the reviewer's verdict line said PASS; the owner decides"}
