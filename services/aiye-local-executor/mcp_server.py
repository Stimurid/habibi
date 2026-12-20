"""MCP stdio front for the AIYE local executor, so HESTIA (OpenClaw) can delegate
bounded work to the coding-agent CLIs through the same queue ChatGPT/AIYE uses.

Tools: executor_route, executor_submit, executor_transcribe, executor_status, executor_list, executor_cancel.
Deliberately absent: starting/stopping the supervisor (HESTIA must not run a second
worker; submit reuses the running supervisor or starts the single one).
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex  # noqa: E402
import branch_manager as bm  # noqa: E402
import handshake  # noqa: E402
from handoff_policy import handoff  # noqa: E402

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

ROOT = ex.DEFAULT_ROOT
CLIENT = "HESTIA"
SOURCE = "mcp"  # entry point recorded on submitted jobs; remote_dispatch.py sets "chatgpt_facade"
TAIL_CHARS = 6000

mcp = MCPServer("aiye-executor", instructions=handshake.HANDSHAKE)

# Avito is a native Hub tool; each call gets an auditable order/receipt.
from avito_hub_tools import avito_order as _avito_order, avito_order_status as _avito_order_status
from avito_hub_tools import (
    avito_chats as _avito_chats, avito_messages as _avito_messages,
    avito_open_conversation as _avito_open_conversation,
    avito_prepare_message as _avito_prepare_message,
    avito_send_prepared as _avito_send_prepared,
    avito_message_status as _avito_message_status,
    avito_recent_messages as _avito_recent_messages,
)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_search(query: str, max_price_rub: int | None = None,
                          limit: int = 20, ticket: str = "AVITO-SEARCH-001") -> dict[str, Any]:
    """Search current Avito ads using authenticated AORUS Chrome, record a Hub order and return listings."""
    return _avito_order(query, max_price_rub=max_price_rub, limit=limit,
                        only_new=False, ticket=ticket, requester=CLIENT)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_watch(query: str, max_price_rub: int | None = None,
                         limit: int = 20, ticket: str = "AVITO-SEARCH-001") -> dict[str, Any]:
    """Check Avito for newly seen ads, record a Hub order, return unseen listings only."""
    return _avito_order(query, max_price_rub=max_price_rub, limit=limit,
                        only_new=True, ticket=ticket, requester=CLIENT)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_order_status(job_id: str) -> dict[str, Any]:
    """Read status and evidence for a previously submitted Avito Hub request."""
    return _avito_order_status(job_id)



@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_chats(limit: int = 30) -> dict[str, Any]:
    return _avito_chats(limit)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_messages(chat_id: str, limit: int = 40) -> dict[str, Any]:
    return _avito_messages(chat_id, limit)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_open_conversation(listing_url: str) -> dict[str, Any]:
    return _avito_open_conversation(listing_url)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_message_prepare(text: str, chat_id: str = '', listing_url: str = '', purpose: str = 'inquiry', campaign: str = 'default', max_price_rub: int | None = None) -> dict[str, Any]:
    return _avito_prepare_message(text, chat_id, listing_url, purpose, campaign, max_price_rub)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_avito_message_send(message_id: str) -> dict[str, Any]:
    return _avito_send_prepared(message_id)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_message_status(message_id: str) -> dict[str, Any]:
    return _avito_message_status(message_id)

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_avito_message_recent(limit: int = 20) -> dict[str, Any]:
    return _avito_recent_messages(limit)


# Ozon is a native Hub tool over the Ozon MCP service (reads + cart quantities only).
from ozon_hub_tools import (
    ozon_status as _ozon_status, ozon_search as _ozon_search,
    ozon_product as _ozon_product, ozon_cart as _ozon_cart,
    ozon_cart_set as _ozon_cart_set,
)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ozon_status(ticket: str = "OZON-STATUS-001") -> dict[str, Any]:
    """Read the Ozon session state: whether it still acts as the account and what the
    service is allowed to do (writes cover the cart, orders are off).

    The Ozon service (OzonMcp, http://127.0.0.1:8084/mcp) is never started by the hub:
    when it is down the answer is {"ok": false, "error": "ozon_service_down"}.
    """
    return _ozon_status(ticket=ticket, requester=CLIENT)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ozon_search(query: str, limit: int = 20, ticket: str = "OZON-SEARCH-001") -> dict[str, Any]:
    """Search the Ozon storefront and get product tiles (sku, title, price, link).
    limit is depth, not page size: pages are walked until that many results are found."""
    return _ozon_search(query, limit, ticket=ticket, requester=CLIENT)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ozon_product(sku: str, ticket: str = "OZON-PRODUCT-001") -> dict[str, Any]:
    """Read one Ozon product card by SKU: title, prices, variants, stock.
    For apparel use the variant SKU from the card, not the base one."""
    return _ozon_product(sku, ticket=ticket, requester=CLIENT)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ozon_cart(ticket: str = "OZON-CART-001") -> dict[str, Any]:
    """Read the Ozon cart: every item with its title, price, quantity and tick."""
    return _ozon_cart(ticket=ticket, requester=CLIENT)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_ozon_cart_set(sku: str, quantity: int, ticket: str = "OZON-CART-001") -> dict[str, Any]:
    """Set how many of a product sit in the Ozon cart (quantity 0 removes it).
    The cart is read back, so the answer carries the item count before and after.
    This changes the cart only: it does not order, pay or check anything out."""
    return _ozon_cart_set(sku, quantity, ticket=ticket, requester=CLIENT)


def _tail(path: Path) -> str:
    if not path.exists():
        return ""
    data = path.read_bytes()[-TAIL_CHARS * 4:]
    return data.decode("utf-8", errors="replace")[-TAIL_CHARS:]


@mcp.tool()
def executor_route(kind: str = "unknown", fast_path: bool = False, long_context: bool = False,
                   structured: bool = False) -> dict[str, Any]:
    """Preview which CLI agent and model agent=auto would pick. Submits nothing.

    kind: classification | extraction | reasoning | code | code-review | structured | unknown.
    """
    return ex.route({"kind": kind, "fast_path": fast_path, "long_context": long_context,
                     "structured": structured, "sensitive": False}, ROOT)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_projects(name: str = "") -> dict[str, Any]:
    """The hub's registry of projects: name, aliases and the ONE canonical checkout of each. Read-only.

    Order work by name: repo="<name or alias>" in executor_submit / executor_order (the hub resolves the path; do not guess paths).
    A name the hub does not know is refused with this list. A genuinely NEW project: mode=code with new_repo="<short-lowercase-name>"
    (refused when the name is, or is a variant of, a known project; created projects are registered automatically).
    name: optional; returns that one project or an UNKNOWN_PROJECT answer with the full list."""
    import project_registry as pr
    data = pr.load()
    if name.strip():
        entry = pr.find(name, data)
        if entry is None:
            return {"ok": False, "error": "UNKNOWN_PROJECT", "known": pr.known_text(data),
                    "if_new": "mode=code with new_repo=\"<short-lowercase-name>\""}
        return {"ok": True, "project": next(p for p in pr.catalog(data) if p["name"] == entry.get("name"))}
    return {"ok": True, "projects": pr.catalog(data), "duplicates_do_not_use": data.get("duplicates") or []}


def _branch_manager() -> bm.BranchManager:
    return bm.manager()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_request(
    requester: str, assigned_agent: str, purpose: str, repositories: list[str],
    path_scope: dict[str, list[str]], acceptance_tests: list[str], priority: str = "normal",
    expires_hours: int = bm.DEFAULT_LEASE_HOURS, actor: str = "owner",
) -> dict[str, Any]:
    """Create or queue a durable Work Order for the managed repositories."""
    return bm.receipt(lambda: _branch_manager().request(
        requester=requester, assigned_agent=assigned_agent, purpose=purpose,
        repositories=repositories, path_scope=path_scope, acceptance_tests=acceptance_tests,
        priority=priority, expires_hours=expires_hours, actor=actor,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_branch_allocate(
    work_id: str, agent_identity: str, actor: str = "branch-manager", apply: bool = False,
) -> dict[str, Any]:
    """Preview or allocate all repo leases and exact work/<WORK_ID> branches. Dry-run by default."""
    return bm.receipt(lambda: _branch_manager().allocate(
        work_id, agent_identity=agent_identity, actor=actor, apply=apply,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_branch_status(work_id: str = "") -> dict[str, Any]:
    """Read Work Orders, leases and free global/repository slots."""
    return bm.receipt(lambda: _branch_manager().status(work_id))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_renew(lease_id: str, actor: str, hours: int = bm.DEFAULT_LEASE_HOURS) -> dict[str, Any]:
    """Renew an active lease; expiry never causes automatic deletion."""
    return bm.receipt(lambda: _branch_manager().renew(lease_id, hours=hours, actor=actor))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_branch_sync(lease_id: str, actor: str = "branch-manager") -> dict[str, Any]:
    """Read back an agent's ordinary Git push, validate scope and persist the actual remote HEAD."""
    return bm.receipt(lambda: _branch_manager().sync_lease_head(lease_id, actor=actor))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_branch_submit(
    lease_id: str, lease_token: str, patch_text: str, message: str, actor: str,
) -> dict[str, Any]:
    """Validate a lease-bound patch, then let Branch Manager commit and push it."""
    return bm.receipt(lambda: _branch_manager().submit_patch_text(
        lease_id, patch_text, lease_token=lease_token, actor=actor, message=message,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_branch_open_pr(lease_id: str, title: str, body: str, actor: str) -> dict[str, Any]:
    """Open one canonical-repository draft PR from work/<WORK_ID> to main."""
    return bm.receipt(lambda: _branch_manager().open_pr(
        lease_id, title=title, body=body, actor=actor,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_branch_lease_check(lease_id: str, actor: str = "branch-manager") -> dict[str, Any]:
    """Revalidate GitHub files/head/branch/scope and publish branch-manager/lease."""
    return bm.receipt(lambda: _branch_manager().publish_lease_check(lease_id, actor=actor))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_branch_review_status(lease_id: str, actor: str = "branch-manager") -> dict[str, Any]:
    """Read approvals and exact required checks, persisting the evidence receipt."""
    return bm.receipt(lambda: _branch_manager().review_status(lease_id, actor=actor))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True))
def executor_branch_merge(
    lease_id: str, owner_approved_by: str, reason: str, actor: str = "branch-manager",
) -> dict[str, Any]:
    """Merge only a fully checked PR with explicit owner identity and reason."""
    return bm.receipt(lambda: _branch_manager().merge(
        lease_id, owner_approved_by=owner_approved_by, reason=reason, actor=actor,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_archive(lease_id: str, disposition: str, actor: str) -> dict[str, Any]:
    """Create a hashed bundle/dirty-state archive and prove a fresh restore."""
    return bm.receipt(lambda: _branch_manager().archive(
        lease_id, disposition=disposition, actor=actor,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_restore(
    archive_id: str, target: str, actor: str, apply: bool = False,
) -> dict[str, Any]:
    """Preview or restore a verified archive to a new local path. Dry-run by default."""
    return bm.receipt(lambda: _branch_manager().restore_archive(
        archive_id, target=Path(target), actor=actor, apply=apply,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True))
def executor_branch_close(lease_id: str, actor: str, apply: bool = False) -> dict[str, Any]:
    """Preview or delete a branch/worktree only after proof. Dry-run by default."""
    return bm.receipt(lambda: _branch_manager().close(lease_id, actor=actor, apply=apply))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_branch_audit() -> dict[str, Any]:
    """Verify the tamper-evident Branch Manager event hash chain."""
    return bm.receipt(lambda: _branch_manager().verify_event_chain())


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_branch_reconcile(actor: str = "branch-manager", apply: bool = False) -> dict[str, Any]:
    """Report drift; apply only places uncertain leases on hold and never deletes."""
    return bm.receipt(lambda: _branch_manager().reconcile(actor=actor, apply=apply))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_branch_policy_inventory() -> dict[str, Any]:
    """Branch-policy coverage for every Hub-registered Git checkout.

    Explicit consolidated repositories are enforce; canonical projects not yet consolidated are observe;
    duplicate/donor and unknown persistent repositories are hold. No repository is silently treated as consolidated.
    """
    return bm.receipt(lambda: _branch_manager().policy_inventory())


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_branch_repository_inventory(repository: str) -> dict[str, Any]:
    """Read refs, worktrees, dirty state, stashes, reflogs and unique commit counts for one managed repository."""
    return bm.receipt(lambda: _branch_manager().repository_inventory(repository))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_preserve_repository(
    repository: str, actor: str, disposition: str, apply: bool = False,
) -> dict[str, Any]:
    """Preview or create a verified all-refs bundle and hashed dirty-state archive. Never deletes or merges."""
    return bm.receipt(lambda: _branch_manager().preserve_repository(
        repository, actor=actor, disposition=disposition, apply=apply,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_exception_request(
    requested_by: str, repository: str, capabilities: list[str], reason: str,
    work_id: str = "", ticket: str = "", branch_ref: str = "",
    paths: list[str] | None = None, requested_hours: int = 2,
) -> dict[str, Any]:
    """Ask the owner for a narrow, expiring branch-policy exception. A request grants nothing.

    Allowed capabilities are returned on validation errors. Direct default-branch push, force-push, deleting the
    default branch, bypassing checks/owner review, disabling rulesets, skipping archive proof, tag rewrites,
    credential sharing and destructive unknown cleanup are never waivable.
    """
    return bm.receipt(lambda: _branch_manager().request_exception(
        requested_by=requested_by, repository=repository, capabilities=capabilities, reason=reason,
        work_id=work_id, ticket=ticket, branch_ref=branch_ref, paths=paths,
        requested_hours=requested_hours,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_branch_exception_status(exception_id: str = "", requested_by: str = "") -> dict[str, Any]:
    """Read one exception request or the latest requests by an agent identity."""
    return bm.receipt(lambda: _branch_manager().exception_status(exception_id, requested_by=requested_by))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_branch_exception_decide(
    exception_id: str, decision: str, decided_by: str, reason: str,
    capabilities: list[str] | None = None, expires_hours: int = 2, max_uses: int = 1,
) -> dict[str, Any]:
    """Approve or deny a pending exception from a non-agent Hub surface.

    This remains the existing minimal boundary: the ordinary agent MCP surface is refused; any non-agent Hub facade
    may decide. decided_by is only an audit label, not authentication. Approval can only narrow the request.
    """
    if SOURCE != "chatgpt_facade":
        return {"ok": False, "error_code": "NON_AGENT_SURFACE_REQUIRED",
                "detail": "the ordinary agent MCP surface may request exceptions but cannot decide them"}
    return bm.receipt(lambda: _branch_manager().decide_exception(
        exception_id, decision=decision, decided_by=decided_by, reason=reason,
        capabilities=capabilities, expires_hours=expires_hours, max_uses=max_uses,
    ))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_models() -> dict[str, Any]:
    """Which providers (agent=) and models the hub can run, their cheap/standard/premium rungs, who is available right now, and
    how to ask for an exact model (e.g. MiniMax M3 = agent="opencode", model="minimax/MiniMax-M3"). Read-only. The hub is the model router."""
    import model_catalog
    try:
        not_ready = set(ex.not_ready_providers(ROOT))
    except Exception:  # noqa: BLE001 - a probe failure must not hide the catalogue
        not_ready = set()
    return model_catalog.build(not_ready)


@mcp.tool()
def executor_submit(prompt: str, agent: str = "auto", kind: str = "unknown", mode: str = "audit",
                    allow_edits: bool = False, repo: str = "", ref: str = "",
                    host: str = "local",
                    max_seconds: int = 900, max_turns: int | None = None, purpose: str = "",
                    model: str = "", fast_path: bool = False, long_context: bool = False,
                    structured: bool = False, sensitive: bool = False,
                    role: str = "", model_tier: str = "", extra_high: bool = False,
                    unit_size: str = "", after: str = "", ticket: str = "",
                    experiment: str = "", decision_id: str = "",
                    goal_doc: str = "", outcome: str = "", goal_refs: list[str] | None = None,
                    drive_tools: bool | None = None, allow_missing_sources: bool = False,
                    tools: list[str] | None = None,
                    project_target: str = "", actor_mount: str = "",
                    allow_commands: list[str] | None = None, new_repo: str = "",
                    auto_plan_if_oversized: bool | None = None,
                    expected_outputs: list[str] | None = None,
                    effort: str = "", required_artifacts: list[str] | None = None,
                    required_sections: list[str] | None = None,
                    defer_ok: bool = False, prefer_queue: bool = False,
                    reason: str = "", reason_note: str = "", own_share: str = "",
                    branch_exception_id: str = "", branch_requested_by: str = "", branch_work_id: str = "",
                    path_scope: list[str] | None = None,
                    in_place: bool = False, worktree: bool = False) -> dict[str, Any]:
    """Queue a bounded job for a coding-agent CLI.

    DEFAULT (owner 2026-12-07): a code job on an existing repo with agent claude/codex/codex2 works DIRECTLY in the project's own folder on its current
    branch when that folder is clean and free (no private worktree, no new branch); when it ends the hub COMMITS the work and, if the job SUCCEEDED and its
    hub tests did not fail, PUSHES the branch (fast-forward only). The receipt carries in_place_publish {commit, pushed, error}. worktree=true asks for the old
    private worktree on a side branch. A dirty or busy folder falls back to a worktree.
    in_place (optional, true = demand it): a code job that works DIRECTLY in the project's own folder on its current branch instead of a private
    worktree on a side branch; refused with IN_PLACE_DIRTY / IN_PLACE_BUSY instead of falling back. Needs mode=code, an existing repo
    (name or path), agent=claude|codex|codex2, a CLEAN working tree (else IN_PLACE_DIRTY), no ref/after; one in-place job per project at a time
    (else IN_PLACE_BUSY). New files and subfolders are allowed but must follow the project's structure (the agent is told; the receipt carries
    in_place_layout warnings). Use it for a single job the owner is waiting for; parallel or risky work should keep the default worktree.

    own_share (REQUIRED from a chat/ChatGPT caller, owner rule 2026-12-01): one sentence on what YOU take for yourself of this work.
    If you take nothing, give reason (below) instead. A chat order with neither is refused with OWN_SHARE_REQUIRED and nothing is queued.

    BRANCH POLICY: path_scope=[repo-relative file/directory prefixes] is the normal no-confirmation route for bounded work
    in an unconsolidated/unknown repository. It forces an isolated worktree, verifies every committed and uncommitted path
    before the Hub snapshot, and never pushes or merges. Without path_scope, code work in an enforce/hold repository is
    refused unless branch_exception_id names an approved, unexpired grant bound to branch_requested_by, this repository
    and optional branch_work_id/ticket/ref. Canonical projects still in observe mode are admitted with an audited warning.

    reason (optional, but state it when you are a chat): WHY this goes to the hub instead of being done by the caller:
    parallelize (split your own work) | other_model (needs a different model than you) | independent_judge (independent
    review/judge) | long_running (too long for the chat to wait) | needs_local_access (needs a repo/machine you lack) |
    other (+ reason_note). Small chat-doable tasks on a paid provider without a reason are still accepted, but the reply
    carries advice `chat_reason_hint`. The hub records reason and source and counts them in `stats`.
 host names an explicit read-only SSH worker; remote code is P3.
    defer_ok/prefer_queue let a web-order client hold the job in the defer queue instead of running it now.

    max_turns is optional; omit it and the hub picks a sensible budget (default 100, floored at 40 for
    implement/fix/review/analyze/plan on claude/codex/codex2/cursor unless experiment is set).

    TASK PASSPORT: when the job concerns a project or a named organ (project_target / actor_mount), pass
    goal_doc = link to the project / target-image Google Doc, outcome = what must be TRUE at the end,
    goal_refs = other links. They go in front of the work item. Without goal_doc the reply carries a
    `no_goal_doc` warning (the job is still queued).

    MODELS: say what the job is FOR with role = implement | fix | review | analyze | plan | classify;
    the hub picks the model. The cheaper rung codes well-specified units; the premium (bigger-context)
    rung holds analysis/planning; review defaults to Sol. extra_high=True or model_tier="extra"
    requests Astra on auto review. unit_size = tiny|small|medium|large|xlarge marks a known unit size
    (tiny forces cheap for implement/fix/classify; xlarge floors at standard); omit it to keep prior routing
    (the class is still recorded from prompt length). Kill switch AIYE_UNIT_SIZE=off. Coding is capped at each
    provider's ceiling in models.json; top models require recorded owner_approved. The reply carries `advice`
    for permitted choices. To deliberately send a model to an unusual job pass experiment="why": advice is
    silenced and the job is counted separately.
    after=<job_id> makes this job wait for that one (ref="@after" starts from its committed branch);
    allow_commands=[prefix] (claude only) is honoured only for prefixes the OWNER granted with `executor.py grant-command`; others are dropped with advice.
    ticket= is REQUIRED (the work line key, e.g. HUB-ROUTING-001; without it the call is refused and nothing is queued). Rate results with executor_rate so executor_stats can guide later calls.

    agent="auto" picks by kind/flags from routing_rules.json, skipping providers without
    readiness receipts. mode="audit" is read-only; mode="code" needs allow_edits=true and an
    owner-authorized scope. repo is a project NAME or alias from executor_projects (preferred: the hub resolves the canonical path; an unknown name is refused with the
    list; a new project goes in new_repo) or a git top-level path under C:\\projects; work runs in an
isolated worktree on branch aiye/exec-<id>, never merged or pushed. Returns job_id; poll
    executor_status. Exit 0 proves CLI completion, not quality.
    The submit result also carries a binding RDC-conservation handoff (remote_handoff): do NOT
    poll this job with RDC; the local supervisor monitors the work.
    effort = low | medium | high | xhigh | max (optional): reasoning effort. Applied to claude (--effort) and codex/codex2
    (model_reasoning_effort; max is sent as xhigh); other agents record effort_applied=false in the receipt. Omit = the CLI
    default. High levels cost more tokens/time (an `effort_costs_more` advice appears).
    required_artifacts = [file or glob in the job workspace] and required_sections = [heading] (optional): a deterministic
    check after the agent finishes; anything missing/empty turns the job into FAILED REQUIRED_ARTIFACT_MISSING
    (receipt.missing_required) and cancels `after` dependents. No model is called.
    Google Drive: when the job mentions a drive.google.com / docs.google.com link or drive:ID (or drive_tools=true), the agent gets
    the hub's Drive MCP tools (drive_search, drive_read, drive_list_folder, drive_download; edit tools in code mode) and reads
    Drive itself. If the hub's Drive access is broken the job fails at once with SOURCE_UNAVAILABLE (no model run) unless
    allow_missing_sources=true; drive_tools=false never attaches them.
    tools=[...] (optional): more MCP servers for the agent from the hub's registry job_tools.json — proteus (read only),
    paper-search, scihub, indago, transcribe, drive. proteus/paper-search/scihub also attach by themselves when the job
    text names them. Every agent CLI gets the same set; receipt.tools lists what was attached.
    auto_plan_if_oversized=true (or hub AIYE_AUTO_PLAN=on): if too_big/oversized_job advice fires
    on a code job with a repo, the hub creates an executor_plan instead and returns plan_id/PLANNING
    with that advice; the owner's plan accept is unchanged. Default off when omitted.
    """
    import toobig
    import chat_reason
    refused = chat_reason.own_share_refusal(SOURCE, own_share, reason, reason_note)
    if refused:
        return refused
    spec = {"prompt": prompt, "agent": agent, "kind": kind, "mode": mode, "host": host, "own_share": own_share or None,
            "in_place": True if in_place else (False if worktree else None),
            "allow_edits": allow_edits, "repo": repo or None, "new_repo": new_repo or None, "ref": ref,
            "max_seconds": max_seconds, "purpose": purpose,
            "model": model, "fast_path": fast_path, "long_context": long_context,
            "structured": structured, "sensitive": sensitive, "client": CLIENT, "order_source": SOURCE,
            "reason": reason or None, "reason_note": reason_note or None,
            "branch_exception_id": branch_exception_id or None,
            "branch_requested_by": branch_requested_by or None,
            "branch_work_id": branch_work_id or None,
            "path_scope": path_scope or None,
            "role": role or None, "model_tier": model_tier or None, "extra_high": extra_high,
            "unit_size": unit_size or None,
            "after": after or None,
            "ticket": ticket or None, "experiment": experiment or None,
            "decision_id": decision_id or None,
            "goal_doc": goal_doc or None, "outcome": outcome or None, "goal_refs": goal_refs or [],
            "drive_tools": drive_tools, "allow_missing_sources": bool(allow_missing_sources), "tools": tools or None,
            "project_target": project_target or None, "actor_mount": actor_mount or None,
            "allow_commands": allow_commands or None,
            "expected_outputs": expected_outputs or None, "defer_ok": defer_ok, "prefer_queue": prefer_queue,
            "effort": effort or None, "required_artifacts": required_artifacts or None,
            "required_sections": required_sections or None}
    if max_turns is not None:
        # Omitted lets the hub's own default (and its role/agent floor) apply instead of a fixed
        # CLI-wide number (HUB-TURNS-DEFAULT-002).
        spec["max_turns"] = max_turns
    if auto_plan_if_oversized is not None:
        spec["auto_plan_if_oversized"] = bool(auto_plan_if_oversized)
    try:
        jid = ex.submit(ROOT, spec)
    except toobig.AutoPlanHandover as hand:
        pid = ex.start_daemon(ROOT)
        return {"ok": True, "plan_id": hand.rec["plan_id"], "state": hand.rec["state"],
                "planner_job": hand.rec["planner_job"], "advice": hand.advice,
                "supervisor_pid": pid}
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    try:
        deferred = ex.maybe_defer(ROOT, jid, defer_ok, prefer_queue)
    except (ValueError, RuntimeError):
        # Order creation is optional. If it fails, preserve the already queued job.
        deferred = None
    if deferred:
        return {"ok": True, **deferred}
    spec_saved = ex.json_read(ex.job_dir(ROOT, jid) / "spec.json")
    pid = ex.start_daemon(ROOT)
    queued_ahead = [s["job_id"] for s in _jobs() if s.get("state") in ("QUEUED", "RUNNING")
                    and s["job_id"] != jid]
    return {"ok": True, "job_id": jid, "state": "QUEUED", "agent": spec_saved["agent"],
            "host": spec_saved.get("host") or "local",
            "repo": spec_saved.get("repo"), "repo_state": spec_saved.get("repo_state"),
            "base_ref": spec_saved.get("base_ref"), "base_sha": spec_saved.get("base_sha"),
            "model": spec_saved.get("model", "") or "(cli default)", "model_tier": spec_saved.get("model_tier"),
            "role": spec_saved.get("role"), "ticket": spec_saved.get("ticket"),
            "reason": spec_saved.get("order_reason"), "source": spec_saved.get("order_source"),
            "advice": spec_saved.get("advice") or [], "routing": spec_saved.get("routing"),
            "rerouted_to_organ": bool(spec_saved.get("rerouted_to_organ")),
            "organ": spec_saved.get("organ"),
            "supervisor_pid": pid, "jobs_ahead": queued_ahead,
            "remote_handoff": handoff(jid, job_path=ex.job_dir(ROOT, jid))}


@mcp.tool()
def executor_transcribe(source: str, ticket: str, language: str = "ru",
                        deliver_inbox: bool = False, max_seconds: int = 21600) -> dict[str, Any]:
    """Queue a local Whisper organ job. No language model is started.

    source: local path, drive:ID, url:https://..., youtube:URL, or plaud:<recording id>.
    Audio to text must use this tool (or `aiye-exec transcribe`), never a coding agent.
    SUCCEEDED only when transcript.txt exists and is larger than 500 bytes.
    """
    spec = {"kind": "organ", "organ": "transcribe", "source": source, "language": language,
            "deliver_inbox": deliver_inbox, "ticket": ticket, "max_seconds": max_seconds,
            "prompt": f"transcribe {source}", "client": CLIENT}
    try:
        jid = ex.submit(ROOT, spec)
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    spec_saved = ex.json_read(ex.job_dir(ROOT, jid) / "spec.json")
    pid = ex.start_daemon(ROOT)
    return {"ok": True, "job_id": jid, "state": "QUEUED", "agent": spec_saved["agent"],
            "organ": spec_saved.get("organ"), "source": spec_saved.get("source"),
            "ticket": spec_saved.get("ticket"), "advice": spec_saved.get("advice") or [],
            "supervisor_pid": pid}


@mcp.tool()
def executor_procedures(repo: str | None = None, ref: str | None = None) -> dict[str, Any]:
    """Catalog of registered procedures (read-only): id, title, project, allowed params, test bounds, acceptance
    criteria, cleanup, live or not. Without repo: the hub's own passports. With repo (+ ref, default HEAD): the
    passports committed in that project under hub-procedures/<id>.json; each entry has the exact `call` to use."""
    import procedures
    try:
        return {"ok": True, "procedures": procedures.catalog(repo, ref)}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_procedure(name: str, ticket: str, params: dict | None = None, repo: str | None = None,
                       ref: str | None = None) -> dict[str, Any]:
    """Run one procedure by name. No language model is started. Runs at once, no owner step: a committed
    passport is the permission.

    repo + ref: the passport is hub-procedures/<name>.json in that project commit (ref = commit or branch, pinned
    to a full SHA). Without repo: a hub passport. params: only names/values the passport allows.
    Secrets, bot tokens, account sessions, invitations stay on the host inside the procedure: never read, write
    or pass them through a chat. The receipt (executor_report) lists each acceptance criterion PASS/FAIL, test
    counts, where it ran and the cleanup done.
    NEW OPERATION? Do not write the passport or its script in this chat. Order it with executor_order in the
    project's repo, in a few neutral words (ticket + goal + 'write hub-procedures/<name>.json and its script per
    services/aiye-local-executor/procedures/README.md'); the hub's agent writes and commits it; then call this
    tool with name + repo + the commit from that order's report.
    """
    import procedures
    try:
        return procedures.submit(name, ticket, params or {}, client=CLIENT, root=ROOT, repo=repo, ref=ref)
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_status(job_id: str) -> dict[str, Any]:
    """Status, receipt (when finished) and the tail of stdout/stderr for one job."""
    try:
        folder = ex.job_dir(ROOT, job_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not folder.exists():
        return {"ok": False, "error": "unknown job"}
    receipt = folder / "receipt.json"
    return {"ok": True, "status": ex.job_status(ROOT, job_id),
            "receipt": ex.json_read(receipt) if receipt.exists() else None,
            "stdout_tail": _tail(folder / "stdout.log"),
            "stderr_tail": _tail(folder / "stderr.log")}


def _jobs() -> list[dict[str, Any]]:
    out = []
    for folder in sorted((ROOT / "jobs").glob("jx-*")):
        item = ex.json_read_safe(folder / "status.json")
        if item is not None:
            out.append(item)
        elif (folder / "status.json").exists():
            out.append({"job_id": folder.name, "state": "UNREADABLE", "note": "damaged state file: run `executor.py recover`"})
    return out


@mcp.tool()
def executor_watch(refresh: bool = False) -> dict[str, Any]:
    """READ-ONLY. The hub's own control summary, collected by the hub every 20 minutes (stuck/queued/failed/empty jobs,
    supervisor heartbeat, ports 8765/8766; exhausted provider limits are only the informational `summary.limits_exhausted`, not anomalies). Returns `signal` CONTROL_RUNNING or CONTROL_NOT_RUNNING (the
    last summary is older than 40 minutes: control is NOT working, say so), `age_minutes`, and `summary` with a readable
    `line`, `verdict` OK/ANOMALY and `anomalies`. Use it for your hourly check instead of polling the hub: confirm the
    summary is fresh and report its line. refresh=true also collects live (still read-only, nothing is written or sent)."""
    import watch
    out = watch.read_latest(ROOT)
    if refresh:
        out["live"] = watch.collect(ROOT)
    return out


@mcp.tool()
def executor_list(active_only: bool = True, limit: int = 20) -> dict[str, Any]:
    """List jobs (newest last). active_only keeps QUEUED and RUNNING."""
    jobs = _jobs()
    if active_only:
        jobs = [j for j in jobs if j.get("state") in ("QUEUED", "RUNNING")]
    return {"ok": True, "jobs": jobs[-max(1, min(limit, 200)):]}


@mcp.tool()
def executor_recommend_action(request: dict[str, Any]) -> dict[str, Any]:
    """READ-ONLY. Call BEFORE submitting work or asking the user to do something by hand: compares the ways to get
    the task done (delegate to the hub, ask the user, reuse a Git donor, an existing tool, a physical path, ...) by
    cost RANGES (time, money, user attention/actions/switches, setup, maintenance, risk) and quality, and returns
    RECOMMEND / RESEARCH / ABSTAIN with the reasons. The hub adds its own live `delegate_to_hub` option (provider
    readiness, budget, queue, history, model advice). You add other ways in `alternatives` (compact form; send
    {"template": true} to get the schema). Nothing is submitted or executed. If the hub option wins, `submit_hint`
    holds agent/model/role and a `decision_id`: pass decision_id to executor_submit to link the receipt.
    Ranges overlapping means the planner abstains rather than pretending to know."""
    import recommend
    if request.get("template"):
        return {"ok": True, "template": recommend.template()}
    try:
        out = recommend.recommend(ROOT, request)
    except (ValueError, KeyError, RuntimeError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    out.pop("planner", None)
    return {"ok": True, **out}


@mcp.tool()
def executor_report(job_id: str) -> dict[str, Any]:
    """READ FIRST when a job finished: human-readable report (what was produced: files, diffstat, commits, committed or
    not; tests the agent CLAIMED; the agent's final message; who must act next). SUCCEEDED/exit 0 alone says nothing
    about whether the work was done; the report's verdict line does."""
    try:
        folder = ex.job_dir(ROOT, job_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    path = folder / "report.md"
    if not path.exists():
        return {"ok": False, "error": "no report yet (job unfinished or older than reports)"}
    rec = ex.json_read(folder / "receipt.json") if (folder / "receipt.json").exists() else {}
    return {"ok": True, "outcome": rec.get("outcome"), "state": rec.get("state"), "quality": rec.get("quality"),
            "report": path.read_text(encoding="utf-8")}


@mcp.tool()
def executor_report_rdc(calls_used: int, calls_limit: int = 10000, source: str = "chat status tool") -> dict[str, Any]:
    """Report the Remote Desktop Commander (RDC) monthly call counter to the hub's panel. Call it after you read the remote status tool
    ("Remote MCP calls left this month": calls_used = limit - left) or the usage page; the hub cannot read it by itself. Costs no RDC call."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
    import rdc_usage
    try:
        rec = rdc_usage.save(int(calls_used), int(calls_limit), str(source))
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}
    rdc_usage.observation()
    return {"ok": True, "recorded": rec, "left": rec["limit"] - rec["used"]}


@mcp.tool()
def executor_order(order: dict[str, Any]) -> dict[str, Any]:
    """ONE call for a whole chain - and the right size for most real work: give a GOAL (a whole feature/module/refactor), not a crumb; trust the agent.
    A failed hub test is sent back to the author automatically (fix_cycles, default 2, max 3) before the review runs.
    order = {goal (REQUIRED: what must be true at the end), references[], scenarios[], ticket, client,
    repo (optional), ref, outcome (acceptance), urgency, deliver_by, decision_id,
    after_pr (optional predecessor PR number; Hub verifies merge into the protected base before queueing),
    after_ticket (alternative predecessor ticket before a PR exists; Hub waits for one canonical same-repo PR, then verifies merge),
    branch_exception_id / branch_requested_by / branch_work_id (only for an approved bounded legacy-write exception),
    author: {prompt, role, agent, model_tier, ...}, tests: true|false, review: {prompt, agent, ...} (optional),
    publish: {mode: none|draft_pr} (stage 2, recorded only), own_share (REQUIRED from a chat: what you take for yourself, one sentence)
    or reason (if you take nothing, say why); neither -> OWN_SHARE_REQUIRED, nothing queued}.
    With a repo: the author works in an isolated branch, the HUB runs the project's tests (commands declared in the project's
    .aiye/pipeline.json at the base ref, else the hub's defaults; never taken on the author's word), a reviewer on a different
    agent starts from the author's committed snapshot with the hub's facts in front of its prompt, and is cancelled if the
    hub-run tests failed. Without a repo: an author job whose result is the text in its report. Poll with executor_order_status
    only if you must; results are in the job reports (executor_report)."""
    import pipeline
    import chat_reason
    refused = chat_reason.own_share_refusal(SOURCE, (order or {}).get("own_share"), (order or {}).get("reason"), (order or {}).get("reason_note"))
    if refused:
        return refused
    try:
        record = pipeline.create_order(ROOT, order, ex.submit, lambda r, j: ex.json_read(ex.job_dir(r, j) / "spec.json"),
                                       estimate=ex.plan_estimator(ROOT, str(order.get("urgency") or "now")))
    except pipeline.GoalRequired as exc:
        return {"ok": False, "error": "GOAL_REQUIRED", "what_to_do": pipeline.GoalRequired.HELP, "detail": str(exc)[:80]}
    except (ValueError, RuntimeError, KeyError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, **ex.start_daemon_soft(ROOT, record)}


@mcp.tool()
def executor_plan(request: dict[str, Any]) -> dict[str, Any]:
    """GOAL -> plan. request = {goal (REQUIRED), references[] (strings are pointers the executors CANNOT read unless inside `repo`; to hand over
    file contents pass {"name": ..., "text": ...} excerpts), scenarios[], repo (optional), ref, ticket, client, urgency, deliver_by, decision_id}.
    A planner job splits the goal into moves (cheap workers do the bulk, a stronger model assembles and verifies at the end) and the hub
    adds a forecast. Poll executor_plan_status until it says PROPOSED, SHOW the moves and the forecast to the owner, and on his yes call
    executor_plan_accept (one decision). A chat must also pass own_share (what you take yourself) or reason (why nothing), else OWN_SHARE_REQUIRED. No goal: GOAL_REQUIRED - restore it from your own context or ask the owner in YOUR chat."""
    import pipeline, plan
    import chat_reason
    refused = chat_reason.own_share_refusal(SOURCE, (request or {}).get("own_share"), (request or {}).get("reason"), (request or {}).get("reason_note"))
    if refused:
        return refused
    try:
        rec = plan.create_plan(ROOT, request, ex.submit, pipeline.GoalRequired)
    except pipeline.GoalRequired:
        return {"ok": False, "error": "GOAL_REQUIRED", "what_to_do": pipeline.GoalRequired.HELP}
    except (ValueError, RuntimeError, KeyError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    ex.start_daemon(ROOT)
    return {"ok": True, **{k: rec[k] for k in ("plan_id", "state", "planner_job")}}


@mcp.tool()
def executor_plan_status(plan_id: str) -> dict[str, Any]:
    """State of a plan; once the planner has finished it is parsed and forecast (PROPOSED) or rejected with reasons (PLAN_INVALID).
    After acceptance: RUNNING / DONE_WITH_PROBLEMS / READY_FOR_HUMAN_ACCEPTANCE per the moves' jobs. `next` says what to do."""
    import plan
    try:
        ex.plan_refresh(ROOT, plan_id)
        return {"ok": True, **plan.status(ROOT, plan_id, lambda p: ex.json_read_safe(p))}
    except plan.PlanError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_plan_accept(plan_id: str, decided_by: str = "owner") -> dict[str, Any]:
    """The owner's ONE decision on a PROPOSED plan: its moves become hub jobs (workers on cheap rungs, the final reviewer on a stronger
    one). Call it only after the owner said yes to the moves and the forecast you showed him."""
    import plan
    try:
        ex.plan_refresh(ROOT, plan_id)
        rec = plan.accept(ROOT, plan_id, ex.submit, decided_by)
    except plan.PlanError as exc:
        return {"ok": False, "error": str(exc)}
    ex.start_daemon(ROOT)
    return {"ok": True, "plan_id": rec["plan_id"], "state": rec["state"], "jobs": rec["jobs"]}


@mcp.tool()
def executor_order_status(order_id: str) -> dict[str, Any]:
    """State of every step of an order and an overall verdict (RUNNING / AUTHOR_FAILED / TESTS_FAILED / REVIEW_NOT_DONE /
    READY_FOR_HUMAN_ACCEPTANCE / NEEDS_ATTENTION). READY is not acceptance."""
    import pipeline
    try:
        return {"ok": True, **pipeline.order_status(ROOT, order_id, lambda p: ex.json_read_safe(p))}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_order_prepare_pr(order_id: str, title: str, body: str, target_ref: str = "") -> dict[str, Any]:
    """Validate a draft PR plan from a completed protected-project order. Does not push or create a PR.
    Supply a factual title and body with the issue reference and the project's required sections.
    The Hub selects the canonical target branch if target_ref is empty.
    """
    from order_delivery import DeliveryError
    import pipeline
    import protected_pr_prep

    try:
        plan = protected_pr_prep.prepare(ROOT, order_id, title=title, body=body,
                                        target_ref=target_ref or None, order_status=pipeline.order_status)
        return {"ok": True, **plan}
    except DeliveryError as exc:
        return {"ok": False, "error": exc.code, "detail": exc.detail}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "error": "PR_PREPARATION_UNAVAILABLE", "detail": type(exc).__name__}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
def executor_order_deliver(order_id: str, target_ref: str, owner_approved_by: str, reason: str,
                           cleanup: bool = True) -> dict[str, Any]:
    """Push and fast-forward one fully tested and independently reviewed Hub order, then clean its work branch.

    Requires READY_FOR_HUMAN_ACCEPTANCE. Publishes the exact receipt commit with ordinary non-force pushes, verifies
    origin/target_ref, and never edits or resets the canonical checkout (so an owner's dirty files remain untouched).
    Repeating the same order/target returns the durable delivery receipt.
    """
    import order_delivery
    import pipeline
    try:
        return order_delivery.deliver(
            ROOT, order_id, target_ref, owner_approved_by, reason, cleanup=cleanup,
            order_status=pipeline.order_status,
        )
    except order_delivery.DeliveryError as exc:
        return {"ok": False, "error": exc.code, "detail": exc.detail}


@mcp.tool()
def executor_web_order_create(order: dict[str, Any]) -> dict[str, Any]:
    """Create a ChatGPT pull-model web order in DRAFT. `ticket` is mandatory."""
    import web_order
    try:
        rec = web_order.create(ROOT, order)
        return {"ok": True, "order_id": rec["order_id"], "status": rec["status"]}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_ready(order_id: str) -> dict[str, Any]:
    """Move a web order from DRAFT to READY so a ChatGPT chat may pull it."""
    import web_order
    try:
        rec = web_order.ready(ROOT, order_id)
        return {"ok": True, "order_id": order_id, "status": rec["status"]}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_get(order_id: str, deliver: bool = True) -> dict[str, Any]:
    """Return an order and brief; by default the first READY read marks it DELIVERED."""
    import web_order
    try:
        rec = web_order.get(ROOT, order_id, deliver=deliver)
        return {"ok": True, "order": rec, "brief": web_order.brief(rec)}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_submit(order_id: str, branch: str = "", drive_url: str = "",
                              summary: str = "", claimed_tests: list[str] | None = None,
                              chat_model_setting: str = "", effort: str = "",
                              tool_calls_total: int = 0, started_at: str = "", ended_at: str = "",
                              chat_url: str = "") -> dict[str, Any]:
    """Submit ChatGPT's result evidence. Test names are claims until `web-order verify`."""
    import web_order
    try:
        rec = web_order.submit(ROOT, order_id, branch, drive_url, summary, claimed_tests or [],
                               chat_model_setting=chat_model_setting, effort=effort,
                               tool_calls_total=tool_calls_total, started_at=started_at,
                               ended_at=ended_at, chat_url=chat_url)
        return {"ok": True, "order": rec}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_progress(order_id: str, note: str = "", tool_calls_so_far: int = 0,
                                chat_model_setting: str = "", effort: str = "",
                                started_at: str = "", chat_url: str = "") -> dict[str, Any]:
    """Heartbeat a delivered order and preserve self-reported calibration data."""
    import web_order
    try:
        rec = web_order.progress(ROOT, order_id, note, tool_calls_so_far,
                                 chat_model_setting=chat_model_setting, effort=effort,
                                 started_at=started_at, chat_url=chat_url)
        return {"ok": True, "order": rec}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_list(status: str = "") -> dict[str, Any]:
    """List web orders, optionally filtered by an exact status name."""
    import web_order
    try:
        return {"ok": True, "orders": web_order.list_orders(ROOT, status or None)}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_ingest(order_id: str, path: str) -> dict[str, Any]:
    """Hub-side fallback: ingest a Drive-synced RESULT.json when ChatGPT cannot call a write tool."""
    import web_order
    try:
        rec = web_order.ingest(ROOT, order_id, Path(path))
        return {"ok": True, "order": rec}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_web_order_verify(order_id: str) -> dict[str, Any]:
    """Verify a submitted web order. Diff orders use an isolated worktree; docs require a human."""
    import web_order
    try:
        rec = web_order.verify(ROOT, order_id)
        return {"ok": True, "order": rec, "verification": rec.get("verification")}
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_project_forecast(remaining: int | None = None, backlog: str = "", prefix: str = "", parallel: int = 0) -> dict[str, Any]:
    r"""READ-ONLY: how long until a project is done. remaining = open backlog items (or backlog = a .md file under C:\projects whose numbered items not marked DONE are
    counted); prefix = the project's ticket prefix (empty = whole hub). Returns optimistic / expected / pessimistic hours: the measured cost of one ACCEPTED item
    (base + review + the expected fix-and-review cycles from the model's first-pass odds) x items / parallel. Ranges, never one date."""
    try:
        return {"ok": True, **ex.project_forecast(ROOT, remaining, prefix, backlog, parallel)}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def executor_rate(job_id: str, verdict: str, note: str = "") -> dict[str, Any]:
    """Record whether a finished job's result was good: verdict = accepted | rework | rejected.
    Ratings feed executor_stats and the advice on later submits."""
    if verdict not in ("accepted", "rework", "rejected"):
        return {"ok": False, "error": "verdict must be accepted | rework | rejected"}
    try:
        folder = ex.job_dir(ROOT, job_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not folder.exists():
        return {"ok": False, "error": "unknown job"}
    ex.json_write(folder / "rating.json", {"verdict": verdict, "note": note, "at": ex.utc()})
    return {"ok": True}


@mcp.tool()
def executor_stats(include_experiments: bool = True) -> dict[str, Any]:
    """Outcomes per (agent, model, role): clean-completion rate, empty/out-of-turns/limit rates,
    median seconds, rework rate. Rows with n<5 are low confidence. Shows which model actually holds
    up for which kind of work."""
    import jobstats
    return {"ok": True, "rows": jobstats.summarize(jobstats.load_records(ROOT), include_experiments)}


@mcp.tool()
def executor_cancel(job_id: str) -> dict[str, Any]:
    """Request cancellation; a running job's process tree is killed by the supervisor."""
    try:
        folder = ex.job_dir(ROOT, job_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not folder.exists():
        return {"ok": False, "error": "unknown job"}
    (folder / "cancel.request").write_text(ex.utc(), encoding="utf-8")
    return {"ok": True, "cancel_requested": job_id}


@mcp.tool()
def executor_evolution_cases(limit: int = 30) -> dict[str, Any]:
    """READ-ONLY: show case identifiers and phases from the Hub's own durable evolution loop.

    These are observations and hypotheses, not independent acceptance or live Archivarius mounts.
    """
    from evolution_cycle import all_cases
    rows = all_cases(ROOT)[-max(1, min(limit, 100)):]
    return {"ok": True, "cases": [
        {"case_id": c["case_id"], "phase": c["phase"],
         "source_job": c["source_job"], "ticket": c["ticket"],
         "failure_class": c["failure_class"], "updated_at": c.get("updated_at")}
        for c in rows]}


@mcp.tool()
def executor_evolution_case(case_id: str) -> dict[str, Any]:
    """READ-ONLY: one sanitized evolution case and its phase history."""
    from evolution_cycle import case_path, read
    try:
        path = case_path(ROOT, case_id)
        if not path.exists():
            return {"ok": False, "error": "unknown case"}
        return {"ok": True, "case": read(path)}
    except (OSError, ValueError):
        return {"ok": False, "error": "invalid case id"}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_gphotos(operation: str = "status", arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Route owner-authorized Google Photos searches and approved exports through GATI's local,
    read-only Google Photos capability. No cookies, shell, URLs or destination paths accepted.
    Use operation=status|search|list_library|list_albums|get_album|get_media_info|download_approved.
    downloads require a separately maintained local media-key allowlist.
    """
    import json
    import os
    import subprocess

    repo = Path(r"C:\AI\llm\gati-google-photos-mcp")
    python = repo / ".venv" / "Scripts" / "python.exe"
    if not python.is_file():
        return {"ok": False, "error": "GPHOTOS_PORT_NOT_INSTALLED"}
    if arguments is not None and not isinstance(arguments, dict):
        return {"ok": False, "error": "INVALID_ARGUMENTS"}
    try:
        child = subprocess.run(
            [str(python), "-m", "gphotos_mcp.gati_cli"],
            input=json.dumps({"operation": operation, "arguments": arguments or {}}, ensure_ascii=True),
            text=True, encoding="utf-8", capture_output=True,
            cwd=str(repo), timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if child.returncode != 0:
            return {"ok": False, "error": "GPHOTOS_PORT_PROCESS_FAILED"}
        return json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "GPHOTOS_PORT_TIMEOUT"}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": type(exc).__name__}


# Chat memory: read-only exact full-text search over ChatGPT (Nisaba, both accounts) and local-agent (Thoth) chats.
# Source: services/chat-memory; index D:\AI\chat-memory. Reachable through hub_catalog/hub_call like every executor_* tool.
import chat_memory_hub_tools as _chatmem  # noqa: E402

_RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


@mcp.tool(annotations=_RO)
def executor_chat_search(query: str, source: str = "", project: str = "", date_from: str = "", date_to: str = "",
                         limit: int = 10, role: str = "", include_alt: bool = False,
                         order: str = "rank", mode: str = "hybrid") -> dict[str, Any]:
    """Search past chats, mode=hybrid (default: exact full-text + meaning, fused) | exact (FTS only; if no fragment has all the words it
    softens to OR ranked by matched words) | semantic (embeddings only). Russian morphology. Chats: ChatGPT accounts 'chatgpt-primary' and
    'chatgpt-secondary' (group 'chatgpt'), and local agents 'claude-code', 'codex', 'cursor' (group 'thoth').
    Query: words are ANDed; "exact phrase"; -excluded; prefix*. Filters: source (name, group or comma list), project
    (substring of project name or exact id), date_from/date_to (YYYY-MM-DD, inclusive), role (user|assistant), limit<=25,
    include_alt (edited/regenerated branches), order rank|date. Each hit: snippet with «highlight», source, chat_id, title,
    project, date, msg (message number), role, path. Read the surrounding messages with executor_chat_get."""
    return _chatmem.chat_search(query, source, project, date_from, date_to, limit, role, include_alt, order, mode)


@mcp.tool(annotations=_RO)
def executor_chat_get(chat_id: str, source: str = "", from_msg: int = 0, to_msg: int | None = None,
                      branch: str = "0", max_chars: int = 20000) -> dict[str, Any]:
    """Read a window of messages of one chat found by executor_chat_search: chat_id (+source if the id is ambiguous),
    from_msg..to_msg inclusive (default 20 messages), branch '0' = the chat as it ends. Returns messages, total count
    and next_from for paging. Text is user/assistant dialogue as indexed; the full archive file is at `path`."""
    return _chatmem.chat_get(chat_id, source, from_msg, to_msg, branch, max_chars)


@mcp.tool(annotations=_RO)
def executor_chat_status() -> dict[str, Any]:
    """Freshness and size of the chat-memory index: per-source chat/fragment counts, last successful update, `stale` flag."""
    return _chatmem.chat_status()


# Host relay (variant A, 2026-11-22): the hub as the one access point to the other machines over SSH, allowlist + audit,
# no free shell. Config: host_relay.json; audit: C:\AI\llm\aiye-executor\host-relay-audit.jsonl.
import host_relay_hub_tools as _hosts  # noqa: E402


@mcp.tool(annotations=_RO)
def executor_host_list() -> dict[str, Any]:
    """Hosts reachable through the hub (aorustim, lenovo, server1, linux-box): OS, readable roots, named commands."""
    return _hosts.host_list()


@mcp.tool(annotations=_RO)
def executor_host_status(host: str) -> dict[str, Any]:
    """Fixed status of one host: hostname, uptime/boot time, free disk (and memory on Linux)."""
    return _hosts.host_status(host)


@mcp.tool(annotations=_RO)
def executor_host_find(host: str, query: str = "", root: str = "", extensions: list[str] | None = None,
                       max_results: int = 50, max_depth: int = 8) -> dict[str, Any]:
    """Search filenames on a host without shell access. Read-only and bounded to configured readable roots.
    query is a case-insensitive filename substring; root is optional and must be inside executor_host_list roots;
    extensions accepts values such as ["png", "jpg", "webp"]. Returns path, size and modified time for at most
    max_results files. Use this instead of executor_host_exec/Get-ChildItem/find for local file discovery."""
    return _hosts.host_find(host, query, root, extensions, max_results, max_depth)


@mcp.tool(annotations=_RO)
def executor_host_read(host: str, path: str, max_bytes: int = 20000) -> dict[str, Any]:
    """Read one file (first max_bytes, <=200000) on a host. Only under that host's allowed roots (see executor_host_list);
    secret-like names (.env, keys, tokens, .ssh) are refused. Read-only."""
    return _hosts.host_read(host, path, max_bytes)


@mcp.tool()
def executor_host_exec(host: str, command: str, timeout_s: int = 60, idempotency_key: str = "") -> dict[str, Any]:
    """Run ANY command on a host (Desktop Commander parity, no allowlist): PowerShell on Windows hosts (aorustim, lenovo),
    bash on Linux hosts (server1, linux-box). timeout_s<=600, output<=100000 chars (check `truncated`). Use it for search
    anywhere on disk (Get-ChildItem -Recurse / find), listing, reading and WRITING text files, processes, services, git, scripts.
    A command not finished in ~35 s keeps running and you get status RUNNING + call_id: poll executor_host_exec_recent(call_id) every ~20 s, at most ~max_polls times (given in the reply): the hub kills the command at timeout_s, so it ends with DONE (exit, output tail; exit 124 = killed at timeout) or LOST (final: hub restarted, re-run); stop polling at either (chats cut a tool call at ~45 s). For runs longer than 600 s, to follow output, or interactive use executor_proc_start / executor_proc_read. Every call is audited.
    NOT for acceptance runs, bot tokens, invitations or acting as a person's account (Telegram/Telethon sessions):
    a chat carrying those is blocked by its provider's safety checks. Use executor_procedures / executor_procedure.
    WRITES: pass idempotency_key (any unique string per intended action, e.g. "projecte-r263-commit-1"); after a lost reply
    send the SAME call again: it is not re-run, you get the first result. To change source files use executor_file_edit
    (small {old,new} replacements) or executor_order, never a whole file inside a command."""
    return _hosts.host_exec(host, command, timeout_s, idempotency_key)


import download_manager as _downloads  # noqa: E402


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_download_start(url: str, destination: str, expected_size: int, sha256: str,
                            label: str = "") -> dict[str, Any]:
    """Start OR resume one large public HTTPS download without shell commands. The same call is idempotent and never
    downloads twice. destination must be under a configured download root; expected_size and SHA-256 are mandatory.
    New files use `.part` and become the final file only after size+hash verification. Remote ETag/Last-Modified is kept,
    so a source changed between pauses is refused instead of concatenated. Returns download_id for status calls."""
    return _downloads.start(url, destination, expected_size, sha256, label)


@mcp.tool(annotations=_RO)
def executor_download_status(download_id: str) -> dict[str, Any]:
    """Read live progress, remaining bytes, integrity result and any error for one executor_download_start call."""
    return _downloads.status(download_id)


@mcp.tool(annotations=_RO)
def executor_download_list(limit: int = 20) -> dict[str, Any]:
    """List recent bounded downloads and their live state. Read-only; limit 1..100."""
    return _downloads.list_downloads(limit)


@mcp.tool(annotations=_RO)
def executor_repo_status(paths: list[str], commits: int = 3) -> dict[str, Any]:
    """Git state of up to 8 local repositories in ONE call, with no command text to compose: for each absolute path
    (under C:/projects, D:/projects) returns branch, HEAD, clean or not (+ changed files sample), ahead/behind its
    upstream, last `commits` commits, remote branches. Read-only. Use it instead of a long PowerShell git command through
    executor_host_exec: a quote, backtick or `$` slip in your own code cell kills the chat's tool session."""
    import repo_status as _rs
    return _rs.repo_status(paths, commits)


@mcp.tool(annotations=_RO)
def executor_host_exec_recent(host: str = "", limit: int = 5, call_id: str = "") -> dict[str, Any]:
    """Recover the result of an executor_host_exec whose reply you lost (chat error such as 'Code Mode continuation is no
    longer available'). Returns recent calls newest first: call_id, command start, status DONE (exit, seconds, output_tail; final), RUNNING (not final: poll again, every ~20 s) or
    LOST (final: hub restarted, nothing will arrive; re-run if safe). Pass call_id (returned by every executor_host_exec) to fetch one. Does NOT re-run anything: check the
    receipt before repeating a write command."""
    return _hosts.host_exec_recent(host, limit, call_id)


@mcp.tool(annotations=_RO)
def executor_chat_resume(chat: str = "", project: str = "", call_limit: int = 10, exec_limit: int = 5) -> dict[str, Any]:
    """Один вызов для восстановления контекста после обрыва (You stopped): то, что хаб помнит об этом чате за один round-trip,
    вместо трёх (hub_catalog + host_exec_recent + chat_search/read). Возвращает project/chat_label, которые хаб видел у этого
    чата, последние tool_use (из calls.jsonl, newest first) и последние host_exec receipts (как executor_host_exec_recent, но
    без лишних параметров). Ничего НЕ перезапускает. Чат можно пропустить - тогда берётся caller tag текущего клиента
    (хаб его выставляет из AIYE_CALLER_* в среде warm worker'а)."""
    import json as _json
    import os as _os
    import time as _time
    from pathlib import Path as _Path
    chat = (chat or "").strip()
    project = (project or "").strip()
    env_chat = _os.environ.get("AIYE_CALLER_CHAT", "") or ""
    env_label = _os.environ.get("AIYE_CALLER_LABEL", "") or ""
    env_proj = _os.environ.get("AIYE_CALLER_PROJECT", "") or ""
    chat_key = chat or env_chat
    out: dict[str, Any] = {"ok": True, "caller": {"chat": chat_key, "chat_label": env_label, "project": project or env_proj}}
    calls_log = _Path(_os.environ.get("AIYE_REMOTE_CALLS_LOG", r"C:\AI\llm\aiye-executor\remote\calls.jsonl"))
    rows: list[dict] = []
    try:
        size = calls_log.stat().st_size
        want = 2 * 1024 * 1024
        with calls_log.open("rb") as f:
            f.seek(max(0, size - want))
            raw = f.read()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if size > want and lines:
            lines = lines[1:]
        for ln in lines:
            try:
                j = _json.loads(ln)
            except ValueError:
                continue
            rows.append(j)
    except FileNotFoundError:
        rows = []
    except OSError as e:
        out["calls_log_error"] = str(e)
        rows = []

    def _match(j: dict) -> bool:
        if chat_key and j.get("chat") and chat_key in str(j.get("chat")):
            return True
        if (project or env_proj) and j.get("project") == (project or env_proj):
            return True
        if env_label and j.get("chat_label") == env_label:
            return True
        return False

    mine = [j for j in rows if _match(j)]
    out["calls_matched"] = len(mine)
    out["calls_source"] = "chat" if chat_key else ("project" if (project or env_proj) else ("chat_label" if env_label else "none"))
    if not mine and not (chat_key or project or env_proj or env_label):
        mine = rows  # bare caller: take the global tail

    projects_seen: dict[str, int] = {}
    labels_seen: dict[str, int] = {}
    for j in mine:
        p = j.get("project") or ""
        if p:
            projects_seen[p] = projects_seen.get(p, 0) + 1
        la = j.get("chat_label") or ""
        if la:
            labels_seen[la] = labels_seen.get(la, 0) + 1
    out["project_hint"] = max(projects_seen.items(), key=lambda kv: kv[1])[0] if projects_seen else ""
    out["chat_label_hint"] = max(labels_seen.items(), key=lambda kv: kv[1])[0] if labels_seen else ""

    cl = max(1, min(int(call_limit), 30))
    out["recent_calls"] = [{"t": j.get("t"), "tool": j.get("tool"), "s": j.get("s"),
                            "ok": j.get("ok"), "result_ok": j.get("result_ok"),
                            "status": j.get("status"), "call_id": j.get("call_id"), "error": j.get("error")}
                           for j in mine[-cl:][::-1]]
    try:
        out["host_exec_recent"] = _hosts.host_exec_recent("", max(1, min(int(exec_limit), 20)), "")
    except Exception as e:  # noqa: BLE001 - never fail the whole resume
        out["host_exec_recent"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    out["generated_at"] = _time.strftime("%Y-%m-%dT%H:%M:%S%z", _time.localtime())
    out["next_hint"] = ("Если project или chat_label неверные - передай project вручную и повтори. Чтобы прочитать "
                        "содержимое исходного чата - executor_chat_read(chat=<url>), архивный поиск - executor_chat_search(query=...). "
                        "Долгие результаты host_exec с status=RUNNING опрашивай executor_host_exec_recent(call_id=...).")
    return out


import bugreports as _bugs  # noqa: E402


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_report_bug(kind: str, title: str, body: str, call_id: str = "", job_id: str = "", ticket: str = "",
                        last_seen_at: str = "", severity: str = "normal", requested_action: str = "") -> dict[str, Any]:
    """Report a BUG of the hub itself (a hang, a wrong or lost result, a broken rule, an awkward panel): one call, one report.
    kind: hang | wrong_result | lost_result | policy_violation | ux | other. title (<=120 chars) and body (free text, what you did,
    what you expected, what happened) are required. Optional: call_id (hx-..., from executor_host_exec) and job_id (jx-...) - the hub
    then attaches the call's audit tail / the job's receipt, diagnosis and stderr itself, do NOT paste logs; ticket (HUB-...);
    last_seen_at (ISO time you last saw it); severity low | normal | high; requested_action (what you want looked at).
    Returns {ok, id, viewer_url}: tell the owner the id. The report only goes into the hub's inbox; nothing starts by itself,
    the owner decides whether and when it is worked. Do not report the same thing twice. Check later with executor_bug_status(id)."""
    frm = {}
    try:
        import callerinfo
        frm = dict(callerinfo.capture() or {})
    except Exception:  # noqa: BLE001 - who-called is bookkeeping
        pass
    frm.setdefault("client", CLIENT)
    return _bugs.intake(ROOT, kind=kind, title=title, body=body, call_id=call_id, job_id=job_id, ticket=ticket,
                        last_seen_at=last_seen_at, severity=severity, requested_action=requested_action, caller=frm)


@mcp.tool(annotations=_RO)
def executor_bug_status(id: str = "", bug_id: str = "") -> dict[str, Any]:
    """State of one bug report: {id, status (open | taken | resolved | wont_fix), viewer_url, doctor_review?}. Read-only.
    Pass the bug id as `id` (what executor_report_bug returned); `bug_id` is accepted as an alias for older callers."""
    return _bugs.status(ROOT, id or bug_id)


import file_edit as _fe  # noqa: E402


@mcp.tool()
def executor_file_edit(path: str, edits: list[dict[str, Any]] | None = None, idempotency_key: str = "",
                       expect_sha256: str = "", create_content: str | None = None) -> dict[str, Any]:
    """Change a text file on AORUS by exact replacements - the way to edit source from a chat (not a whole file inside
    executor_host_exec: chats lose their tool session on big write calls). path: absolute, inside an existing project under
    C:/projects, D:/projects or a hub worktree. edits: [{"old": exact text, "new": text, "replace_all": false}, ...] (<=50;
    old must occur once unless replace_all; include a few lines of context). idempotency_key: a unique string for this change;
    the SAME call again returns the first receipt (REPLAYED) and changes nothing - after "Code Mode continuation is no longer
    available" just resend it. Edits already in the file -> ALREADY_APPLIED. expect_sha256: refuse if the file changed since
    you read it. create_content: make a NEW file (parent folder must exist). Keeps UTF-8 BOM and CRLF/LF. Does not commit.
    For more than a few spots, or code+tests+commit in one go, use executor_order."""
    return _fe.file_edit(path, edits, idempotency_key, expect_sha256, create_content)


import stage as _stage  # noqa: E402


@mcp.tool()
def executor_stage(stage_id: str, part: int, text: str, total: int = 0) -> dict[str, Any]:
    """Send LONG text in small pieces. Chats lose their tool session on big calls, so no hub_call should carry more than
    ~1500 characters of text. Put the long text (an order's goal/prompt, a file's new content, a long 'new' of an edit, a
    script) here: stage_id = a name you choose, part = 1..N in order, total = N, text = ~1500 chars of the text (pieces
    are joined exactly as sent, no separator). Then in the real call pass the string "@stage:<stage_id>" as that
    argument's value (e.g. executor_order(order={..., "goal": "@stage:x1"}) or executor_file_edit(path,
    create_content="@stage:x1")); the hub puts the whole text there. Resending a part is harmless (REPLAYED). The reply
    lists `missing` parts: after a lost session send only those. Kept 7 days."""
    return _stage.put(stage_id, part, text, total)


@mcp.tool(annotations=_RO)
def executor_host_fetch(host: str, path: str, offset: int = 0, max_bytes: int = 150000) -> dict[str, Any]:
    """Binary-safe read of ANY file on a host (docx, pdf, zip, images): returns base64 of bytes [offset, offset+max_bytes),
    size, and next_offset to page through big files (None = done). Decode base64 to get the file."""
    return _hosts.host_fetch(host, path, offset, max_bytes)


@mcp.tool()
def executor_host_run(host: str, name: str) -> dict[str, Any]:
    """Run one NAMED command from the host's allowlist (executor_host_list shows names). No arguments, no free text."""
    return _hosts.host_run(host, name)


# Long-running / interactive host processes (2026-11-25): start now, poll output, send stdin. Same guard as executor_host_exec.
import host_procs as _procs  # noqa: E402


@mcp.tool()
def executor_proc_start(host: str, command: str, cwd: str = "", interactive: bool = False, ttl_s: int = 7200,
                        lane: str = "work", queue: bool = True, queue_wait_s: int = 1800) -> dict[str, Any]:
    """Start a command on a host and return at once with proc_id (use instead of executor_host_exec when it may run longer
    than ~60 s, when you want to follow its output, or for an interactive session). Hosts and shells as executor_host_exec
    (PowerShell on aorustim/lenovo, bash on server1/linux-box). interactive=true opens stdin for executor_proc_send
    (REPLs, python -i, installers asking questions). The process is detached from the hub: it survives a hub restart. ttl_s
    default 7200 (<=21600), extend with executor_proc_extend. Places: lane="work" 32 at once; lane="diag" 8 more of its own for
    short non-interactive checks (ttl <= 900 s) that must not wait behind long work. A full lane QUEUES the start (state
    "queued", running=true, queue_position; starts by itself oldest-first; executor_proc_stop cancels it; "queue timeout"
    after queue_wait_s); queue=false refuses at once instead. lane="observe" accepts only an existing proc_id as command, no cwd or stdin. Read the watch id without consuming either quota. Same guard as executor_host_exec."""
    return _procs.proc_start(host, command, cwd, interactive, ttl_s, lane, queue, queue_wait_s)


@mcp.tool(annotations=_RO)
def executor_proc_read(proc_id: str, since: int = 0, max_bytes: int = 60000) -> dict[str, Any]:
    """Output of a process from byte offset `since` (stdout+stderr merged): output, next_offset (pass it as the next `since`),
    more (true = read again at once), running, exit, reason (finished|stopped|ttl expired), truncated (5 MB kept). Polling
    replaces a stream: call again with since=next_offset every few seconds while running=true."""
    return _procs.proc_read(proc_id, since, max_bytes)


@mcp.tool()
def executor_proc_send(proc_id: str, text: str, newline: bool = True) -> dict[str, Any]:
    """Write text (plus a newline unless newline=false) to the stdin of a process started with interactive=true. The text
    passes the same guard as a command. Read the reaction with executor_proc_read."""
    return _procs.proc_send(proc_id, text, newline)


@mcp.tool()
def executor_proc_stop(proc_id: str) -> dict[str, Any]:
    """Stop a process: stdin is closed, 5 s grace, then the whole process tree is killed. Returns the final state."""
    return _procs.proc_stop(proc_id)


@mcp.tool()
def executor_proc_extend(proc_id: str, add_s: int = 3600) -> dict[str, Any]:
    """Push the lifetime deadline of a running process by add_s (<=21600); total life is capped at 24 h."""
    return _procs.proc_extend(proc_id, add_s)


@mcp.tool(annotations=_RO)
def executor_proc_list() -> dict[str, Any]:
    """Processes started with executor_proc_start: host, state (running|exited|lost), age, expires_in_s, exit, output size.
    Finished ones are kept 2 h after the end."""
    return _procs.proc_list()


# CI runners on Mint (self-hosted GitHub Actions instead of paid hosted ones): ensure BEFORE ordering CI work.
import ci_runner as _ci


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ci_runner_status(repo: str = "") -> dict[str, Any]:
    """Read-only: CI runners on the iMac-Linux (state, memory, busy, limits); with repo=owner/name also its GitHub runner and queued runs."""
    try:
        return _ci.status(_ci.Ctx(), repo or None)
    except _ci.CiRunnerError as exc:
        return {"error": str(exc)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ci_runner_missing(owner: str = "OWNER") -> dict[str, Any]:
    """Read-only: repositories with workflows and no self-hosted runner (candidates; creating one needs the owner's word)."""
    try:
        return _ci.missing_runners(_ci.Ctx(), owner)
    except _ci.CiRunnerError as exc:
        return {"error": str(exc)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ci_runner_ensure(repo: str, create: bool = True) -> dict[str, Any]:
    """Make sure a self-hosted runner for owner/name is up BEFORE ordering CI work (workflow: runs-on: [self-hosted, linux, aorus-ci]).
    Starts a stopped runner service. A missing runner is registered on Mint automatically (about 5 minutes, owner decision 2026-12-17: no approval needed); pass create=false to only report."""
    try:
        return _ci.ensure(_ci.Ctx(), repo, create)
    except _ci.CiRunnerError as exc:
        return {"error": str(exc)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ci_runner_stop(repo: str) -> dict[str, Any]:
    """Stop the runner service of owner/name to free memory (refused while a job runs; the runner stays registered)."""
    try:
        return _ci.stop_service(_ci.Ctx(), _ci.parse_repo(repo)[2])
    except _ci.CiRunnerError as exc:
        return {"error": str(exc)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_ci_runner_sweep(dry_run: bool = True) -> dict[str, Any]:
    """Wake runners whose repo has queued runs and stop runners idle for 15 minutes (never a busy one). dry_run=true (default) only reports."""
    try:
        return _ci.sweep(_ci.Ctx(), dry_run=dry_run)
    except _ci.CiRunnerError as exc:
        return {"error": str(exc)}


# Transcription (Whisper on AORUS): the pipeline OpenClaw uses, reachable from the remote facade without blocking a call.
import transcribe_hub_tools as _tr


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_transcribe_health() -> dict[str, Any]:
    """Whisper service + free VRAM check. Call before executor_transcribe_start; if ok=false do not start."""
    return _tr.health()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_transcribe_submit(source: str, language: str = "ru") -> dict[str, Any]:
    """Create a transcription job (does not run it). source: drive:ID[.ext] | yadisk:/path | yadisk:https://disk.yandex.ru/d/... | url:https://... | youtube:URL.
    language: ISO code or auto. Returns job_id; then executor_transcribe_start."""
    return _tr.submit(source, language)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_transcribe_start(job_id: str, force: bool = False) -> dict[str, Any]:
    """Start the job in the background and return at once (one heavy run at a time). Follow with executor_transcribe_status, not faster than every 30 s."""
    return _tr.start(job_id, force)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_transcribe_status(job_id: str) -> dict[str, Any]:
    """Job state (created/fetching/extracting/transcribing/qa/done/failed), QA and errors; transcript_chars once the text exists."""
    return _tr.status(job_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_transcribe_text(job_id: str, offset: int = 0, limit: int = 20000) -> dict[str, Any]:
    """Transcript text in chunks (offset/limit in characters, max 60000); follow next_offset until it is null."""
    return _tr.text(job_id, offset, limit)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_transcribe_list(limit: int = 20) -> dict[str, Any]:
    """Recent transcription jobs (newest last)."""
    return _tr.listing(limit)


# Live (streaming) transcription on the local RTX 4080 (WhisperLive): start -> read parts -> stop.
import stream_hub_tools as _st


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_stream_health() -> dict[str, Any]:
    """Live-transcription engine state: WhisperLive server up/down, free VRAM, active sessions, microphone names for mic: sources."""
    return _st.health()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_stream_start(source: str, language: str = "ru", realtime: bool = True, max_seconds: int = 3600,
                          keep_server: bool = False) -> dict[str, Any]:
    """Start a live transcription session on the local GPU and return at once with session_id.
    source: url:https://... (live radio/HLS/rtsp stream) | mic:<device name from executor_stream_health> | a file under C:\\AI\\transcribe (fed in real time unless realtime=false).
    max_seconds caps the session (<=7200). The server starts on demand (first session may wait 10-80 s) and stops after the last session unless keep_server.
    Then call executor_stream_read every 3-10 s; executor_stream_stop ends it early."""
    return _st.start(source, language, realtime, max_seconds, keep_server)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_stream_read(session_id: str, cursor: int = 0, limit: int = 200) -> dict[str, Any]:
    """New committed segments after cursor (pass back next_cursor), the current unfinished line in `partial`, status; finished=true when the session is over."""
    return _st.read(session_id, cursor, limit)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_stream_stop(session_id: str) -> dict[str, Any]:
    """End a live session cleanly (the tail is flushed within seconds; keep reading until finished=true)."""
    return _st.stop(session_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_stream_list(limit: int = 20) -> dict[str, Any]:
    """Recent live transcription sessions (newest last) and which are active."""
    return _st.listing(limit)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_stream_server_stop(force: bool = False) -> dict[str, Any]:
    """Stop the WhisperLive server to free GPU memory; refuses while sessions are active unless force."""
    return _st.server_stop(force)


# Existing stdio MCP servers of AORUS (Drive read, Proteus, Archivarius, corpus, formations, papers, Sci-Hub) behind a fixed allow-list.
import mcp_bridge_tools as _bridge


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_mcp_servers() -> dict[str, Any]:
    """Which AORUS MCP servers and tools are reachable through executor_mcp_call (fixed allow-list)."""
    return _bridge.servers()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_mcp_tools(server: str) -> dict[str, Any]:
    """Parameters (JSON schema) of the allowed tools of one server from executor_mcp_servers."""
    return _bridge.tools(server)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_mcp_call(server: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one allowed tool of one AORUS MCP server, e.g. server="drive-fetch", tool="drive_fetch_body", arguments={...}. See executor_mcp_tools for parameters."""
    return _bridge.call(server, tool, arguments)


# Read-only HYDRA Codex Mosaic adapter (AORUS, no second Hub or work queue).
# The source and independent tests live in OWNER/hydra draft PR #107.
_MOSAIC_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


def _hub_mosaic_read(operation: str, **kwargs: Any) -> dict[str, Any]:
    """Call fixed trusted local adapter; never accept caller-selected file or URL."""
    import importlib.util
    module_path = Path(r"C:\Users\<user>\AppData\Local\HydraCodexBridge\mcp_port.py")
    operations = {
        "status": "read_status", "sessions": "search_sessions",
        "thread": "get_session", "projects": "list_projects", "groups": "list_groups",
    }
    if operation not in operations:
        return {"ok": False, "error": "MOSAIC_UNKNOWN_OPERATION"}
    if not module_path.is_file():
        return {"ok": False, "error": "MOSAIC_MCP_PORT_NOT_INSTALLED"}
    try:
        spec = importlib.util.spec_from_file_location("_hydra_codex_mosaic_hub", module_path)
        if spec is None or spec.loader is None:
            return {"ok": False, "error": "MOSAIC_IMPORT_UNAVAILABLE"}
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = getattr(module, operations[operation])(**kwargs)
        return result
    except (OSError, ValueError, RuntimeError, ImportError, AttributeError) as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": code[:90], "source": "HYDRA_CODEX_MOSAIC"}


@mcp.tool(annotations=_MOSAIC_ANNOTATIONS)
def executor_codex_mosaic_status() -> dict[str, Any]:
    """Read-only inventory of AORUS Codex local sessions, projects, and account classes."""
    return _hub_mosaic_read("status")


@mcp.tool(annotations=_MOSAIC_ANNOTATIONS)
def executor_codex_mosaic_sessions(query: str = "", account: str = "", limit: int = 30,
                                    include_subagents: bool = False) -> dict[str, Any]:
    """Read-only search of Codex threads across local accounts, no raw conversation text."""
    return _hub_mosaic_read("sessions", query=query, account=account, limit=limit,
                            include_subagents=include_subagents)


@mcp.tool(annotations=_MOSAIC_ANNOTATIONS)
def executor_codex_mosaic_thread(thread_id: str) -> dict[str, Any]:
    """Read one Codex thread's local metadata and source app link, never change ownership."""
    return _hub_mosaic_read("thread", thread_id=thread_id)


@mcp.tool(annotations=_MOSAIC_ANNOTATIONS)
def executor_codex_mosaic_projects(query: str = "", limit: int = 60,
                                   include_history_roots: bool = False) -> dict[str, Any]:
    """Read native Codex projects and optional history roots without moving folders."""
    return _hub_mosaic_read("projects", query=query, limit=limit,
                            include_history_roots=include_history_roots)


@mcp.tool(annotations=_MOSAIC_ANNOTATIONS)
def executor_codex_mosaic_groups() -> dict[str, Any]:
    """Read owner-reviewed Mosaic semantic folders; cannot write or merge groups."""
    return _hub_mosaic_read("groups")


# Open chats: which chat tabs are open now, where (machine / browser / window). Read-only; source is the HYDRA
# extension via the loopback HYDRA bridge. Plan: projecth docs/HUB_TAB_REGISTRY_PLAN_20261126.md (R2).
import drive_upload_hub_tools as _dup  # noqa: E402


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
def executor_google_tasks(action: str = "list", list_name: str = "Арена", key: str = "") -> dict[str, Any]:
    """Google Tasks: lists, list (including completed), get by stable HYDRA key in notes. No consent UI."""
    if action not in ("lists", "list", "get"):
        return {"ok": False, "error": "READ_ONLY"}
    import google_tasks_gateway
    return google_tasks_gateway.run(action, list_name, key)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def executor_google_tasks_write(action: str, key: str, list_name: str = "Арена", title: str = "",
                                notes: str = "", due: str = "", etag: str = "") -> dict[str, Any]:
    """Personal Tasks: ensure by stable key, edit or complete with current etag. Due YYYY-MM-DD. Read back.
    Never auto-complete human tasks. Omitted fields stay unchanged. No delete or reopen."""
    if action not in ("ensure", "edit", "complete"):
        return {"ok": False, "error": "BAD_ACTION"}
    import google_tasks_gateway
    return google_tasks_gateway.run(action, list_name, key, title, notes, due, etag)



@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_upload_local_source(source_path: str, destination_folder_id: str, expected_sha256: str = "", mime_type: str = "", name: str = "") -> dict[str, Any]:
    """Upload a file that lies on this host (AORUS) into a Google Drive folder, WITHOUT waiting: returns op_id at once, read the
    result with upload_local_source_status(op_id). Stages LOCAL_VERIFY / UPLOAD / DRIVE_READBACK; the result has status, source_size,
    source_sha256, file_id, actual_parent_id, readback_size, readback_sha256, duplicate_reused, error_code, next_action. Safe to repeat:
    same name + same bytes in the folder is reused; a different file with that name is never overwritten. Uses the drive.file token."""
    return _dup.start(ROOT, source_path, destination_folder_id, expected_sha256, mime_type, name)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_upload_local_source_status(op_id: str) -> dict[str, Any]:
    """Result of executor_upload_local_source(op_id): RUNNING, or the typed final result with the Drive file_id and read-back checksums."""
    return _dup.status(ROOT, op_id)


def _drive_review(fn_name: str, **kw: Any) -> dict[str, Any]:
    """Comments / suggestions in a Google Doc: the Docs-API code lives in services/drive-fetch (doc_review.py + drive_mcp tools)."""
    import sys
    from pathlib import Path as _P
    d = str(_P(__file__).resolve().parents[1] / "drive-fetch")
    if d not in sys.path:
        sys.path.insert(0, d)
    import drive_mcp
    try:
        return drive_mcp.__dict__[fn_name](**kw)
    except drive_mcp.ToolError as e:
        msg = str(e)
        return {"ok": False, "error_code": msg.split(":", 1)[0].strip().split(" ")[0] or "TOOL_ERROR", "detail": msg[:400],
                "next_action": "WRITE_TOKEN_MISSING: the owner signs in once (drive_mcp.py --consent-write)" if "WRITE_TOKEN" in msg else "fix the arguments and repeat"}
    except Exception as e:  # noqa: BLE001 - a typed result, not a traceback
        return {"ok": False, "error_code": type(e).__name__, "detail": str(e)[:400], "next_action": "repeat; if it persists the Docs API call itself was refused"}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_doc_comment(file: str, op: str, content: str = "", quote: str = "", occurrence: int = 1, comment_id: str = "",
                         post_id: str = "", action: str = "", assignee: str = "", start_index: int = 0, end_index: int = 0,
                         tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:
    """Comments in a Google Doc (Docs API, available since 2026-09-30). file = doc id or link. op: 'add' (anchored on `quote`, the n-th `occurrence`,
    or on start_index<end_index), optionally in tab_id; 'reply' (comment_id + content, or action RESOLVE|REOPEN), 'edit' (comment_id, post_id, content),
    'delete' (comment_id, optional post_id), 'list'. A quote that is missing or ambiguous is an error, never a guess. Needs the owner's one-time
    Drive write consent; without it the result is error_code WRITE_TOKEN_MISSING."""
    return _drive_review("t_doc_comment", file=file, op=op, content=content, quote=quote, occurrence=occurrence, comment_id=comment_id,
                         post_id=post_id, action=action, assignee=assignee, start_index=start_index, end_index=end_index, tab_id=tab_id,
                         required_revision_id=required_revision_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_doc_suggest(file: str, quote: str = "", replacement: str = "", occurrence: int = 1, mode: str = "replace",
                         suggestion_id: str = "", action: str = "", tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:
    """A suggestion (tracked change) in a Google Doc: the text does not change until a person accepts it. mode 'replace' (quote -> replacement),
    'delete' (remove quote), 'insert_after' (add replacement after quote). Or manage one: suggestion_id + action accept|reject|delete.
    tab_id targets a non-first Docs tab. Every write is revision-guarded; required_revision_id can pin an earlier read explicitly.
    Same one-time Drive write consent as executor_doc_comment."""
    return _drive_review("t_doc_suggest", file=file, quote=quote, replacement=replacement, occurrence=occurrence, mode=mode,
                         suggestion_id=suggestion_id, action=action, tab_id=tab_id, required_revision_id=required_revision_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_doc_review_batch(file: str, operations: list[dict[str, Any]], idempotency_key: str,
                              required_revision_id: str = "") -> dict[str, Any]:
    """Apply a whole Google Docs editorial pass in ONE Hub call, avoiding a new ChatGPT write gate for every suggestion.
    operations (maximum 50): {kind:'suggest', mode:'replace|delete|insert_after', quote, replacement?, occurrence?, tab_id?},
    {kind:'suggest_image', mode:'replace|insert_before|insert_after', quote, uri|local_path|drive_file, width_pt?, height_pt?, occurrence?, tab_id?}
    or additive {kind:'comment', op:'add', content, quote|start_index+end_index, occurrence?, tab_id?, assignee?} and
    {kind:'comment', op:'reply', comment_id, content}. All anchors are preflighted on one revision; comments are written in one
    EDIT batch, suggestions in one SUGGEST batch, then the document is read back. This tool NEVER accepts/rejects suggestions,
    resolves/deletes comments, or changes source text directly. Reuse the same idempotency_key after a lost response."""
    return _drive_review("t_doc_review_batch", file=file, operations=operations, idempotency_key=idempotency_key,
                         required_revision_id=required_revision_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_doc_review_batch_status(idempotency_key: str) -> dict[str, Any]:
    """Read the durable receipt of executor_doc_review_batch by idempotency_key. Never repeats or changes the document.
    NOT_FOUND proves that this Hub never received that key (or the caller used another key)."""
    return _drive_review("t_doc_review_batch_status", idempotency_key=idempotency_key)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_doc_review_state(file: str, comment_ids: list[str] | None = None,
                              include_content: bool = False) -> dict[str, Any]:
    """Read current Google Docs review state through the Hub's own Google authorization.

    Returns revision, comment/reply counts and suggestion ids without the document body. Filter with comment_ids;
    set include_content only when the actual reply text must be verified. This is the reconciliation route after a
    receipt/readback problem; do not switch to the chat's separate Google Drive connector.
    """
    return _drive_review("t_doc_review_state", file=file, comment_ids=comment_ids or [],
                         include_content=include_content)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_doc_review_projection(file: str, tab_id: str = "", mode: str = "accepted",
                                   offset: int = 0, max_chars: int = 40000) -> dict[str, Any]:
    """Read one Google Docs tab as if all open suggestions were accepted or rejected, without changing them.

    mode is accepted | rejected | inline. The response is paged by offset/max_chars and uses the Hub's Google
    authorization, so callers can verify the effective text without accepting, rejecting, or editing anything.
    """
    return _drive_review("t_doc_review_projection", file=file, tab_id=tab_id, mode=mode,
                         offset=offset, max_chars=max_chars)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_doc_create(title: str, content: str, format: str = "markdown", folder: str = "", idempotency_key: str = "") -> dict[str, Any]:  # noqa: A002
    """CREATE a new Google Doc from Markdown (or html / text) through the hub's own Google access, not the chat's Drive connector. Headings, lists, tables,
    bold and links survive. folder = Drive folder id or link (optional). Idempotent: the same call again returns the same document (duplicate_reused),
    so a repeat after an error never makes a second copy. The result has document_id, url and `verification` (the doc is read back and compared with what
    was sent); ok=false with error_code READBACK_MISMATCH means the document exists but its text differs. Needs the owner's one-time Drive write consent
    (error_code WRITE_TOKEN_MISSING otherwise). Up to about 1,000,000 characters."""
    return _drive_review("t_doc_create", title=title, content=content, format=format, folder=folder, idempotency_key=idempotency_key)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
def executor_doc_replace(file: str, content: str, format: str = "markdown") -> dict[str, Any]:  # noqa: A002
    """REPLACE the whole body of an existing Google Doc (file = id or link) with Markdown (or html / text). Same id and link; the old text stays in the Docs
    version history (previous_revision_id, `undo`). Comments anchored in the old text are lost: to keep them use executor_doc_append or executor_doc_suggest.
    The result has a read-back `verification`; ok=false means the write may be partial (read the document, the old version is in its history)."""
    return _drive_review("t_doc_replace", file=file, content=content, format=format)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_doc_append(file: str, content: str, format: str = "markdown") -> dict[str, Any]:  # noqa: A002
    """APPEND Markdown (or text) at the end of a Google Doc (file = id or link), in chunks, with headings / bold / links / bullets. A write that failed
    half-way is never repeated blindly: before a retry the end of the document is checked. The result has a read-back `verification`."""
    return _drive_review("t_doc_append", file=file, content=content, format=format)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_doc_insert(file: str, quote: str, content: str, occurrence: int = 1, where: str = "before",
                        format: str = "markdown", tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:  # noqa: A002
    """INSERT formatted Markdown/text before or after an exact quote in any Google Doc tab. The quote must be unique (or select occurrence),
    tab_id scopes a non-first tab, and the write is revision-guarded. Safe to repeat: an already present block is returned as duplicate_reused."""
    return _drive_review("t_doc_insert", file=file, quote=quote, content=content, occurrence=occurrence, where=where,
                         format=format, tab_id=tab_id, required_revision_id=required_revision_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
def executor_doc_patch_text(file: str, replacements: list[dict[str, Any]], tab_id: str = "",
                            required_revision_id: str = "") -> dict[str, Any]:  # noqa: A002
    """Atomically apply exact non-cascading text replacements in one Google Doc tab. Each item is {find, replace,
    expected_occurrences?}; a count mismatch refuses the whole write. Revision-guarded and safe to retry."""
    return _drive_review("t_doc_patch_text", file=file, replacements=replacements, tab_id=tab_id,
                         required_revision_id=required_revision_id)


import tab_registry as _tabs  # noqa: E402


@mcp.tool(annotations=_RO)
def executor_tabs_list(query: str = "", window: str = "", project: str = "", host: str = "",
                       include_stale: bool = True, limit: int = 100) -> dict[str, Any]:
    """Chats open right now in the owner's browsers, with where each is open. Each chat: address
    ('chatgpt:<conversationId>', use it with executor_tabs_get), title, native_project_id (ChatGPT project 'g-p-...'),
    presences (host, browser, window_name or unnamed window, tab_id, active, discarded, observed_age_s, stale).
    Filters: query (words in title/window/project), window (window name part), project (g-p id or window name part),
    host. Also returns the window list. Titles are not meaning; browser last access is not the last message."""
    return _tabs.list_tabs(ROOT, query, window, project, host, include_stale, limit)


@mcp.tool(annotations=_RO)
def executor_tabs_get(address: str) -> dict[str, Any]:
    """Is this chat open now and where: address 'chatgpt:<conversationId>' from executor_tabs_list."""
    return _tabs.get_tab(ROOT, address)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_web_order_send(order_id: str, address: str) -> dict[str, Any]:
    """Send a READY web order to ONE open chat (its link https://chatgpt.com/c/<id> or 'chatgpt:<id>'): HYDRA types
    'Возьми ордер <id> из хаба ...' into that chat and PRESSES SEND itself, no owner confirmation. Waits up to ~50 s
    for the browser; if it returns PENDING, check with executor_uzda_result(delivery_id)."""
    return _tabs.send_order(ROOT, order_id, address)


def _chat_ref(chat: str = "", address: str = "", link: str = "", url: str = "", chat_id: str = "") -> str:
    """A chat given under any of the names callers use for it (2026-11-27: a ChatGPT chat passed `address` to
    executor_chat_read, whose argument is `chat`, and got 'missing argument chat'). First non-empty wins."""
    ref = next((str(v).strip() for v in (chat, address, link, url, chat_id) if v and str(v).strip()), "")
    if not ref:
        raise ValueError("no chat given: pass the chat link (https://chatgpt.com/c/<id>) or 'chatgpt:<id>' as `chat` (or `address`/`link`/`url`)")
    return ref


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
def executor_chat_send(text: str, chat: str = "", address: str = "", link: str = "", url: str = "", chat_id: str = "",
                       wait_s: float = 3, op_key: str = "", attachments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Send a message into an OPEN browser chat and PRESS SEND: ChatGPT link/chatgpt:<UUID>,
    Gemini https://gemini.google.com/app/<id> or gemini:<id> (Gemini CLI is a separate carrier). No owner
    confirmation. Up to 60000 chars. The result says what really happened, not just that the command ran:
    `sent` True = the text was seen as a NEW user turn in that chat (stage SENT_CONFIRMED/ANSWERED); False = nothing was
    sent (`error` is a code: OWNER_DRAFT_PRESENT, SEND_BUTTON_NOT_READY, RATE_LIMIT_429, CHAT_BUSY, ...); "UNKNOWN" = a click
    happened but the message was not seen (read the chat before sending again); queued=True = not decided yet, do not
    resend, check executor_uzda_result(delivery_id). `trace` lists what the tab did. Read the answer later with
    executor_chat_read (it also shows the last send run). For a back-and-forth loop between chats use executor_uzda_start.
    Own queue, not tied to jobs (owner 2026-11-28): the call does NOT wait for the browser or for running orders. It
    hands the command to the HYDRA delivery queue and returns within `wait_s` (default 3 s, max 90) with queued=True and
    a delivery_id when the browser has not decided yet; delivery goes on by itself.
    op_key (optional, 1-120 chars of A-Z a-z 0-9 . _ : -): ONE stable key per operation. With it a repeat after a lost
    answer returns the SAME delivery_id and the current state of that delivery and NEVER queues a second command
    (one command, at most one new user turn); the same key with another chat or another text is refused as
    OP_KEY_CONFLICT (nothing is sent); an expired delivery keeps its id and outcome, and a new send needs a NEW key.
    Without a key nothing is remembered: every call is a new operation (old behaviour).
    Gemini text-file attachments: [{name:'report.txt', content:'...'}], up to 4 files / 64 KiB JSON;
    uploaded through the browser. The operation key includes file content. No local paths or URLs."""
    return _tabs.chat_send(ROOT, _chat_ref(chat, address, link, url, chat_id), text, wait_s=max(0.0, min(float(wait_s), 90.0)),
                           op_key=op_key, attachments=attachments)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_chat_follow(chat: str = "", jobs: list[str] | None = None, label: str = "", op: str = "add", address: str = "", link: str = "") -> dict[str, Any]:
    """Plan following: when ALL hub jobs of a ChatGPT chat are finished, the hub writes into that chat ONCE (results +
    "take the next step of your plan") through executor_chat_send. op=add: follow `chat` (its link) for these `jobs`
    (jx-...) and/or later jobs whose caller chat_label is `label`; op=stop: stop following that chat; op=list: all follows.
    Jobs submitted with hub_call(chat=<link>) are followed by themselves. Guards: one message per finished batch, never the
    same jobs twice, >=10 min between messages, 20/day, 12 per follow; global stop: executor.py chat-follow off."""
    import chat_follow
    chat = chat or address or link
    if op == "list":
        return chat_follow.list_follows(ROOT)
    if op == "stop":
        return chat_follow.stop(ROOT, chat, "stopped via executor_chat_follow")
    if op != "add":
        return {"ok": False, "error": "op is add | stop | list"}
    return chat_follow.follow(ROOT, chat, jobs or [], label)


@mcp.tool(annotations=_RO)
def executor_web_order_send_status(delivery_id: str) -> dict[str, Any]:
    """Raw status of a queued browser command (PENDING / DONE / FAILED / EXPIRED, outcome = reason)."""
    return _tabs.send_status(delivery_id)


# HYDRA «Узда» from the hub: read a chat by its link; let chats talk / command each other without the owner.
_UZDA_RUN = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)


@mcp.tool(annotations=_RO)
def executor_chat_read(chat: str = "", turns: int = 10, address: str = "", link: str = "", url: str = "", chat_id: str = "") -> dict[str, Any]:
    """Read a browser chat by its ordinary link or provider-qualified address (chatgpt:<UUID>, gemini:<id>): last `turns` messages
    (user/assistant), title. Nothing has to be switched on in the chat being read. If the chat is open in the owner's
    browser, it is read from the page (source "tab", ~30-50 s, `busy` = still answering). If it is not open anywhere,
    it is read from the Nisaba archive copy (source "archive"), first refreshed for just this chat when older than
    5 minutes; that can take a minute or two. Archive fallback applies only to ChatGPT; Gemini is read from its open page."""
    return _tabs.chat_read(ROOT, _chat_ref(chat, address, link, url, chat_id), turns)


@mcp.tool(annotations=_RO)
def executor_chat_browser_status(chat: str) -> dict[str, Any]:
    """State of one open browser chat, including generating/run state; separate from CLI jobs and Uzda session status."""
    return _tabs.chat_control(ROOT, chat, "status")


@mcp.tool(annotations=_UZDA_RUN)
def executor_chat_stop(chat: str) -> dict[str, Any]:
    """Stop generation in this exact open browser chat. Does not stop unrelated tabs or CLI jobs."""
    return _tabs.chat_control(ROOT, chat, "stop")


@mcp.tool(annotations=_UZDA_RUN)
def executor_uzda_start(mode: str, workers: list[str], lead: str = "", task: str = "", max_turns: int = 6) -> dict[str, Any]:
    """Start HYDRA «Узда» on open chats given by their links. mode='zero': exactly two workers talk to each other
    (each one's answer is sent to the other as is). mode='conducted': `lead` chat gets `task` and commands 1-4 workers
    by writing blocks '>>> A' ... ('>>> СТОП' ends); HYDRA delivers them and returns answers as '<<< A' blocks.
    HYDRA really sends (no owner click) until max_turns (default 6, max 40), a loop, an a429 block or STOP.
    All chats must be open (loaded tabs) in one browser profile on AORUS."""
    return _tabs.uzda_start(ROOT, mode, workers, lead, task, max_turns)


@mcp.tool(annotations=_RO)
def executor_uzda_status(session_id: str = "") -> dict[str, Any]:
    """State of the «Узда» session started from the hub (the last one if session_id is empty): state, turns used/left, participants."""
    return _tabs.uzda_control(ROOT, "status", session_id)


@mcp.tool(annotations=_UZDA_RUN)
def executor_uzda_stop(session_id: str = "") -> dict[str, Any]:
    """STOP the «Узда» session (the last one started from the hub if session_id is empty); also stops a reply in progress."""
    return _tabs.uzda_control(ROOT, "stop", session_id)


@mcp.tool(annotations=_RO)
def executor_uzda_result(delivery_id: str = "", op_key: str = "") -> dict[str, Any]:
    """Result of an executor_chat_read / executor_uzda_* call that returned status PENDING (the browser was slow).
    Give the delivery_id, or op_key: the same key that was used for the send - the hub then finds the delivery itself
    (a caller that lost the answer does not have to remember the id)."""
    return _tabs.uzda_result(delivery_id, op_key=op_key, root=ROOT)


# ---------------------------------------------------------------- project backlogs (owner 2026-12-07)
import backlog_ops as _bl  # noqa: E402


def _doc_read(**kw: Any) -> dict[str, Any]:
    return _drive_review("t_read", **kw)


def _doc_append(**kw: Any) -> dict[str, Any]:
    return _drive_review("t_doc_append", **kw)


@mcp.tool(annotations=_RO)
def executor_backlog_locate(project: str, backlog: str = "") -> dict[str, Any]:
    """Where a project's canonical backlog lives: project (name or alias from executor_projects) -> repo, backlog file, folder for detailed
    task specs, branch and how a write is published (push: hook | ff | none), or a Google Doc. Read-only. AMBIGUOUS_BACKLOG lists candidates:
    pass backlog=<one of them> to the other executor_backlog_* tools."""
    return _bl.locate(project, backlog)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def executor_backlog_add(project: str, task_id: str, title: str, spec_md: str = "", summary: str = "", priority: str = "",
                         problem: str = "", goals: str = "", scenarios: str = "", acceptance: str = "", constraints: str = "",
                         links: list[str] | None = None, origin: str = "", spec_name: str = "", backlog: str = "",
                         dry_run: bool = False) -> dict[str, Any]:
    """REGISTER a task in a project's backlog. Nothing is executed: this is NOT an order (use executor_order for work).

    Send DATA only, never scripts or git commands: project (name/alias), task_id (e.g. HYDRA-ACTIVITY-ROUTING-20261207), title,
    spec_md (the full task statement in Markdown), optional summary (2-5 lines for the backlog itself), priority, problem / goals /
    scenarios / acceptance / constraints (each becomes a section of the spec if not already in spec_md), links (source chats/docs),
    origin (where the request came from), spec_name (file name of the spec; default = task_id). The hub resolves the canonical backlog,
    refuses a duplicate id (status ALREADY_EXISTS, nothing written), reports similar existing items (similar), appends ONE entry under
    'Задачи, поставленные через хаб' and saves the spec in the project's tasks folder, commits ONLY those two files (others' work untouched),
    publishes per project rule and reads it back. Receipt: status REGISTERED | ALREADY_EXISTS | DRY_RUN | error, commit, publish.pushed,
    verification. dry_run=true shows the entry without writing. Large spec_md is fine (up to 200 000 chars)."""
    return _bl.add(ROOT, project, task_id, title, spec_md, summary=summary, problem=problem, goals=goals, scenarios=scenarios,
                   acceptance=acceptance, constraints=constraints, priority=priority, links=links, origin=origin, spec_name=spec_name,
                   backlog=backlog, dry_run=dry_run, doc_read=_doc_read, doc_append=_doc_append)


@mcp.tool(annotations=_RO)
def executor_backlog_get(project: str, task_id: str, backlog: str = "") -> dict[str, Any]:
    """Read one registered task: its backlog entry (section), status (open | done | dropped), whether it is committed, and its spec file(s). Read-only."""
    return _bl.get(project, task_id, backlog, doc_read=_doc_read)


@mcp.tool(annotations=_RO)
def executor_backlog_search(project: str, query: str, backlog: str = "", limit: int = 20) -> dict[str, Any]:
    """Find tasks in a project's backlog and spec folder by words (use it before executor_backlog_add to spot duplicates). Read-only."""
    return _bl.search(project, query, backlog, limit)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
def executor_backlog_update(project: str, task_id: str, spec_md: str = "", append_note: str = "", status: str = "", priority: str = "",
                            backlog: str = "", dry_run: bool = False) -> dict[str, Any]:
    """Change a registered task: spec_md replaces its spec text, append_note adds a dated section to the spec, status open | done | dropped
    flips its checkbox, priority rewrites its priority. Commits only the touched files and publishes like executor_backlog_add. Starts no work."""
    return _bl.update(ROOT, project, task_id, spec_md=spec_md, append_note=append_note, status=status, priority=priority,
                      backlog=backlog, dry_run=dry_run)


if __name__ == "__main__":
    mcp.run()
