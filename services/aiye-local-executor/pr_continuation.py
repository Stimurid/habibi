"""Durable Hub order continuation gated on authenticated GitHub merge evidence."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import ecology_preflight
import project_registry

ID = re.compile(r"pc-[a-f0-9]{24}")
SHA = re.compile(r"[0-9a-f]{40}")
TERMINAL = {"RELEASED", "RECONCILE_REQUIRED", "CLOSED_UNMERGED", "BLOCKED", "AMBIGUOUS_PREDECESSOR_PR"}
DISCOVERY_PAGES = 3
DISCOVERY_PAGE_SIZE = 100
POLL_SECONDS = 120


def _folder(root: Path) -> Path:
    return root / "state" / "pr-continuations"


def _sha(value: Any) -> str:
    candidate = str(value or "").lower()
    return candidate if SHA.fullmatch(candidate) else ""


def _project(repo: Any) -> dict[str, Any]:
    row = project_registry.checkout_identity(repo) or {}
    if not (row.get("confirmed", True) and row.get("work_ticket_prefix")
            and row.get("origin_default") and row.get("path")
            and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", str(row.get("slug") or ""))
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,79}", str(row.get("default_ref") or ""))
            and ".." not in row["default_ref"]):
        raise ValueError("PROJECT_PR_GATE_UNAVAILABLE: this route needs a confirmed Hub project with a protected PR base")
    return row


def _view(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in (
        "order_id", "verdict", "ticket", "repo", "base", "pr", "predecessor_ticket",
        "head", "head_sha", "merge_sha", "base_sha", "released_order", "candidate_prs",
        "missing_checks", "non_green_checks", "checks_verified_at", "next", "checked_at"
    ) if key in row}


def _get(path: str) -> Any:
    # No caller URL/token; GitHub supplies authenticated private-repository evidence.
    from branch_manager import BranchManagerError, GitHub
    try:
        github = GitHub()
    except BranchManagerError as exc:
        if exc.code != "GITHUB_TOKEN_UNAVAILABLE":
            raise
    else:
        return github.request("GET", path)
    try:
        response = subprocess.run(
            ["gh", "api", "--hostname", "github.com", "--method", "GET", path],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("GITHUB_EVIDENCE_UNAVAILABLE: authenticated GitHub CLI unavailable") from exc
    if response.returncode:
        raise RuntimeError("GITHUB_EVIDENCE_UNAVAILABLE: GitHub CLI could not read the protected repository")
    try:
        return json.loads(response.stdout)
    except ValueError as exc:
        raise RuntimeError("GITHUB_EVIDENCE_UNAVAILABLE: invalid GitHub CLI reply") from exc


def _pr(row: dict[str, Any], get: Callable[[str], Any]) -> dict[str, Any]:
    state = get(f"/repos/{row['repo']}/pulls/{row['pr']}")
    base, head = state.get("base") or {}, state.get("head") or {}
    repos = [(x.get("repo") or {}).get("full_name", "").casefold() for x in (base, head)]
    ticket = re.escape(row["predecessor_ticket"])
    head_ref, head_sha = str(head.get("ref") or ""), _sha(head.get("sha"))
    if (state.get("number") != row["pr"] or repos != [row["repo"].casefold()] * 2
            or base.get("ref") != row["base"] or not head_sha
            or not re.fullmatch(r"work/" + ticket + r"-[a-z0-9]+(?:-[a-z0-9]+)*", head_ref)
            or row.get("head") and (head_ref != row["head"] or head_sha != row["head_sha"])):
        raise ValueError("PROJECT_PR_IDENTITY_MISMATCH: predecessor PR repo/base/head/ticket differs; no successor was queued")
    return state


def register(root: Path, order: dict[str, Any], write: Callable[..., Any], *,
             get: Callable[[str], Any] = _get) -> dict[str, Any]:
    condition = order.get("after_pr")
    after_ticket = order.get("after_ticket")
    by_ticket = after_ticket is not None
    if by_ticket and (condition is not None or not isinstance(after_ticket, str)):
        raise ValueError("AFTER_PR_INPUT: supply only a predecessor ticket or only a predecessor PR")
    inferred = not by_ticket and type(condition) is int
    if inferred:
        condition = {"number": condition, "ticket": ""}
    if by_ticket:
        number, condition = None, {"ticket": after_ticket.strip()}
    else:
        if not isinstance(condition, dict) or set(condition) != {"number", "ticket"}:
            raise ValueError("AFTER_PR_INPUT: supply the predecessor PR number and its ticket")
        number = condition["number"]
        if type(number) is not int or not 0 < number < 2**31:
            raise ValueError("AFTER_PR_INPUT: predecessor PR number must be positive")
    project = _project(order.get("repo"))
    prefix = re.escape(project["work_ticket_prefix"])
    predecessor, successor = str(condition["ticket"]).upper(), str(order.get("ticket") or "").upper()
    if (predecessor == successor or not re.fullmatch(prefix + r"-[0-9]{3}", successor)
            or not inferred and not re.fullmatch(prefix + r"-[0-9]{3}", predecessor)):
        raise ValueError("AFTER_PR_INPUT: distinct project tickets required for predecessor and successor")
    # The caller may describe the order, not override the protected Git start/dependency.
    if any(order.get(k) for k in ("ref", "ref_sha", "expected_ref_sha", "branch_exception_id",
                                  "branch_requested_by", "branch_work_id")):
        raise ValueError("AFTER_PR_ROUTE_FIXED: omit ref and branch overrides; Hub pins the verified remote base")
    order = {**order, "repo": project["path"], "ticket": successor}
    for role in ("author", "review"):
        if order.get(role) is None:
            continue
        if not isinstance(order[role], dict):
            raise ValueError("AFTER_PR_INPUT: author and review must be objects")
        order[role] = dict(order[role])
        if any(order[role].get(k) for k in ("ref", "ref_sha", "expected_ref_sha", "after", "also_after",
                                           "in_place", "owner_approved", "branch_exception_id", "branch_work_id")):
            raise ValueError("AFTER_PR_ROUTE_FIXED: omit internal launch/dependency/approval overrides")
    selector = predecessor if by_ticket else number
    identity = f"{project['slug'].casefold()}:{selector}:{successor}"
    order_id = "pc-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
    order["idempotency_key"] = "merged-pr:" + order_id
    row = {"order_id": order_id, "verdict": "WAITING_FOR_MERGE", "ticket": successor,
           "repo": project["slug"], "base": project["default_ref"], "pr": number,
           "predecessor_ticket": predecessor, "order": order, "next": "Waiting for verified GitHub merge"}
    path = _folder(root) / f"{order_id}.json"
    lock = _folder(root) / (hashlib.sha256(f"{row['repo'].casefold()}:{successor}".encode()).hexdigest() + ".intake")
    _folder(root).mkdir(parents=True, exist_ok=True)
    with ecology_preflight._creation_guard(lock):
        existing = [old for item in _folder(root).glob("pc-*.json")
                    if (old := json.loads(item.read_text(encoding="utf-8"))).get("repo", "").casefold()
                    == row["repo"].casefold() and old.get("ticket") == successor]
        if existing:
            ignored = {"after_pr", "after_ticket", "idempotency_key"}
            same_order = lambda o: {k: v for k, v in o.items() if k not in ignored}
            before = existing[0]
            if (len(existing) != 1 or (predecessor and predecessor != before["predecessor_ticket"])
                    or (number is not None and number != before.get("pr"))
                    or same_order(before["order"]) != same_order(order)):
                raise ValueError("AFTER_PR_CONFLICT: a continuation already owns this successor; no duplicate was queued")
            return {**_view(before), "idempotent_replay": True}
        if by_ticket:
            row.update(verdict="WAITING_FOR_PREDECESSOR_PR", next="Waiting for a unique canonical PR for the predecessor ticket")
            order["after_ticket"] = predecessor
            write(path, row)
            return _view(row)
        if inferred:
            # Only the authenticated PR head may supply the omitted ticket.
            evidence = get(f"/repos/{row['repo']}/pulls/{number}")
            ref = str((evidence.get("head") or {}).get("ref") or "")
            match = re.fullmatch(r"work/(" + prefix + r"-[0-9]{3})-[a-z0-9]+(?:-[a-z0-9]+)*", ref)
            if not match or match[1] == successor:
                raise ValueError("PROJECT_PR_IDENTITY_MISMATCH: no distinct predecessor ticket in the canonical PR head")
            predecessor = match[1]
            row["predecessor_ticket"] = predecessor
            evidence = _pr(row, lambda _: evidence)
        else:
            evidence = _pr(row, get)
        order["after_pr"] = {"number": number, "ticket": predecessor}
        row.update(head=evidence["head"]["ref"], head_sha=evidence["head"]["sha"].lower())
        write(path, row)
    return _view(row)


def _discover(row: dict[str, Any], get: Callable[[str], Any]) -> list[dict[str, Any]] | None:
    """A bounded complete listing, or None (never pick a candidate from a partial scan)."""
    from urllib.parse import urlencode

    seen: set[int] = set()
    candidates = []
    ticket = re.escape(row["predecessor_ticket"])
    for page in range(1, DISCOVERY_PAGES + 1):
        query = urlencode({"state": "all", "base": row["base"], "sort": "created", "direction": "desc",
                           "per_page": DISCOVERY_PAGE_SIZE, "page": page})
        results = get(f"/repos/{row['repo']}/pulls?{query}")
        if not isinstance(results, list) or len(results) > DISCOVERY_PAGE_SIZE:
            return None
        for item in results:
            if not isinstance(item, dict) or type(item.get("number")) is not int or item["number"] < 1:
                return None
            if item["number"] in seen:     # changing pagination: cannot claim that the result was complete
                return None
            seen.add(item["number"])
            head, base = item.get("head") or {}, item.get("base") or {}
            repos = [(side.get("repo") or {}).get("full_name", "").casefold() for side in (base, head)]
            if (repos == [row["repo"].casefold()] * 2 and base.get("ref") == row["base"]
                    and re.fullmatch(r"work/" + ticket + r"-[a-z0-9]+(?:-[a-z0-9]+)*", head.get("ref") or "")):
                if not _sha(head.get("sha")):
                    return None
                candidates.append(item)
        if len(results) < DISCOVERY_PAGE_SIZE:
            return candidates
    return None


def status(root: Path, order_id: str) -> dict[str, Any]:
    if not ID.fullmatch(order_id):
        raise ValueError("unknown continuation")
    path = _folder(root) / f"{order_id}.json"
    if not path.exists():
        raise ValueError("unknown continuation")
    return _view(json.loads(path.read_text(encoding="utf-8")))


def _check_verdict(row: dict[str, Any], project: dict[str, Any], get: Callable[[str], Any]) -> dict[str, Any]:
    required = project.get("pr_required_checks")
    if (not isinstance(required, list) or not required or len(required) > 50
            or any(not isinstance(name, str) or not name.strip() for name in required)):
        return {"next": "No valid required-CI policy for this repository; no successor was queued"}
    head = _sha(row.get("head_sha"))
    if not head:
        return {"next": "Pinned PR head is unavailable"}
    statuses: dict[str, list[bool]] = {name: [] for name in required}
    seen: set[int] = set()
    total = None
    for page in range(1, DISCOVERY_PAGES + 1):
        try:
            response = get(f"/repos/{row['repo']}/commits/{head}/check-runs?filter=latest&per_page={DISCOVERY_PAGE_SIZE}&page={page}")
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return {"next": "Authenticated exact-head CI evidence is unavailable; will recheck"}
        if not isinstance(response, dict):
            return {"next": "GitHub CI evidence was incomplete; will recheck"}
        runs, count = response.get("check_runs"), response.get("total_count")
        if (not isinstance(runs, list) or type(count) is not int or count < 0
                or (total is not None and total != count)):
            return {"next": "GitHub CI evidence changed during pagination; will recheck"}
        total = count
        for run in runs:
            if not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] in seen:
                return {"next": "GitHub CI evidence changed during pagination; will recheck"}
            seen.add(run["id"])
            name = run.get("name")
            if isinstance(name, str) and name in statuses:
                statuses[name].append(
                    _sha(run.get("head_sha")) == head and (run.get("app") or {}).get("slug") == "github-actions"
                    and run.get("status") == "completed" and run.get("conclusion") == "success",
                )
        if len(seen) == total:
            missing = sorted(name for name, checks in statuses.items() if not checks)
            non_green = sorted(name for name, checks in statuses.items() if checks and not all(checks))
            if missing or non_green:
                return {"missing_checks": missing, "non_green_checks": non_green,
                        "next": "The merged PR's pinned head does not yet have all required green checks"}
            return {}
        if len(seen) > total or len(runs) < DISCOVERY_PAGE_SIZE:
            break
    return {"next": "Cannot prove all required checks from the bounded GitHub listing"}


def _current_base(row: dict[str, Any], project: dict[str, Any], merge_sha: str,
                  get: Callable[..., Any], git: Callable[..., str], is_ancestor: Callable[..., bool]) -> str:
    from urllib.parse import quote
    base = row["base"]
    remote_ref = f"refs/heads/{base}"
    tracking = f"refs/remotes/origin/{base}"
    path = f"/repos/{row['repo']}/git/ref/heads/{quote(base, safe='/')}"
    def remote_sha() -> str:
        branch = get(path)
        return _sha((branch.get("object") or {}).get("sha")) if branch.get("ref") == remote_ref else ""

    trusted = remote_sha()
    if not trusted:
        return ""
    local = Path(project["path"])
    local_sha = _sha(git(local, "rev-parse", "--verify", tracking + "^{commit}", timeout=10))
    if not local_sha:
        return ""
    if local_sha != trusted:
        configured = git(local, "remote", "get-url", "origin", timeout=10)
        if project_registry.github_origin_slug(configured) != row["repo"].casefold():
            raise ValueError("PROJECT_ORIGIN_MISMATCH")
        # Download objects only. Fetch can otherwise update a remote-tracking ref
        # non-fast-forward even without a '+' because it is outside refs/heads/.
        git(local, "fetch", "--no-tags", "--no-prune", "--no-recurse-submodules",
            "--no-write-fetch-head", "--no-auto-maintenance", "--refmap=", "origin", remote_ref,
            timeout=25, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"})
        if (remote_sha() != trusted or not is_ancestor(local, local_sha, trusted)
                or not is_ancestor(local, merge_sha, trusted)):
            return ""
        git(local, "update-ref", tracking, trusted, local_sha, timeout=10)
        local_sha = git(local, "rev-parse", "--verify", tracking + "^{commit}", timeout=10)
    if local_sha != trusted or not is_ancestor(local, merge_sha, trusted):
        return ""
    return trusted


def tick(root: Path, *, write: Callable[..., Any], queue: Callable[..., Any],
         lookup: Callable[..., Any], git: Callable[..., str], is_ancestor: Callable[..., bool],
         get: Callable[[str], Any] = _get, now: Callable[[], float] = time.time) -> dict[str, Any] | None:
    paths = sorted(_folder(root).glob("pc-*.json"), key=lambda p: p.stat().st_mtime)
    for path in paths:
        with ecology_preflight._creation_guard(path):
            row = json.loads(path.read_text(encoding="utf-8"))
            if row["verdict"] in TERMINAL or now() < row.get("poll_after", 0):
                continue
            key = row["order"]["idempotency_key"]
            if row["verdict"] == "STARTING":
                existing = lookup(root, key, "explicit")
                row.update(verdict="RELEASED" if existing else "RECONCILE_REQUIRED",
                           released_order=existing.get("order_id") if existing else None,
                           next="Inspect the released order" if existing else "Check partial Hub order before retry")
                write(path, row)
                return _view(row)
            row["poll_after"] = now() + POLL_SECONDS
            row["checked_at"] = int(now())
            try:
                project = _project(row["order"]["repo"])
                if (project["slug"] != row["repo"] or project["default_ref"] != row["base"]
                        or project["path"] != row["order"]["repo"]):
                    raise ValueError("PROJECT_PR_ROUTE_CHANGED: reconfirm canonical repository and base")
                if row.get("pr") is None:
                    candidates = _discover(row, get)
                    if candidates is None:
                        row.update(verdict="WAITING_FOR_COMPLETE_PR_LIST", next="Cannot prove a unique PR from the bounded GitHub listing")
                    elif len(candidates) > 1:
                        row.update(verdict="AMBIGUOUS_PREDECESSOR_PR",
                                   candidate_prs=sorted(item["number"] for item in candidates),
                                   next="Multiple canonical PRs found; review candidates before dispatch")
                    elif not candidates:
                        row.update(verdict="WAITING_FOR_PREDECESSOR_PR", next="No canonical predecessor PR yet")
                    else:
                        candidate = candidates[0]
                        pinned = {**row, "pr": candidate["number"], "head": candidate["head"]["ref"],
                                  "head_sha": _sha(candidate["head"]["sha"])}
                        detail = _pr(pinned, get)
                        if detail.get("state") == "closed" and detail.get("merged") is not True:
                            row.update(verdict="WAITING_FOR_PREDECESSOR_PR",
                                       next="Only a closed, unmerged attempt exists; no work queued")
                        else:
                            row.update(pr=pinned["pr"], head=pinned["head"], head_sha=pinned["head_sha"],
                                       verdict="WAITING_FOR_MERGE", next="Canonical predecessor PR found and pinned")
                    write(path, row)
                    return _view(row)
                evidence = _pr(row, get)
                merged = evidence.get("merged") is True and bool(evidence.get("merged_at"))
                if not merged:
                    row.update(verdict="CLOSED_UNMERGED" if evidence.get("state") == "closed" else "WAITING_FOR_MERGE",
                               next="Predecessor was not merged; no work queued")
                    write(path, row)
                    return _view(row)
                merge_sha = _sha(evidence.get("merge_commit_sha"))
                if evidence.get("state") != "closed" or not merge_sha:
                    raise ValueError("PROJECT_PR_MERGE_EVIDENCE_INVALID: no verified merge commit")
                checks = _check_verdict(row, project, get)
                row.pop("missing_checks", None)
                row.pop("non_green_checks", None)
                row.pop("checks_verified_at", None)
                if checks:
                    row.update(verdict="WAITING_FOR_CHECKS", **checks)
                    write(path, row)
                    return _view(row)
                row["checks_verified_at"] = row["checked_at"]
                base_sha = _current_base(row, project, merge_sha, get, git, is_ancestor)
                if not base_sha:
                    row.update(verdict="WAITING_FOR_CURRENT_BASE", next="Canonical tracking ref must include the verified merge and match GitHub")
                    write(path, row)
                    return _view(row)
            except ValueError:
                row.update(verdict="BLOCKED", next="Canonical PR evidence or registered route changed; review before queueing")
                write(path, row)
                return _view(row)
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                row.update(verdict="WAITING_FOR_EVIDENCE", next="GitHub proof or local tracking ref unavailable; will recheck")
                write(path, row)
                return _view(row)
            existing = lookup(root, key, "explicit")
            if not existing:
                next_order = {k: v for k, v in row["order"].items() if k not in {"after_pr", "after_ticket"}}
                next_order["ref"] = f"refs/remotes/origin/{row['base']}"
                next_order["author"] = {**next_order["author"], "ref_sha": base_sha}
                row.update(verdict="STARTING", merge_sha=merge_sha, base_sha=base_sha)
                write(path, row)
                try:
                    existing = queue(root, next_order)
                except (ValueError, RuntimeError, OSError):
                    row["next"] = "Release interrupted; recover an existing order, never automatically duplicate it"
                    write(path, row)
                    return _view(row)
            row.update(verdict="RELEASED", released_order=existing["order_id"], merge_sha=merge_sha, base_sha=base_sha,
                       next="Inspect the released order")
            write(path, row)
            return _view(row)
    return None
