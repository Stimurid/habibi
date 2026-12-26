"""Hub tool executor_task_to_agent: post a task to a Proteus actor.

For actors with a GitHub repo (e.g. Agentum -> OWNER/Agentum) it opens a `gh` issue in that repo
and writes a Proteus claim that references the issue so the actor's inbox consumer picks it up.
For actors without a repo (e.g. Hestia) it only writes the Proteus claim.

Human tasks go to the existing `executor_google_tasks_write` instead; this tool never touches Google Tasks.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Proteus entity + optional GitHub repo per known agent.
# `repo` empty means "no GitHub mirror, claim-only".
AGENTS: dict[str, dict[str, str]] = {
    "agentum": {"repo": "OWNER/Agentum", "entity": "entity.agentum"},
    "hestia":  {"repo": "",                 "entity": "entity.body.aiye.hestia"},
}

CLAIM_CMD = Path(__file__).resolve().parents[2] / "scripts" / "claim.py"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(title: str) -> str:
    base = SLUG_RE.sub("-", title.lower()).strip("-")
    return base[:40] or "task"


def _topic(title: str, when: _dt.date) -> str:
    return f"proposed-task-{_slug(title)}-{when.strftime('%Y%m%d')}"


def _run(cmd: list[str], stdin: str | None = None, timeout: int = 60) -> tuple[int, str, str]:
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return r.returncode, r.stdout or "", r.stderr or ""


def _gh_issue_create(repo: str, title: str, body: str, labels: list[str]) -> dict[str, Any]:
    cmd = ["gh", "issue", "create", "--repo", repo, "--title", title, "--body-file", "-"]
    for lab in labels:
        cmd += ["--label", lab]
    rc, out, err = _run(cmd, stdin=body, timeout=45)
    text = (out + err).strip()
    if rc != 0:
        return {"ok": False, "error_code": "GH_ISSUE_FAILED", "detail": text[-400:]}
    url = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("https://github.com/") and "/issues/" in line:
            url = line
            break
    if not url:
        return {"ok": False, "error_code": "GH_URL_MISSING", "detail": text[-400:]}
    try:
        number = int(url.rsplit("/", 1)[-1])
    except ValueError:
        return {"ok": False, "error_code": "GH_URL_MISSING", "detail": url}
    return {"ok": True, "url": url, "number": number}


def _claim_write(entity: str, topic: str, text: str, source: str, observer: str) -> dict[str, Any]:
    cmd = [sys.executable, str(CLAIM_CMD),
           "--entity", entity, "--topic", topic, "--text-file", "-",
           "--source", source, "--observer", observer, "--kind", "decision"]
    rc, out, err = _run(cmd, stdin=text, timeout=45)
    if rc != 0:
        return {"ok": False, "error_code": "CLAIM_FAILED", "detail": (out + err)[-400:]}
    try:
        data = json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error_code": "CLAIM_PARSE_FAILED", "detail": (out + err)[-400:]}
    return {"ok": True, **data}


def task_to_agent(agent: str, title: str, body: str, repo: str = "", labels: list[str] | None = None,
                  observer: str = "aiye-hub") -> dict[str, Any]:
    """Post a task to a Proteus actor. Returns issue URL (when a repo exists) and the Proteus claim id."""
    agent_key = (agent or "").strip().lower()
    title = (title or "").strip()
    body = (body or "").strip()
    labels = list(labels or [])

    if not agent_key:
        return {"ok": False, "error_code": "BAD_AGENT", "next_action": f"pass agent: one of {sorted(AGENTS)} or a custom name with --repo"}
    if not title:
        return {"ok": False, "error_code": "BAD_TITLE", "next_action": "pass a one-line title"}
    if len(title) > 300:
        return {"ok": False, "error_code": "BAD_TITLE", "next_action": "keep title under 300 chars"}
    if not body:
        return {"ok": False, "error_code": "BAD_BODY", "next_action": "pass the task body (what to do, why, done-when)"}
    if len(body) > 60000:
        return {"ok": False, "error_code": "BAD_BODY", "next_action": "keep body under 60000 chars; put large specs in a Doc and link it"}

    known = AGENTS.get(agent_key)
    effective_repo = (repo or "").strip() or (known or {}).get("repo", "")
    entity = (known or {}).get("entity", "")
    if effective_repo and not REPO_RE.match(effective_repo):
        return {"ok": False, "error_code": "BAD_REPO", "next_action": "repo must be owner/name"}
    if not entity:
        # Allow custom agents with an explicit entity via the repo-slug convention: caller must pass known agents
        # or a repo + resolve by hand. For now refuse unknown agent names.
        return {"ok": False, "error_code": "UNKNOWN_AGENT",
                "next_action": f"known agents: {sorted(AGENTS)}; add to AGENTS in agent_task_hub_tools.py"}

    today = _dt.date.today()
    topic = _topic(title, today)

    out: dict[str, Any] = {"ok": True, "agent": agent_key, "entity_id": entity, "topic": topic, "date": today.isoformat()}

    issue_url = ""
    issue_number: int | None = None
    if effective_repo:
        gh = _gh_issue_create(effective_repo, title, body, labels)
        if not gh.get("ok"):
            return gh
        issue_url = gh["url"]
        issue_number = gh["number"]
        out["repo"] = effective_repo
        out["issue_url"] = issue_url
        out["issue_number"] = issue_number
    else:
        out["repo"] = ""
        out["note"] = "no GitHub repo for this agent; claim-only path"

    claim_lines = [f"ЗАДАЧА АГЕНТУ {agent_key.upper()}: {title}"]
    if issue_url:
        claim_lines.append(f"Issue: {issue_url}")
    claim_lines.append("")
    claim_lines.append(body)
    claim_text = "\n".join(claim_lines)
    source = f"executor_task_to_agent on {today.isoformat()}" + (f", {issue_url}" if issue_url else "")

    c = _claim_write(entity, topic, claim_text, source, observer)
    if not c.get("ok"):
        out["ok"] = False
        out["error_code"] = c.get("error_code", "CLAIM_FAILED")
        out["detail"] = c.get("detail", "")
        if issue_url:
            out["warning"] = "gh issue was created before the claim failed; close it by hand or rerun with the same title (new claim will conflict)"
        return out

    out["claim_id"] = c.get("claim_id", "")
    out["claim_status"] = c.get("status", "")
    if c.get("conflicts_with"):
        out["claim_conflicts_with"] = c["conflicts_with"]
    return out


def main(argv: list[str]) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="task-agent", description=task_to_agent.__doc__)
    p.add_argument("--agent", required=True, help=f"one of {sorted(AGENTS)} or a custom name with --repo")
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="", help="use --body-file to read from a file")
    p.add_argument("--body-file", default="", help="UTF-8 file with the task body; '-' = stdin")
    p.add_argument("--repo", default="", help="override the agent's default owner/name; empty = Proteus claim only")
    p.add_argument("--label", action="append", default=[], help="repeatable gh label")
    p.add_argument("--observer", default="aiye-hub")
    a = p.parse_args(argv)

    body = a.body
    if a.body_file:
        body = sys.stdin.read() if a.body_file == "-" else Path(a.body_file).read_text(encoding="utf-8")
    res = task_to_agent(a.agent, a.title, body, a.repo, a.label, a.observer)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
