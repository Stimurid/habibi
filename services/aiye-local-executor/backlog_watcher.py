"""Backlog watcher: scans backlogs/ for status=READY items and converts them to orders.

Runs as part of the supervisor tick (one place to edit, no second daemon).
Idempotent: re-running on the same READY item must not enqueue twice.
"""
from __future__ import annotations

import re
import sys
import uuid
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

SOURCE = Path(__file__).resolve()
sys.path.insert(0, str(SOURCE.parent.parent))
import pipeline  # noqa: E402
import plan  # noqa: E402


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split YAML frontmatter from body. Returns (frontmatter_dict, body)."""
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if match:
        fm_text = match.group(1)
        body = text[match.end():]
        try:
            fm = yaml.safe_load(fm_text) or {}
        except yaml.YAMLError:
            fm = {}
        return fm, body
    return {}, text


def _status_in_body(body: str) -> str | None:
    """Extract status from **Status:** or **status:** line in body."""
    m = re.search(r"\*\*[Ss]tatus:\*\*\s*(\w+)", body)
    return m.group(1) if m else None


def _read_backlog(path: Path) -> dict[str, Any]:
    """Read a backlog file, return {frontmatter, body, status}."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    fm, body = _parse_frontmatter(text)
    status = fm.get("status") or _status_in_body(body)
    return {"frontmatter": fm, "body": body, "status": status, "path": path}


def scan_backlogs(backlogs_dir: Path) -> list[dict[str, Any]]:
    """Return all backlog items with status=READY."""
    if not backlogs_dir.is_dir():
        return []
    items = []
    for path in sorted(backlogs_dir.glob("*.md")):
        item = _read_backlog(path)
        if item.get("status") == "READY":
            items.append(item)
    return items


def _goal_from_item(item: dict[str, Any]) -> str:
    """Derive goal from frontmatter goal/description/name or body first heading."""
    fm = item.get("frontmatter", {})
    goal = fm.get("goal") or fm.get("description") or fm.get("name") or ""
    if not goal:
        body = item.get("body", "")
        m = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
        if m:
            goal = m.group(1).strip()
    return goal.strip()


def _extract_goal_and_body(item: dict[str, Any]) -> tuple[str, str]:
    """Extract goal (from frontmatter) and the rest of the body as content."""
    fm = item.get("frontmatter", {})
    body = item.get("body", "")

    goal = fm.get("goal") or fm.get("description") or fm.get("name") or ""
    if not goal:
        m = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
        if m:
            goal = m.group(1).strip()

    return goal.strip(), body


def _parse_references(body: str) -> list[dict[str, str]]:
    """Extract references from body. Looks for lines starting with - URL or similar."""
    refs = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") or stripped.startswith("* "):
            ref_text = stripped[2:].strip()
            if ref_text.startswith("http://") or ref_text.startswith("https://"):
                refs.append({"name": ref_text[:120], "text": ref_text})
            elif ref_text.startswith("[") and "](" in ref_text:
                m = re.search(r"\[([^\]]+)\]\(([^)]+)\)", ref_text)
                if m:
                    refs.append({"name": m.group(1)[:120], "text": m.group(2)})
    return refs[:20]


def _derive_ticket(item: dict[str, Any]) -> str:
    """A backlog item without an explicit ticket still needs a work-line key.

    The Hub intake refuses a job that does not name its work line (ticket_gate). A backlog item
    IS a work line, so the key is derived from the item name (or, without one, from the file
    path) and stays stable across ticks.
    """
    fm = item.get("frontmatter", {})
    name = str(fm.get("name") or "").strip()
    segments = [part for part in re.split(r"[^A-Za-z0-9]+", name) if part]
    if segments:
        key = "-".join(part.upper() for part in segments)
    else:
        path = str(item.get("path") or "")
        digest = int(hashlib.sha256(path.encode("utf-8")).hexdigest()[:8], 16) % 10000
        key = f"BACKLOG-{digest:04d}"
    return f"{key}-001"


def backlog_to_order_req(item: dict[str, Any]) -> dict[str, Any]:
    """Convert a scanned backlog item to an order request dict for pipeline.create_order."""
    fm = item.get("frontmatter", {})
    body = item.get("body", "")

    goal, content_body = _extract_goal_and_body(item)
    author_prompt = content_body.strip() if content_body.strip() else goal
    if not author_prompt or len(author_prompt) < 20:
        author_prompt = goal

    order_req = {
        "author": {
            "prompt": author_prompt,
            "role": fm.get("role") or ("implement" if fm.get("repo") else "plan"),
            "kind": fm.get("kind") or ("code" if fm.get("repo") else "reasoning"),
        },
        "goal": goal,
        "repo": fm.get("repo") or None,
        "ticket": fm.get("ticket") or _derive_ticket(item),
        "references": _parse_references(content_body),
        "scenarios": [],
        "tests": bool(fm.get("repo")),
        "fix_cycles": int(fm.get("fix_cycles", 2)),
        "client": "BACKLOG",
    }

    if fm.get("urgency"):
        order_req["urgency"] = fm["urgency"]
    if fm.get("deliver_by"):
        order_req["deliver_by"] = fm["deliver_by"]

    return {k: v for k, v in order_req.items() if v is not None or k in ("goal", "author")}


def _update_backlog_status(path: Path, new_status: str, job_id: str | None = None) -> bool:
    """Update the status in the backlog file frontmatter. Returns True on success."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False

    fm, body = _parse_frontmatter(text)

    fm["status"] = new_status
    if job_id:
        fm["job_id"] = job_id
        fm["queued_at"] = utc()

    new_fm = yaml.dump(fm, allow_unicode=True, sort_keys=False, default_flow_style=False)
    new_text = f"---\n{new_fm}---\n{body}"

    try:
        path.write_text(new_text, encoding="utf-8")
        return True
    except OSError:
        return False


def is_already_queued(item: dict[str, Any]) -> bool:
    """Check if a backlog item already has a job_id (was already queued)."""
    fm = item.get("frontmatter", {})
    job_id = fm.get("job_id")
    if job_id is None:
        return False
    return bool(str(job_id).strip())


def tick(root: Path, backlogs_dir: Path | None = None, submit_fn=None, json_read_fn=None, json_write_fn=None) -> list[dict[str, Any]]:
    """Scan backlogs for READY items, convert to orders, submit, update status.

    Returns list of {backlog_path, order_record, job_ids} for processed items.
    Idempotent: items with existing job_id are skipped.
    """
    if backlogs_dir is None:
        backlogs_dir = root.parent / "backlogs"

    if submit_fn is None:
        import executor
        submit_fn = lambda r, raw: executor.submit(r, raw, internal=True)

    if json_read_fn is None:
        import json
        def json_read_fn(p: Path) -> Any:
            return json.loads(p.read_text(encoding="utf-8"))
    if json_write_fn is None:
        import json
        def json_write_fn(p: Path, obj: Any) -> None:
            p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    processed = []
    for item in scan_backlogs(backlogs_dir):
        path = item.get("path")
        if not path:
            continue

        if is_already_queued(item):
            continue

        order_req = backlog_to_order_req(item)
        goal = order_req.get("goal", "")
        if not goal or len(str(goal)) < 20:
            continue

        try:
            record = pipeline.create_order(
                root,
                order_req,
                submit=submit_fn,
                read_spec=lambda r, jid: json_read_fn(r / "jobs" / jid / "spec.json"),
                estimate=None,
            )
        except Exception:
            continue

        job_ids = [v for v in record.get("jobs", {}).values() if v]
        main_job_id = job_ids[0] if job_ids else None

        _update_backlog_status(path, "QUEUED", main_job_id)

        processed.append({
            "backlog_path": str(path),
            "order_id": record.get("order_id"),
            "job_ids": job_ids,
        })

    return processed
