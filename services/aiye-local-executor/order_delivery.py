"""Receipt-bound publication of a completed Hub order without touching its canonical checkout.

The executor deliberately develops in disposable worktrees. This module closes that lifecycle after the Hub's
tests and independent review have passed: publish the exact receipt commit to its work branch, fast-forward the
named remote target without force, verify the remote, and remove only the disposable worktree/ref.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


ORDER_RE = re.compile(r"od-[0-9a-f]{12}")
SHA_RE = re.compile(r"[0-9a-f]{40,64}")
REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,150}")


class DeliveryError(RuntimeError):
    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DeliveryError("MISSING_RECEIPT", str(path)) from exc
    except (OSError, ValueError) as exc:
        raise DeliveryError("UNREADABLE_RECEIPT", f"{path}: {exc}") from exc
    if not isinstance(value, dict):
        raise DeliveryError("BAD_RECEIPT", str(path))
    return value


def _write_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if check and proc.returncode:
        raise DeliveryError("GIT_FAILED", f"git {' '.join(args[:3])}: {output[-1200:]}")
    return output


def _valid_ref(value: str) -> str:
    ref = str(value or "").strip()
    if (not REF_RE.fullmatch(ref) or ref.startswith("refs/") or ref.endswith("/") or "//" in ref
            or ".." in ref or "@{" in ref or ref.endswith(".lock")):
        raise DeliveryError("BAD_TARGET_REF", ref)
    return ref


def _final_code_job(root: Path, order: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    selected: tuple[str, dict[str, Any], dict[str, Any]] | None = None
    for _step, job_id in (order.get("jobs") or {}).items():
        if not isinstance(job_id, str) or not job_id.startswith("jx-"):
            continue
        folder = root / "jobs" / job_id
        try:
            spec, receipt = _read(folder / "spec.json"), _read(folder / "receipt.json")
        except DeliveryError:
            continue
        if spec.get("mode") == "code" and receipt.get("state") == "SUCCEEDED":
            selected = job_id, spec, receipt
    if selected is None:
        raise DeliveryError("NO_SUCCESSFUL_CODE_STEP", "the order has no successful code receipt")
    return selected


def deliver(
    root: Path,
    order_id: str,
    target_ref: str,
    owner_approved_by: str,
    reason: str,
    *,
    cleanup: bool = True,
    order_status: Callable[[Path, str, Callable[[Path], Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Publish the exact accepted order commit and return a durable, idempotent receipt."""
    if not ORDER_RE.fullmatch(str(order_id or "")):
        raise DeliveryError("BAD_ORDER_ID", str(order_id))
    target = _valid_ref(target_ref)
    approved = str(owner_approved_by or "").strip()
    why = str(reason or "").strip()
    if len(approved) < 2 or len(why) < 12:
        raise DeliveryError("OWNER_APPROVAL_REQUIRED", "give owner_approved_by and a specific reason")

    order = _read(root / "orders" / f"{order_id}.json")
    status = order_status(root, order_id, lambda p: _read(p))
    if status.get("verdict") != "READY_FOR_HUMAN_ACCEPTANCE":
        raise DeliveryError("ORDER_NOT_ACCEPTABLE", str(status.get("verdict") or "UNKNOWN"))

    job_id, spec, job_receipt = _final_code_job(root, order)
    import project_registry
    project = project_registry.checkout_identity(spec.get("repo")) or {}
    if spec.get("project_work_ticket_prefix") or project.get("work_ticket_prefix"):
        base = str(project.get("default_ref") or spec.get("project_pr_base") or "the default branch")
        raise DeliveryError("PROJECT_PR_ONLY", f"open a reviewed pull request against {base}; no branch was pushed")
    outcome = job_receipt.get("outcome") or {}
    commit = str(outcome.get("head_end") or "")
    if outcome.get("evidence") not in ("COMMITTED", "COMMITTED_BY_HUB") or not SHA_RE.fullmatch(commit):
        raise DeliveryError("NO_COMMITTED_DELIVERABLE", job_id)
    repo = Path(str(spec.get("repo") or "")).resolve()
    if not (repo / ".git").exists():
        raise DeliveryError("REPOSITORY_NOT_FOUND", str(repo))

    receipt_key = hashlib.sha256(f"{order_id}\0{target}".encode()).hexdigest()[:20]
    receipt_path = root / "deliveries" / f"{order_id}-{receipt_key}.json"
    if receipt_path.exists():
        previous = _read(receipt_path)
        if previous.get("commit") != commit:
            raise DeliveryError("DELIVERY_RECEIPT_CONFLICT", str(receipt_path))
        return {**previous, "duplicate_reused": True}

    _git(repo, "cat-file", "-e", f"{commit}^{{commit}}")
    base = str(outcome.get("head_start") or spec.get("base_sha") or "")
    if SHA_RE.fullmatch(base):
        ancestor = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", base, commit]).returncode
        if ancestor:
            raise DeliveryError("DELIVERABLE_NOT_DESCENDED_FROM_BASE", f"{base[:12]} -> {commit[:12]}")

    _git(repo, "fetch", "--no-tags", "origin", target)
    remote_before = _git(repo, "rev-parse", f"refs/remotes/origin/{target}").splitlines()[-1].strip()
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", remote_before, commit]).returncode:
        raise DeliveryError("NON_FAST_FORWARD", f"origin/{target}={remote_before[:12]} is not an ancestor of {commit[:12]}")

    branch = str(job_receipt.get("git_branch") or f"aiye/exec-{job_id.removeprefix('jx-')}")
    branch = _valid_ref(branch)
    push_branch = _git(repo, "push", "--porcelain", "origin", f"{commit}:refs/heads/{branch}")
    push_target = _git(repo, "push", "--porcelain", "origin", f"{commit}:refs/heads/{target}")
    _git(repo, "fetch", "--no-tags", "origin", target)
    remote_after = _git(repo, "rev-parse", f"refs/remotes/origin/{target}").splitlines()[-1].strip()
    if remote_after != commit:
        raise DeliveryError("REMOTE_VERIFY_FAILED", f"expected {commit}, got {remote_after}")

    warnings: list[str] = []
    cleaned: list[str] = []
    if cleanup and branch != target:
        try:
            _git(repo, "push", "--porcelain", "origin", "--delete", branch)
            cleaned.append("remote_work_branch")
        except DeliveryError as exc:
            warnings.append(str(exc))

        workspace = Path(str(job_receipt.get("workspace") or ""))
        allowed_root = (root / "worktrees").resolve()
        try:
            resolved_workspace = workspace.resolve()
            in_root = resolved_workspace.is_relative_to(allowed_root)
        except (OSError, ValueError):
            in_root = False
        if workspace and in_root and workspace.exists():
            try:
                if _git(workspace, "status", "--porcelain"):
                    warnings.append(f"LOCAL_WORKTREE_DIRTY: {workspace}")
                else:
                    _git(repo, "worktree", "remove", str(workspace))
                    cleaned.append("local_worktree")
                    local_ref = f"refs/heads/{branch}"
                    local_value = _git(repo, "rev-parse", "--verify", local_ref, check=False).splitlines()
                    if local_value and local_value[-1].strip() == commit:
                        _git(repo, "update-ref", "-d", local_ref, commit)
                        cleaned.append("local_work_branch")
            except DeliveryError as exc:
                warnings.append(str(exc))

    result = {
        "ok": True,
        "schema": "AIYE_ORDER_DELIVERY_v0.1",
        "order_id": order_id,
        "job_id": job_id,
        "commit": commit,
        "target_ref": target,
        "remote_before": remote_before,
        "remote_after": remote_after,
        "work_branch": branch,
        "owner_approved_by": approved,
        "reason": why,
        "delivered_at": _utc(),
        "push_branch": push_branch[-1200:],
        "push_target": push_target[-1200:],
        "cleanup": cleaned,
        "warnings": warnings,
        "canonical_checkout_untouched": True,
        "duplicate_reused": False,
    }
    _write_atomic(receipt_path, result)
    return result
