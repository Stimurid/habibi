"""Read-only preparation of a draft PR for a protected Hub order."""
from pathlib import Path
import json
import re

from order_delivery import DeliveryError, ORDER_RE, SHA_RE, _git, _read, _valid_ref
import project_registry


def prepare(root, order_id, *, title, body, order_status, target_ref=None):
    """Return a draft plan. The caller must revalidate it at publication time."""
    root = Path(root)
    if not ORDER_RE.fullmatch(str(order_id)):
        raise DeliveryError("BAD_ORDER_ID", str(order_id))
    order = _read(root / "orders" / (order_id + ".json"))
    status = order_status(root, order_id, _read)
    steps = status.get("steps") or {}
    review = steps.get("review") or {}
    reviewed_id = review.get("job_id")
    if (status.get("verdict") != "READY_FOR_HUMAN_ACCEPTANCE"
            or review.get("state") != "SUCCEEDED" or review.get("verdict") != "PASS"
            or not re.fullmatch(r"jx-[0-9a-f]{12}", str(reviewed_id or ""))):
        raise DeliveryError("PR_REVIEW_REQUIRED", order_id)
    reviewer = _read(root / "jobs" / reviewed_id / "spec.json")
    candidates = [s for k, s in steps.items() if k != "review" and s.get("job_id") == reviewer.get("after")]
    if len(candidates) != 1 or candidates[0].get("tests") != "PASS" or candidates[0].get("state") != "SUCCEEDED":
        raise DeliveryError("PR_TESTED_REVIEW_HEAD_REQUIRED", order_id)
    job = candidates[0]["job_id"]
    if not re.fullmatch(r"jx-[0-9a-f]{12}", job) or job not in (order.get("jobs") or {}).values():
        raise DeliveryError("PR_ORDER_JOB_MISMATCH", order_id)
    folder = root / "jobs" / job
    spec, rec = _read(folder / "spec.json"), _read(folder / "receipt.json")
    if reviewer.get("agent") == spec.get("agent") or not reviewer.get("agent") or not spec.get("agent"):
        raise DeliveryError("PR_INDEPENDENT_REVIEW_REQUIRED", order_id)
    out = rec.get("outcome") or {}
    sha = str(out.get("head_end") or "")
    if (spec.get("mode") != "code" or rec.get("state") != "SUCCEEDED"
            or out.get("evidence") not in ("COMMITTED", "COMMITTED_BY_HUB")
            or not SHA_RE.fullmatch(sha)):
        raise DeliveryError("NO_COMMITTED_DELIVERABLE", job)
    tests = rec.get("tests") or {}
    if tests.get("verdict") != "PASS" or tests.get("tested_head") != sha or tests.get("tested_dirty") is not False:
        raise DeliveryError("PR_TESTED_HEAD_MISMATCH", job)
    review_receipt = _read(root / "jobs" / reviewed_id / "receipt.json")
    if review_receipt.get("state") != "SUCCEEDED" or review_receipt.get("git_head") != sha:
        raise DeliveryError("PR_REVIEW_HEAD_MISMATCH", job)
    repo = Path(str(spec.get("repo") or "")).resolve()
    project = project_registry.checkout_identity(str(repo)) or {}
    prefix = project.get("work_ticket_prefix")
    slug, base = project.get("slug"), project.get("default_ref")
    if (not project.get("confirmed", True) or not prefix or not base
            or not re.fullmatch(r"[\w.-]+/[\w.-]+", str(slug or ""))):
        raise DeliveryError("PROJECT_PR_ONLY_PROFILE_REQUIRED", order_id)
    base = _valid_ref(base)
    if target_ref not in (None, base) or spec.get("project_pr_base") != base:
        raise DeliveryError("PR_WRONG_BASE", base)
    ticket = str(spec.get("ticket") or "")
    branch = str(rec.get("git_branch") or "")
    if (ticket != order.get("ticket") or not re.fullmatch(re.escape(prefix) + r"-[0-9]{3}", ticket)
            or branch != f"work/{ticket}-hub-{job[3:]}"):
        raise DeliveryError("PR_WRONG_HEAD", ticket)
    origin = _git(repo, "remote", "get-url", "origin")
    accepted = (f"https://github.com/{slug}", f"git@github.com:{slug}", f"ssh://git@github.com/{slug}")
    if origin.strip().removesuffix(".git").casefold() not in tuple(x.casefold() for x in accepted):
        raise DeliveryError("PR_WRONG_REPOSITORY", slug)
    worktree = (root / "worktrees" / job).resolve()
    if not rec.get("workspace") or Path(rec["workspace"]).resolve() != worktree:
        raise DeliveryError("PR_WRONG_WORKTREE", job)
    if (_git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
            != _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")):
        raise DeliveryError("PR_WRONG_REPOSITORY", slug)
    if _git(worktree, "branch", "--show-current") != branch or _git(worktree, "rev-parse", "HEAD") != sha:
        raise DeliveryError("PR_HEAD_DRIFT", job)
    if _git(worktree, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"):
        raise DeliveryError("PR_DIRTY_WORKTREE", job)
    base_sha = _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{base}^{{commit}}")
    if base_sha != spec.get("base_sha"):
        raise DeliveryError("PR_BASE_DRIFT", base)
    _git(repo, "merge-base", "--is-ancestor", base_sha, sha)
    policy = json.loads(_git(repo, "show", f"{base_sha}:.github/branch_policy.json"))
    if base not in policy.get("allowed_base_branches", []) or not re.fullmatch(policy["head_branch_pattern"], branch):
        raise DeliveryError("PR_POLICY_MISMATCH", base)
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 256 or len(title.splitlines()) != 1:
        raise DeliveryError("PR_TITLE_INVALID", ticket)
    if not isinstance(body, str) or len(body) > 60000 or not re.search(r"\b" + re.escape(ticket) + r"\b", body):
        raise DeliveryError("PR_TICKET_MISSING", ticket)
    headings = [m.casefold() for m in re.findall(r"^#{1,6}\s+([^\r\n]+)", body, re.M)]
    missing = [s for s in policy.get("required_pr_sections", []) if not any(h.startswith(s.casefold()) for h in headings)]
    if missing:
        raise DeliveryError("PR_SECTIONS_MISSING", ", ".join(missing))
    changed = _git(repo, "diff", "--name-only", "--no-renames", f"{base_sha}...{sha}", "--").splitlines()
    if not changed:
        raise DeliveryError("PR_EMPTY_DIFF", ticket)
    for rule in policy.get("forbidden_path_patterns", []):
        if any(re.search(rule["pattern"], p) for p in changed):
            raise DeliveryError("PR_FORBIDDEN_PATH", ticket)
    if (policy.get("require_tests_with_runtime_change")
            and any(p.startswith(tuple(policy.get("runtime_paths") or [])) for p in changed)
            and not any(p.startswith(tuple(policy.get("test_paths") or [])) for p in changed)):
        raise DeliveryError("PR_RUNTIME_TEST_DIFF_REQUIRED", ticket)
    return {"order_id": order_id, "project": project.get("name"), "repository": slug,
            "draft": True, "base": base, "base_sha": base_sha, "head": branch, "head_sha": sha,
            "title": title.strip(), "body": body, "writes_performed": False, "remote_verified": False}
