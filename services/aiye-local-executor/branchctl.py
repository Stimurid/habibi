"""CLI for :mod:`branch_manager`.

Every mutating Git operation requires an explicit ``--apply`` and the service
write gate.  JSON receipts make the CLI suitable for Hub/MCP wrappers.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import branch_manager as bm


def emit(value: dict[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def parse_json(value: str, expected: type) -> Any:
    result = json.loads(value)
    if not isinstance(result, expected):
        raise ValueError(f"expected {expected.__name__}")
    return result


def build() -> argparse.ArgumentParser:
    runtime, registry = bm.default_paths()
    parser = argparse.ArgumentParser(prog="branchctl", description="Habibi Hub branch lease manager")
    parser.add_argument("--root", type=Path, default=runtime)
    parser.add_argument("--repositories", type=Path, default=registry)
    commands = parser.add_subparsers(dest="command", required=True)

    request = commands.add_parser("request")
    request.add_argument("--requester", required=True)
    request.add_argument("--agent", required=True)
    request.add_argument("--purpose", required=True)
    request.add_argument("--repos", nargs="+", required=True)
    request.add_argument("--scope-json", required=True, help='{"repo":["path",...] }')
    request.add_argument("--acceptance", nargs="+", required=True)
    request.add_argument("--priority", default="normal")
    request.add_argument("--expires-hours", type=int, default=bm.DEFAULT_LEASE_HOURS)
    request.add_argument("--actor", default="owner")

    allocate = commands.add_parser("allocate")
    allocate.add_argument("work_id")
    allocate.add_argument("--agent-identity", required=True)
    allocate.add_argument("--actor", default="branch-manager")
    allocate.add_argument("--apply", action="store_true")

    status = commands.add_parser("status")
    status.add_argument("work_id", nargs="?", default="")
    commands.add_parser("list")
    commands.add_parser("audit")

    renew = commands.add_parser("renew")
    renew.add_argument("lease_id")
    renew.add_argument("--hours", type=int, default=bm.DEFAULT_LEASE_HOURS)
    renew.add_argument("--actor", required=True)

    guard_push = commands.add_parser("guard-push", help="internal worktree pre-push entrypoint")
    guard_push.add_argument("lease_id")
    guard_push.add_argument("--actor", default="lease-worktree")

    sync = commands.add_parser("sync")
    sync.add_argument("lease_id")
    sync.add_argument("--actor", default="branch-manager")

    submit = commands.add_parser("submit")
    submit.add_argument("lease_id")
    submit.add_argument("--patch", type=Path, required=True)
    submit.add_argument("--lease-token", required=True)
    submit.add_argument("--message", required=True)
    submit.add_argument("--actor", required=True)

    open_pr = commands.add_parser("open-pr")
    open_pr.add_argument("lease_id")
    open_pr.add_argument("--title", required=True)
    open_pr.add_argument("--body", default="")
    open_pr.add_argument("--actor", required=True)

    review = commands.add_parser("review-status")
    review.add_argument("lease_id")
    review.add_argument("--actor", default="branch-manager")

    lease_check = commands.add_parser("lease-check")
    lease_check.add_argument("lease_id")
    lease_check.add_argument("--actor", default="branch-manager")

    merge = commands.add_parser("merge")
    merge.add_argument("lease_id")
    merge.add_argument("--owner-approved-by", required=True)
    merge.add_argument("--reason", required=True)
    merge.add_argument("--actor", default="branch-manager")

    archive = commands.add_parser("archive")
    archive.add_argument("lease_id")
    archive.add_argument("--disposition", required=True)
    archive.add_argument("--actor", required=True)

    restore = commands.add_parser("restore")
    restore.add_argument("archive_id")
    restore.add_argument("--target", type=Path, required=True)
    restore.add_argument("--actor", required=True)
    restore.add_argument("--apply", action="store_true")

    close = commands.add_parser("close")
    close.add_argument("lease_id")
    close.add_argument("--actor", required=True)
    close.add_argument("--apply", action="store_true")

    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--actor", default="branch-manager")
    reconcile.add_argument("--apply", action="store_true",
                           help="mark drift UNKNOWN_REQUIRES_OWNER; never deletes")

    backup = commands.add_parser("backup")
    backup.add_argument("--dest", type=Path, action="append", required=True)
    backup.add_argument("--actor", required=True)

    unlock = commands.add_parser("emergency-unlock")
    unlock.add_argument("--actor", required=True)
    unlock.add_argument("--reason", required=True)
    unlock.add_argument("--work-id", default="")
    unlock.add_argument("--lease-id", default="")

    commands.add_parser("policy-inventory")

    repository_inventory = commands.add_parser("repository-inventory")
    repository_inventory.add_argument("repository")

    preserve = commands.add_parser("preserve-repository")
    preserve.add_argument("repository")
    preserve.add_argument("--actor", required=True)
    preserve.add_argument("--disposition", required=True)
    preserve.add_argument("--apply", action="store_true")

    exception_request = commands.add_parser("exception-request")
    exception_request.add_argument("--requested-by", required=True)
    exception_request.add_argument("--repository", required=True)
    exception_request.add_argument("--capability", action="append", required=True)
    exception_request.add_argument("--reason", required=True)
    exception_request.add_argument("--work-id", default="")
    exception_request.add_argument("--ticket", default="")
    exception_request.add_argument("--branch-ref", default="")
    exception_request.add_argument("--path", action="append", default=[])
    exception_request.add_argument("--requested-hours", type=int, default=2)

    exception_status = commands.add_parser("exception-status")
    exception_status.add_argument("exception_id", nargs="?", default="")
    exception_status.add_argument("--requested-by", default="")

    exception_decide = commands.add_parser("exception-decide")
    exception_decide.add_argument("exception_id")
    exception_decide.add_argument("--decision", choices=("approve", "deny"), required=True)
    exception_decide.add_argument("--decided-by", required=True)
    exception_decide.add_argument("--reason", required=True)
    exception_decide.add_argument("--capability", action="append")
    exception_decide.add_argument("--expires-hours", type=int, default=2)
    exception_decide.add_argument("--max-uses", type=int, default=1)
    return parser


def run(args: argparse.Namespace) -> dict[str, Any]:
    manager = bm.BranchManager(args.root, args.repositories)
    if args.command == "request":
        return manager.request(
            requester=args.requester, assigned_agent=args.agent, purpose=args.purpose,
            repositories=args.repos, path_scope=parse_json(args.scope_json, dict),
            acceptance_tests=args.acceptance, priority=args.priority,
            expires_hours=args.expires_hours, actor=args.actor,
        )
    if args.command == "allocate":
        return manager.allocate(args.work_id, agent_identity=args.agent_identity, actor=args.actor, apply=args.apply)
    if args.command in {"status", "list"}:
        return manager.status(getattr(args, "work_id", ""))
    if args.command == "audit":
        return manager.verify_event_chain()
    if args.command == "renew":
        return manager.renew(args.lease_id, hours=args.hours, actor=args.actor)
    if args.command == "guard-push":
        return manager.guard_push(args.lease_id, sys.stdin.read(), actor=args.actor)
    if args.command == "sync":
        return manager.sync_lease_head(args.lease_id, actor=args.actor)
    if args.command == "submit":
        return manager.submit_patch(
            args.lease_id, args.patch, lease_token=args.lease_token,
            actor=args.actor, message=args.message,
        )
    if args.command == "open-pr":
        return manager.open_pr(args.lease_id, title=args.title, body=args.body, actor=args.actor)
    if args.command == "review-status":
        return manager.review_status(args.lease_id, actor=args.actor)
    if args.command == "lease-check":
        return manager.publish_lease_check(args.lease_id, actor=args.actor)
    if args.command == "merge":
        return manager.merge(args.lease_id, owner_approved_by=args.owner_approved_by,
                             reason=args.reason, actor=args.actor)
    if args.command == "archive":
        return manager.archive(args.lease_id, disposition=args.disposition, actor=args.actor)
    if args.command == "restore":
        return manager.restore_archive(args.archive_id, target=args.target, actor=args.actor, apply=args.apply)
    if args.command == "close":
        return manager.close(args.lease_id, actor=args.actor, apply=args.apply)
    if args.command == "reconcile":
        return manager.reconcile(actor=args.actor, apply=args.apply)
    if args.command == "backup":
        return manager.backup(args.dest, actor=args.actor)
    if args.command == "emergency-unlock":
        return manager.emergency_unlock(actor=args.actor, reason=args.reason,
                                        work_id=args.work_id, lease_id=args.lease_id)
    if args.command == "policy-inventory":
        return manager.policy_inventory()
    if args.command == "repository-inventory":
        return manager.repository_inventory(args.repository)
    if args.command == "preserve-repository":
        return manager.preserve_repository(
            args.repository, actor=args.actor, disposition=args.disposition, apply=args.apply,
        )
    if args.command == "exception-request":
        return manager.request_exception(
            requested_by=args.requested_by, repository=args.repository,
            capabilities=args.capability, reason=args.reason, work_id=args.work_id,
            ticket=args.ticket, branch_ref=args.branch_ref, paths=args.path,
            requested_hours=args.requested_hours,
        )
    if args.command == "exception-status":
        return manager.exception_status(args.exception_id, requested_by=args.requested_by)
    if args.command == "exception-decide":
        return manager.decide_exception(
            args.exception_id, decision=args.decision, decided_by=args.decided_by,
            reason=args.reason, capabilities=args.capability,
            expires_hours=args.expires_hours, max_uses=args.max_uses,
        )
    raise AssertionError(args.command)


def main(argv: list[str] | None = None) -> int:
    try:
        result = run(build().parse_args(argv))
    except bm.BranchManagerError as exc:
        emit(exc.receipt())
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        emit({"ok": False, "error_code": "INVALID_ARGUMENT", "detail": str(exc)})
        return 2
    emit(result)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
