"""Order-level extras the CALLER may add to a job: reasoning effort and required artifacts.

1. Reasoning effort (`--effort low|medium|high|xhigh|max`).  The hub used to pass no effort to any CLI: Codex ran on the
   `model_reasoning_effort` of its config.toml (medium), Claude on the CLI default.  Now a job may ask for one.  Verified
   2026-11-25 against the installed CLIs: `claude` 2.1.314 has `--effort <level>` (low, medium, high, xhigh, max); `codex`
   0.157.1 takes `-c model_reasoning_effort="<v>"` (documented values minimal|low|medium|high|xhigh; `max` is sent as `xhigh`).
   Every other agent has no such switch: the job still runs, and the receipt says `effort_applied: false` and why.
   Without `--effort` nothing changes (the CLI default stays).

2. Required artifacts (`--require-artifact PATH_OR_GLOB`, `--require-section "Heading"`).  A deterministic judge step with no
   model call: after the agent has finished, files that must exist (non-empty) in the job workspace and headings that must be
   present (with some text under them) in the answer.  Anything missing turns the job into FAILED /
   REQUIRED_ARTIFACT_MISSING, so `--after` dependents are cancelled the way they are for any failed parent.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

EFFORTS = ("low", "medium", "high", "xhigh", "max")
EXPENSIVE_EFFORTS = ("high", "xhigh", "max")
MISSING_CODE = "REQUIRED_ARTIFACT_MISSING"
MAX_ITEMS = 32
MAX_TEXT_BYTES = 2_000_000


def normalize_effort(raw: Any) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    value = str(raw).strip().lower()
    if value not in EFFORTS:
        raise ValueError("effort must be one of: " + ", ".join(EFFORTS))
    return value


def effort_plan(agent: str, effort: str | None, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """What the hub does with the requested effort for this agent: {requested, applied, argv, reason}.

    `applied` is the value actually passed (or None); `argv` the extra CLI arguments."""
    plan: dict[str, Any] = {"requested": effort, "applied": None, "applied_flag": False, "argv": [], "reason": None}
    if not effort:
        return plan
    if agent == "claude":
        # miniagents and direct (API-only) runs never reach the CLI; those are handled by the caller
        plan.update(applied=effort, applied_flag=True, argv=["--effort", effort])
    elif agent in ("codex", "codex2"):
        value = "xhigh" if effort == "max" else effort
        plan.update(applied=value, applied_flag=True, argv=["-c", f'model_reasoning_effort="{value}"'],
                    reason=("max has no Codex level; sent as xhigh" if effort == "max" else None))
    else:
        plan["reason"] = f"agent {agent} has no reasoning-effort switch"
    return plan


def normalize_list(raw: Any, name: str, *, paths: bool = False) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError(f"{name} must be a list of non-empty strings")
    out: list[str] = []
    for item in raw:
        item = item.strip()
        if paths:
            parts = re.split(r"[\\/]", item)
            if ".." in parts:
                raise ValueError(f"{name}: '..' is not allowed in {item!r} (the check looks only inside the job workspace)")
        if item not in out:
            out.append(item)
    return out[:MAX_ITEMS] or None


def _resolve(pattern: str, workspace: Path) -> list[Path]:
    path = Path(pattern)
    if path.is_absolute():
        return [path] if path.is_file() else []
    return [p for p in workspace.glob(pattern) if p.is_file()]


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes()[:MAX_TEXT_BYTES].decode("utf-8", errors="replace")
    except OSError:
        return ""


def _section_present(text: str, title: str) -> bool:
    """A line that IS the heading (markdown `#`, `**bold**`, or `Title:`), with at least one non-blank line after it
    before the next markdown heading."""
    want = re.sub(r"\s+", " ", title.strip().strip("#").strip().strip(":").strip("*").strip()).casefold()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        head = re.sub(r"^\s{0,3}#{1,6}\s*", "", line).strip()
        head = re.sub(r"^[*_]{1,3}(.*?)[*_]{1,3}\s*:?$", r"\1", head).strip().rstrip(":").strip()
        head = re.sub(r"\s+", " ", head).casefold()
        if head != want:
            continue
        for follow in lines[i + 1:]:
            if re.match(r"^\s{0,3}#{1,6}\s", follow):
                break
            if follow.strip() and not re.fullmatch(r"[-=_*\s]+", follow):
                return True
    return False


def missing_required(spec: dict[str, Any], folder: Path, worktree: str, answer_text: str = "") -> list[str]:
    """Items from `required_artifacts` / `required_sections` that are absent. Empty list = satisfied or not asked."""
    if os.environ.get("AIYE_REQUIRE_ARTIFACTS", "on").lower() == "off":
        return []
    artifacts = spec.get("required_artifacts") or []
    sections = spec.get("required_sections") or []
    if not artifacts and not sections:
        return []
    workspace = Path(worktree) if worktree else folder / "workspace"
    missing: list[str] = []
    file_texts: list[str] = []
    for pat in artifacts:
        try:
            hits = _resolve(pat, workspace)
        except (OSError, ValueError, NotImplementedError):
            hits = []
        good = [p for p in hits if p.stat().st_size > 0]
        if not good:
            missing.append(f"artifact:{pat}" + (" (empty)" if hits else ""))
        else:
            file_texts += [_read_text(p) for p in good if p.suffix.lower() in (".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".html")]
    for title in sections:
        if not any(_section_present(t, title) for t in [answer_text, *file_texts] if t):
            missing.append(f"section:{title}")
    return missing


def missing_reason(missing: list[str]) -> str:
    return f"{MISSING_CODE}: missing " + ", ".join(missing[:12]) + (f" (+{len(missing) - 12} more)" if len(missing) > 12 else "")
