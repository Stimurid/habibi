"""The owner's view and decisions for the hub's self-repair cases (evolution_cycle), shown on the dashboard.

Why (owner 2026-10-13): the evolution cycle ran in the dark - nobody knew what happened inside, so nothing happened. This module only READS the
cycle's cases and offers the two decisions the cycle leaves to the owner; it never repairs anything itself.

  ready      ADMISSION_PENDING: a repair candidate whose branch passed the hub's independent tests and was read back into Proteus.
             Buttons: MERGE (accept) or REJECT (roll back = discard the candidate).
  attention  NEEDS_REVIEW / NEEDS_AUTHORITY: the cycle stopped and wants a human look.
  working    the cases still moving through the cycle.

MERGE = `git merge --no-ff <verified sha>` into the hub repo on its main branch (refused if the repo is on another branch, the merge is not clean, or
the working tree has uncommitted changes to the same files), then the supervisor restarts itself when it is idle (an orderly stop.request, the
watchdog starts it again within 3 minutes), and once the running supervisor contains that SHA the cycle's own admit() gate closes the case.
REJECT never touches git: the branch stays for the record, the case is closed as OWNER_REJECTED and the cycle will not touch it again.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import evolution_cycle as ec

WORKING = {"OBSERVED", "TRIAGED", "TRIAGE_PENDING", "INVESTIGATING", "REPAIR_PROPOSED", "REPAIR_RUNNING", "REWORK", "VERIFYING",
           "VERIFIED_CANDIDATE", "PROTEUS_PENDING"}
ATTENTION = {"NEEDS_REVIEW", "NEEDS_AUTHORITY"}
READY = {"ADMISSION_PENDING"}
LABEL = {
    "OBSERVED": "сбой замечен, разбор не начат", "TRIAGED": "разобран", "TRIAGE_PENDING": "ждёт разбора", "INVESTIGATING": "расследуется",
    "REPAIR_PROPOSED": "ремонт предложен", "REPAIR_RUNNING": "ремонт пишется", "REWORK": "доработка", "VERIFYING": "проверяется тестами",
    "VERIFIED_CANDIDATE": "проверен, запись в Proteus", "PROTEUS_PENDING": "запись в Proteus", "ADMISSION_PENDING": "ждёт твоего решения",
    "NEEDS_REVIEW": "нужен твой взгляд", "NEEDS_AUTHORITY": "нужно разрешение владельца", "AUTO_CLOSED": "закрыт сам: уже исправлено", "MYSTERY_KEPT": "в коллекции мистического",
}
REASON = {
    "investigation_incomplete": "расследование не дало внятного ответа", "repair_intake_failed": "не удалось поставить ремонт",
    "rework_dispatch_failed": "не удалось поставить доработку", "three_repair_attempts_exhausted": "три попытки ремонта не прошли тесты",
    "repair_attempts_exhausted": "попытки ремонта исчерпаны (лимит)", "case_token_cap_exceeded": "дело выбрало лимит токенов за сутки",
    "case_job_cap_exceeded": "дело выбрало лимит запусков за сутки",
    "permission_or_safety_gate":"ремонт запрещён правилами безопасности", "cross_project_repair": "ремонт в чужом проекте",
    "two_repair_attempts_exhausted": "две попытки ремонта не прошли — нужен владелец",
    "case_token_budget_exhausted": "кейс уже потратил суточный лимит токенов",
}
FLAG = "restart-after-merge.flag"


class RepairError(ValueError):
    pass


def _git(repo: str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=ec.NO_WINDOW)


def _diffstat(case: dict[str, Any]) -> str | None:
    proof = case.get("verification") or {}
    base, sha = proof.get("base_sha"), proof.get("result_sha")
    if not (base and sha and case.get("repo")):
        return None
    out = _git(case["repo"], "diff", "--shortstat", base, sha)
    return out.stdout.strip() or None if out.returncode == 0 else None


def _card(root: Path, case: dict[str, Any]) -> dict[str, Any]:
    """What the owner needs to decide a case that wants a look: what broke, what the cycle did, how it ended. Never raw logs of sensitive cases."""
    timeline = [{"at": e.get("at"), "what": LABEL.get(e.get("phase"), e.get("phase")),
                 "why": REASON.get(e.get("reason_code"), e.get("reason_code")) or ""} for e in (case.get("history") or [])]
    tail = ""
    inv = case.get("investigation_job")
    if inv and not case.get("sensitive"):
        try:
            tail = (Path(root) / "jobs" / str(inv) / "stdout.log").read_text(encoding="utf-8", errors="replace")[-700:].strip()
        except OSError:
            tail = ""
    return {"source": {"job": case.get("source_job"), "role": case.get("source_role"), "model": case.get("model"), "provider": case.get("provider"),
                       "outcome": case.get("outcome"), "attempt": case.get("attempt"), "retry_of": case.get("retry_of"), "created_at": case.get("created_at")},
            "timeline": timeline, "investigation_job": inv, "investigation_tail": tail, "sensitive": bool(case.get("sensitive"))}


def _row(root: Path, case: dict[str, Any]) -> dict[str, Any]:
    proof = case.get("verification") or {}
    last = (case.get("history") or [{}])[-1]
    extra = _card(root, case) if case["phase"] in ATTENTION else {}
    return {**extra, "case_id": case["case_id"], "ticket": case.get("ticket") or "", "source_job": case.get("source_job"),
            "failure_class": case.get("failure_class"), "phase": case["phase"], "label": LABEL.get(case["phase"], case["phase"]),
            "reason": REASON.get(last.get("reason_code"), last.get("reason_code")), "hypotheses": (case.get("hypotheses") or [])[:3],
            "proposal": (case.get("proposal") or {}), "repair_job": case.get("repair_job"), "cycles": case.get("repair_cycles"),
            "tests": proof.get("status"), "result_sha": proof.get("result_sha"), "changed": proof.get("changed"),
            "diffstat": _diffstat(case) if case["phase"] in READY else None, "merged": bool(case.get("owner_merge")),
            "updated_at": case.get("updated_at")}


def view(root: Path) -> dict[str, Any]:
    ready: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []
    working: list[dict[str, Any]] = []
    closed = 0
    for case in sorted(ec.all_cases(root), key=lambda c: c.get("updated_at", ""), reverse=True):
        ph = case["phase"]
        if ph in READY:
            ready.append(_row(root, case))
        elif ph in ATTENTION:
            attention.append(_row(root, case))
        elif ph in WORKING:
            working.append(_row(root, case))
        else:
            closed += 1
    auto = [c for c in ec.all_cases(root) if c["phase"] == "AUTO_CLOSED"]
    return {"ready": ready, "attention": attention[:6], "working": working[:6], "closed": closed,
            "attention_total": len(attention), "working_total": len(working), "auto_closed_total": len(auto),
            "mystery_total": sum(1 for c in ec.all_cases(root) if c["phase"] == "MYSTERY_KEPT"),
            "auto_closed": [{"case_id": c["case_id"], "ticket": c.get("ticket") or c.get("source_job"), **(c.get("auto_close") or {})} for c in auto[-5:]]}


def reject(root: Path, cid: str, by: str) -> dict[str, Any]:
    with ec.LOCK:
        case = ec.read(ec.case_path(root, cid))
        if case["phase"] not in READY | ATTENTION | WORKING:
            raise RepairError(f"case is {case['phase']}: nothing to reject")
        case["owner_decision"] = {"action": "reject", "by": by[:80], "at": ec.utc(), "was": case["phase"]}
        ec.transition(root, case, "OWNER_REJECTED", reason_code="owner_rejected")
        return case


def retry(root: Path, cid: str, by: str) -> dict[str, Any]:
    """Only for a case that stopped for a human look: send it back to triage, the cycle starts a fresh investigation (costs one model job)."""
    with ec.LOCK:
        case = ec.read(ec.case_path(root, cid))
        if case["phase"] not in ATTENTION:
            raise RepairError(f"case is {case['phase']}: only a case waiting for a look can be investigated again")
        case["owner_decision"] = {"action": "retry", "by": by[:80], "at": ec.utc(), "was": case["phase"]}
        ec.transition(root, case, "TRIAGE_PENDING", reason_code="owner_retry")
        return case


def keep_mystery(root: Path, cid: str, by: str, note: str = "") -> dict[str, Any]:
    """The owner's 'collection of the mysterious': a failure nobody can explain yet is kept on purpose (not re-investigated, not forgotten); the cycle never touches it."""
    with ec.LOCK:
        case = ec.read(ec.case_path(root, cid))
        case["owner_decision"] = {"action": "keep_mystery", "by": by[:80], "at": ec.utc(), "was": case["phase"], "note": note[:200]}
        ec.transition(root, case, "MYSTERY_KEPT", reason_code="owner_keeps_mystery")
        return case


def retry_incomplete(root: Path, by: str) -> list[str]:
    """Send every case that stopped for lack of an answer back to triage (the investigator now gets the evidence). Used once after that fix."""
    moved = []
    for case in ec.all_cases(root):
        last = (case.get("history") or [{}])[-1]
        if case["phase"] in ATTENTION and last.get("reason_code") == "investigation_incomplete":
            retry(root, case["case_id"], by)
            moved.append(case["case_id"])
    return moved


def merge(root: Path, cid: str, by: str) -> dict[str, Any]:
    with ec.LOCK:
        case = ec.read(ec.case_path(root, cid))
        proof = case.get("verification") or {}
        sha, repo = proof.get("result_sha"), case.get("repo")
        if case["phase"] != "ADMISSION_PENDING" or proof.get("status") != "PASS" or not sha:
            raise RepairError("only a candidate that passed the independent tests and is ADMISSION_PENDING can be merged")
        if case.get("owner_merge"):
            raise RepairError("already merged; waiting for the hub restart")
        if not ec.allowed_repo(repo):
            raise RepairError("the case's repository is not the hub's own repository")
        branch = _git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        if branch not in ("main", "master"):
            raise RepairError(f"the hub repository is on '{branch}', not on main: refusing to merge there")
        dirty = {line[3:].strip().strip('"') for line in _git(repo, "status", "--porcelain").stdout.splitlines()}
        clash = sorted(dirty & set(proof.get("changed") or []))
        if clash:
            raise RepairError("uncommitted changes in files the repair touches: " + ", ".join(clash[:5]))
        done = _git(repo, "merge", "--no-ff", "-m", f"evolution: accept repair {cid} (owner)", sha, timeout=60)
        if done.returncode:
            _git(repo, "merge", "--abort")
            raise RepairError("the merge is not clean, nothing changed: " + (done.stderr or done.stdout)[-200:])
        merged = _git(repo, "rev-parse", "HEAD").stdout.strip()
        case["owner_merge"] = {"by": by[:80], "at": ec.utc(), "verified_sha": sha, "merge_commit": merged}
        ec.transition(root, case, "ADMISSION_PENDING", reason_code="owner_merged", result_sha=sha)
        (Path(root) / FLAG).write_text(ec.utc(), encoding="utf-8")
        return case


def finish(root: Path) -> list[str]:
    """Close merged cases through the cycle's own gate once the running supervisor contains the merged SHA."""
    closed = []
    for case in ec.all_cases(root):
        om = case.get("owner_merge")
        if case["phase"] == "ADMISSION_PENDING" and om:
            try:
                ec.admit(root, case["case_id"], verified_sha=om["verified_sha"], owner_approved=True)
                closed.append(case["case_id"])
            except (RuntimeError, ValueError, PermissionError):
                pass                                        # the supervisor has not been restarted onto it yet
    return closed


def restart_if_due(root: Path, running_jobs: int) -> bool:
    """After a merge, ask for an orderly stop once nothing is running; the watchdog starts the supervisor again within 3 minutes."""
    flag = Path(root) / FLAG
    if flag.exists() and running_jobs == 0:
        (Path(root) / "stop.request").write_text(ec.utc(), encoding="utf-8")
        flag.unlink(missing_ok=True)
        return True
    return False
