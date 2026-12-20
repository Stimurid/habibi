from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .ledger import append_event
from .planner import gate, plan, stable_hash, utc_now


class AdapterDisabled(RuntimeError):
    pass


class UnsafeAction(RuntimeError):
    pass


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _has_reparse_component(root: Path, candidate: Path) -> bool:
    """Reject symlinks, junctions and Windows reparse points, even when they resolve inside."""
    root = root.absolute()
    candidate = candidate.absolute()
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in (Path(), *[Path(p) for p in relative.parts]):
        current = current / part
        if not current.exists() and current != candidate:
            continue
        try:
            stat = current.lstat()
        except FileNotFoundError:
            continue
        if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
            return True
        if getattr(stat, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            return True
    return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _operation_seen(ledger: Path, operation_id: str) -> bool:
    if not ledger.exists():
        return False
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if (event.get("payload") or {}).get("operation_id") == operation_id:
            return True
    return False


def execute_planned_action(task: dict[str, Any], decision: dict[str, Any], config: dict[str, Any],
                           ledger: Path) -> dict[str, Any]:
    selected = decision.get("selected")
    if not selected:
        raise UnsafeAction("no confident selection to execute")
    if decision.get("input_hash") != stable_hash(task):
        raise UnsafeAction("task changed after planning")
    alt = next((a for a in task["alternatives"] if a["id"] == selected["id"]), None)
    if not alt or selected.get("alternative_hash") != stable_hash(alt):
        raise UnsafeAction("selected alternative changed after planning")
    gate_result = gate(alt, task)
    if not gate_result.eligible:
        raise UnsafeAction("selected alternative no longer passes permission, safety, quality, and participation gates")
    fresh = plan(task, hook="pre_execution_recheck")
    fresh_selected = fresh.get("selected")
    if (fresh.get("status") != "RECOMMEND" or not fresh_selected
            or fresh_selected.get("id") != selected.get("id")
            or fresh_selected.get("alternative_hash") != selected.get("alternative_hash")):
        raise UnsafeAction("provided decision does not match a fresh planner decision")
    action = alt.get("action") or {}
    if action.get("kind") != "local_copy":
        raise UnsafeAction("only local_copy is implemented in v0.1")
    root = Path(config["sandbox_root"]).absolute()
    source_raw, destination_raw = Path(action["source"]), Path(action["destination"])
    if source_raw.is_absolute() or destination_raw.is_absolute():
        raise UnsafeAction("absolute action paths are forbidden")
    source = (root / source_raw).absolute()
    destination = (root / destination_raw).absolute()
    if not _inside(root, source) or not _inside(root, destination):
        raise UnsafeAction("action escapes sandbox_root")
    if (_has_reparse_component(root, source)
            or _has_reparse_component(root, destination.parent)
            or _has_reparse_component(root, destination)):
        raise UnsafeAction("symlink, junction, or reparse component is forbidden")
    if not source.is_file():
        raise UnsafeAction("source is not a regular file")
    source_hash_before = _sha256(source)
    expected_source_hash = action.get("expected_source_sha256")
    if not expected_source_hash or source_hash_before != expected_source_hash:
        raise UnsafeAction("source content is not bound to the planned action")
    operation_id = "copy-" + stable_hash({
        "task_id": task["task_id"],
        "alternative_hash": selected["alternative_hash"],
        "sandbox_root": str(root.resolve()),
        "source_sha256": source_hash_before,
        "destination": str(destination),
    })[:24]
    if _operation_seen(ledger, operation_id):
        raise UnsafeAction("operation already has a trace; automatic replay is forbidden pending reconciliation")
    if destination.exists():
        raise UnsafeAction("destination already exists; overwrite is forbidden")
    destination.parent.mkdir(parents=True, exist_ok=True)
    started_at = utc_now()
    append_event(ledger, "ACTION_STARTED", {
        "operation_id": operation_id,
        "task_id": task["task_id"],
        "planned_alternative_hash": selected["alternative_hash"],
        "source_sha256_expected": expected_source_hash,
        "sandbox_root": str(root.resolve()),
        "destination": str(destination),
    })
    started = time.perf_counter()
    side_effect_completed = False
    try:
        source_before = source.stat()
        source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        destination_fd = -1
        try:
            source_opened = os.fstat(source_fd)
            if ((source_opened.st_dev, source_opened.st_ino, source_opened.st_size)
                    != (source_before.st_dev, source_before.st_ino, source_before.st_size)):
                raise UnsafeAction("source changed between validation and open")
            try:
                destination_fd = os.open(
                    destination,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                )
            except FileExistsError as exc:
                raise UnsafeAction("destination was created concurrently; overwrite refused") from exc
            with os.fdopen(source_fd, "rb", closefd=False) as source_handle, \
                    os.fdopen(destination_fd, "wb", closefd=False) as destination_handle:
                shutil.copyfileobj(source_handle, destination_handle, length=65536)
                destination_handle.flush()
                os.fsync(destination_fd)
            side_effect_completed = True
        finally:
            os.close(source_fd)
            if destination_fd >= 0:
                os.close(destination_fd)
        elapsed = time.perf_counter() - started
        source_hash, destination_hash = _sha256(source), _sha256(destination)
        execution = {
            "operation_id": operation_id,
            "action": "local_copy",
            "status": "VERIFIED" if source_hash == destination_hash else "FAILED_VERIFICATION",
            "started_at": started_at,
            "active_seconds_actual": elapsed,
            "measurement_scope": "filesystem copy call only",
            "user_attention_min_actual": 0,
            "user_actions_actual": 0,
            "user_switches_actual": 0,
            "cognitive_load_actual": "none_observed_for_copy_call",
            "source": str(source),
            "destination": str(destination),
            "source_sha256": source_hash,
            "destination_sha256": destination_hash,
            "quality_actual": 1.0 if source_hash == destination_hash else 0.0,
            "evidence": "content_sha256_equality",
            "planned_alternative_hash": selected["alternative_hash"],
        }
        append_event(ledger, "ACTION_EXECUTED", execution)
        return execution
    except Exception as exc:
        event_type = "ACTION_UNCERTAIN" if side_effect_completed else "ACTION_FAILED"
        try:
            append_event(ledger, event_type, {"operation_id": operation_id,
                                              "error_type": type(exc).__name__,
                                              "automatic_replay_allowed": False})
        except Exception:
            pass
        raise


def run_adapter(task: dict[str, Any], config: dict[str, Any], *, execute_safe: bool = False) -> dict[str, Any]:
    if not config.get("enabled", True):
        raise AdapterDisabled("adapter is disabled by configuration")
    ledger = Path(config["ledger_path"])
    decision = plan(task, hook=config.get("hook", "before_user_assignment"))
    append_event(ledger, "PLANNER_INVOKED", {"task_id": task.get("task_id"),
                                               "invocation_id": decision.get("invocation_id")})
    append_event(ledger, "DECISION_RECORDED", decision)
    result: dict[str, Any] = {"decision": decision, "execution": None}
    if not execute_safe:
        result["adapter_mode"] = "recommendation_only"
        return result
    if not config.get("allow_explicit_safe_execution", False):
        raise UnsafeAction("explicit safe execution is disabled")
    result["execution"] = execute_planned_action(task, decision, config, ledger)
    result["adapter_mode"] = "explicit_safe_action"
    return result

