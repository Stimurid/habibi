"""Remote (HTTPS) MCP front for the hub: a stable facade over the executor_* tools, behind OAuth.

Why: ChatGPT custom connectors (Business/Enterprise/Edu, web) can talk to a remote MCP server, so a chat can use
the hub instead of burning metered RDC calls. The stable facade exposes ordinary read operations separately from
editorial writes, arbitrary host PowerShell/bash, long-running processes, and checked Git delivery. All execution
still goes through the audited executor_* functions of mcp_server.py (same guards, limits and receipts).

Auth: this process is its own single-owner OAuth 2.1 authorization server (dynamic client registration, PKCE,
stable refresh tokens). The only way to get a code is the /consent page, which needs the owner's passphrase.
Redirect URIs are limited to OpenAI hosts plus extra hosts listed in STATE_DIR/allowed_redirect_hosts.txt (read per registration). State (clients, tokens) is persisted so a restart does not log chats out.

Run:   python mcp_remote.py            (listens on 127.0.0.1:8766; expose it through a tunnel, see REMOTE_MCP.md)
Env:   AIYE_REMOTE_PUBLIC_URL  public https origin of the tunnel (default http://127.0.0.1:8766, local test only)
       AIYE_REMOTE_PORT        default 8766
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "drive-fetch"))

import doc_image_assets  # noqa: E402

from mcp.server.auth.provider import (  # noqa: E402
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken,
    RegistrationError, TokenError, construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402
from pydantic import BaseModel, ConfigDict, Field, model_validator  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import HTMLResponse, RedirectResponse, Response  # noqa: E402

STATE_DIR = Path(os.environ.get("AIYE_REMOTE_STATE", r"C:\AI\llm\aiye-executor\remote"))
PUBLIC_URL = os.environ.get("AIYE_REMOTE_PUBLIC_URL", "http://127.0.0.1:8766").rstrip("/")
PORT = int(os.environ.get("AIYE_REMOTE_PORT", "8766"))

ALLOWED_REDIRECT_HOSTS = {"chatgpt.com", "chat.openai.com", "platform.openai.com", "localhost", "127.0.0.1"}
EXTRA_REDIRECT_HOSTS_FILE = STATE_DIR / "allowed_redirect_hosts.txt"


def allowed_redirect_hosts() -> set[str]:
    """Built-in hosts plus one host per line from EXTRA_REDIRECT_HOSTS_FILE ('#' comments). Read on every registration."""
    hosts = set(ALLOWED_REDIRECT_HOSTS)
    try:
        for line in EXTRA_REDIRECT_HOSTS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip().lower()
            if line:
                hosts.add(line)
    except FileNotFoundError:
        pass
    return hosts
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 600
MAX_FAILS = 5
LOCK_SECONDS = 900
SCOPE = "hub"


def _hash_pass(passphrase: str, salt: bytes) -> str:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2**14, r=8, p=1).hex()


class Store:
    """JSON-file persistence for clients, codes, tokens and the owner's passphrase hash."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self.data: dict = {"clients": {}, "codes": {}, "access": {}, "refresh": {}, "owner": {}}
        if self.path.exists():
            try:
                self.data.update(json.loads(self.path.read_text("utf-8")))
            except (OSError, ValueError):
                pass
        self._ensure_owner()

    def _ensure_owner(self) -> None:
        if self.data["owner"].get("hash"):
            return
        passphrase = secrets.token_urlsafe(18)
        salt = secrets.token_bytes(16)
        self.data["owner"] = {"salt": salt.hex(), "hash": _hash_pass(passphrase, salt)}
        (self.dir / "OWNER_PASSPHRASE.txt").write_text(
            passphrase + "\n", encoding="utf-8")  # shown to the owner once at connector setup; delete after saving it
        self.save()

    def check_passphrase(self, candidate: str) -> bool:
        owner = self.data["owner"]
        calc = _hash_pass(candidate, bytes.fromhex(owner["salt"]))
        return secrets.compare_digest(calc, owner["hash"])

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        tmp.replace(self.path)

    def purge(self) -> None:
        now = time.time()
        for bucket in ("codes", "access", "refresh"):
            self.data[bucket] = {k: v for k, v in self.data[bucket].items()
                                 if v.get("expires_at") is None or v["expires_at"] > now}


class Provider:
    def __init__(self, store: Store):
        self.store = store
        self.pending: dict[str, tuple[float, OAuthClientInformationFull, AuthorizationParams]] = {}
        self.fails = 0
        self.locked_until = 0.0

    # --- clients -------------------------------------------------------------------------------------------
    async def get_client(self, client_id: str):
        raw = self.store.data["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            host = urlparse(str(uri)).hostname or ""
            if host not in allowed_redirect_hosts():
                print(f"register refused: redirect host not allowed: {host}", flush=True)
                raise RegistrationError("invalid_redirect_uri", f"redirect host not allowed: {host}")
        self.store.data["clients"][client_info.client_id] = json.loads(client_info.model_dump_json())
        self.store.save()

    # --- authorization -------------------------------------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pid = secrets.token_urlsafe(24)
        self.pending[pid] = (time.time() + PENDING_TTL, client, params)
        return f"{PUBLIC_URL}/consent?pid={pid}"

    def complete(self, pid: str, passphrase: str) -> str | None:
        """Return the redirect URL on success, None on a wrong passphrase / expired request."""
        entry = self.pending.get(pid)
        if not entry or entry[0] < time.time():
            self.pending.pop(pid, None)
            return None
        if time.time() < self.locked_until:
            return None
        if not self.store.check_passphrase(passphrase):
            self.fails += 1
            if self.fails >= MAX_FAILS:
                self.locked_until = time.time() + LOCK_SECONDS
                self.fails = 0
            return None
        self.fails = 0
        _, client, params = self.pending.pop(pid)
        code = secrets.token_urlsafe(32)
        self.store.data["codes"][code] = AuthorizationCode(
            code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
            client_id=client.client_id or "", code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject="owner").model_dump(mode="json")
        self.store.save()
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client, authorization_code: str):
        raw = self.store.data["codes"].get(authorization_code)
        if not raw or raw["client_id"] != client.client_id:
            return None
        return AuthorizationCode.model_validate(raw)

    def _issue(self, client_id: str, scopes: list[str], resource: str | None,
               refresh_token: str | None = None) -> OAuthToken:
        now = int(time.time())
        access = secrets.token_urlsafe(32)
        # MCP clients may refresh one connection concurrently. Immediate rotation made the
        # losing request mark the whole connector revoked. Rotation is optional in OAuth;
        # this single-owner server keeps the grant's refresh token stable and renews access.
        refresh = refresh_token or secrets.token_urlsafe(32)
        self.store.data["access"][access] = AccessToken(
            token=access, client_id=client_id, scopes=scopes, expires_at=now + ACCESS_TTL,
            resource=resource, subject="owner").model_dump(mode="json")
        self.store.data["refresh"][refresh] = RefreshToken(
            token=refresh, client_id=client_id, scopes=scopes, expires_at=now + REFRESH_TTL,
            resource=resource, subject="owner").model_dump(mode="json")
        self.store.purge()
        self.store.save()
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=refresh)

    async def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        self.store.data["codes"].pop(authorization_code.code, None)  # single use
        return self._issue(client.client_id or "", authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str):
        raw = self.store.data["refresh"].get(refresh_token)
        if not raw or raw["client_id"] != client.client_id:
            return None
        return RefreshToken.model_validate(raw)

    async def exchange_refresh_token(self, client, refresh_token, scopes) -> OAuthToken:
        granted = [s for s in scopes if s in refresh_token.scopes] or refresh_token.scopes
        return self._issue(client.client_id or "", granted, refresh_token.resource,
                           refresh_token=refresh_token.token)

    async def load_access_token(self, token: str):
        raw = self.store.data["access"].get(token)
        if not raw:
            return None
        access = AccessToken.model_validate(raw)
        if access.expires_at is not None and access.expires_at < time.time():
            return None
        return access

    async def revoke_token(self, token) -> None:
        self.store.data["access"].pop(token.token, None)
        self.store.data["refresh"].pop(token.token, None)
        self.store.save()


store = Store(STATE_DIR)
provider = Provider(store)

mcp = MCPServer(
    "aiye-hub",
    instructions=("AIYE local executor hub on the owner's AORUS machine and the zero-RDC execution path. "
                  "Use hub_read for fixed read-only operations. For Google Docs use the exact tool: "
                  "hub_doc_review_batch for additive comments/tracked suggestions, hub_doc_review_batch_status for its receipt, "
                  "hub_doc_review_state for current comments/suggestions through the same Google authorization, "
                  "hub_doc_review_projection for accepted/rejected/inline text projections without changing suggestions, "
                  "hub_doc_insert for a guarded insertion, "
                  "hub_doc_create for a new document, or hub_doc_patch_text for a direct exact-text patch. "
                  "hub_host_exec for arbitrary audited PowerShell/bash, hub_process_action for long-running processes, "
                  "and hub_job_deliver for checked push/fast-forward/cleanup after an accepted Hub order. "
                  "hub_call remains the live fallback for executor_* functions not yet given a precise stable facade. "
                  "One call per intent; use durable receipts after a lost response."),
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=f"{PUBLIC_URL}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[SCOPE],
        validate_token_resource=False,
    ),
)

# STABLE FACADE. ChatGPT freezes a connector's tool list at publish time, so these signatures must never change:
# the hub behind them changes daily and is picked up on every call (remote_dispatch.py runs in a fresh process).
# Only executor_* functions of mcp_server.py are reachable. Host shell and files are deliberately exposed through
# their audited Hub tools: this facade replaces paid RDC rather than silently removing its core capability.
import subprocess  # noqa: E402

DISPATCH = Path(__file__).resolve().parent / "remote_dispatch.py"
HUB_PY = os.environ.get("AIYE_HUB_PYTHON", sys.executable)
CALL_TIMEOUT = 110


import contextvars  # noqa: E402

# short hash of the OpenAI chat session of the request being served (set by _CallerProbe, read by _dispatch): the hub's only handle on
# "which chat is this" (2026-12-20: x-openai-session is constant inside one chat and differs between chats)
CALLER_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("caller_session", default="")


def session_hash(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:10] if value not in (None, "") else ""


def _dispatch(cmd: dict) -> dict:
    """One facade command -> answer. First the warm worker pool, asked IN THIS PROCESS (a socket round trip, a few ms: no
    Python start, no import of the thin client); only when nothing was started there (no worker, all busy, code changed,
    AIYE_WARM_DISABLE=1) the old fresh-process path. A request a worker ACCEPTED is never re-run (host_exec twice)."""
    sess = CALLER_SESSION.get()
    if sess and not cmd.get("session"):
        cmd = {**cmd, "session": sess}
    out = _dispatch_warm(cmd)
    return out if out is not None else _dispatch_fresh(cmd)


_WARM_MTIME = [None]


def _warm_module():
    """warm_dispatch imported once, re-imported when its file changed: the facade lives for weeks, the client must not go stale."""
    import importlib
    import warm_dispatch
    mt = os.stat(warm_dispatch.__file__).st_mtime_ns
    if _WARM_MTIME[0] is None:
        _WARM_MTIME[0] = mt
    elif mt != _WARM_MTIME[0]:
        warm_dispatch = importlib.reload(warm_dispatch)
        _WARM_MTIME[0] = mt
    return warm_dispatch


def _dispatch_warm(cmd: dict) -> dict | None:
    if os.environ.get("AIYE_WARM_DISABLE") == "1":
        return None
    try:
        warm_dispatch = _warm_module()
        root = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
        return warm_dispatch.call(root, cmd, time.time())   # its socket timeouts keep CALL_TIMEOUT; t0 = AIYE_DISPATCH_T0 for the worker
    except Exception:  # noqa: BLE001 - the warm path is an optimisation, never a reason to fail a call
        return None


def _dispatch_fresh(cmd: dict) -> dict:
    import answer_budget
    t0 = time.time()
    proc = subprocess.Popen([HUB_PY, str(DISPATCH)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", cwd=str(DISPATCH.parent), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        stdout, stderr = proc.communicate(json.dumps(cmd), timeout=min(CALL_TIMEOUT, answer_budget.budget_s(cmd)))
    except subprocess.TimeoutExpired:
        # answer the chat now (it cuts a call at ~28 s); the dispatcher is NOT killed here - a write may be half way - its own
        # receipt lives in the hub; a reaper thread ends it at CALL_TIMEOUT as before
        def _reap() -> None:
            try:
                proc.communicate(timeout=max(1.0, CALL_TIMEOUT - (time.time() - t0)))
            except Exception:  # noqa: BLE001
                proc.kill()
                proc.communicate()
        threading.Thread(target=_reap, daemon=True).start()
        return answer_budget.late_answer(cmd, time.time() - t0)
    p = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "error": "hub dispatcher failed", "stderr": (p.stderr or "")[-800:]}


_registered = [
    "hub_catalog", "hub_call", "hub_read",
    "hub_doc_review_batch", "hub_doc_review_batch_status", "hub_doc_review_state", "hub_doc_review_projection", "hub_doc_insert", "hub_doc_create", "hub_doc_patch_text",
    "hub_host_exec", "hub_host_run", "hub_process_action", "hub_job_deliver",
]


@mcp.tool()
def hub_catalog() -> dict:
    """List the hub's tools right now (names, descriptions, JSON parameter schemas). The list changes as the hub
    evolves; call this once per conversation, then use hub_call."""
    return _dispatch({"op": "catalog"})


@mcp.tool()
def hub_call(tool: str, arguments: dict | None = None, project: str = "", chat_label: str = "", chat: str = "") -> dict:
    """Call one hub tool by name with a JSON object of arguments, e.g. tool="executor_order", arguments={...}.
    Names and parameters come from hub_catalog. One call per intent; do not poll.
    project / chat_label (optional): name yourself - the project this chat works on and a short name of the chat; the hub records them.
    chat (optional): this chat's own link https://chatgpt.com/c/<id>; when all jobs you started are finished the hub writes the results into this chat."""
    return _dispatch({"op": "call", "tool": tool, "arguments": arguments or {}, "project": project, "chat_label": chat_label,
                      "chat": chat})


READ_OPERATIONS = {
    "executor_branch_audit", "executor_branch_exception_status", "executor_branch_policy_inventory",
    "executor_branch_repository_inventory", "executor_branch_status", "executor_bug_status", "executor_chat_resume",
    "executor_doc_review_batch_status", "executor_doc_review_state",
    "executor_doc_review_projection",
    "executor_host_exec_recent", "executor_host_fetch", "executor_host_find", "executor_host_list",
    "executor_host_read", "executor_host_status", "executor_order_status", "executor_proc_list",
    "executor_proc_read", "executor_projects", "executor_repo_status", "executor_report", "executor_status",
    "executor_watch",
}


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_read(
    operation: Literal[
        "executor_branch_audit", "executor_branch_exception_status", "executor_branch_policy_inventory",
        "executor_branch_repository_inventory", "executor_branch_status", "executor_bug_status", "executor_chat_resume",
        "executor_doc_review_batch_status", "executor_doc_review_state",
        "executor_doc_review_projection",
        "executor_host_exec_recent", "executor_host_fetch", "executor_host_find", "executor_host_list",
        "executor_host_read", "executor_host_status", "executor_order_status", "executor_proc_list",
        "executor_proc_read", "executor_projects", "executor_repo_status", "executor_report", "executor_status",
        "executor_watch"
    ],
    arguments: dict | None = None,
) -> dict:
    """Run one fixed read-only Hub operation without inheriting the risk of generic hub_call.

    This is the normal route for receipts, job/order status, host/file discovery and reads, process output,
    repository status, and Branch Manager inventories. It never repeats a write after a lost response.
    """
    if operation not in READ_OPERATIONS:
        return {"ok": False, "error": "READ_OPERATION_NOT_ALLOWED", "allowed": sorted(READ_OPERATIONS)}
    return _dispatch({"op": "call", "tool": operation, "arguments": arguments or {}})


class _StrictToolModel(BaseModel):
    """Reject fields that are not part of the published tool contract."""

    model_config = ConfigDict(extra="forbid")


class DocSuggestionOperation(_StrictToolModel):
    """One native tracked suggestion anchored to exact text."""

    kind: Literal["suggest"]
    mode: Literal["replace", "delete", "insert_after"]
    quote: str = Field(min_length=1)
    replacement: str = ""
    occurrence: int = Field(default=1, ge=1)
    tab_id: str = ""

    @model_validator(mode="after")
    def validate_replacement(self) -> "DocSuggestionOperation":
        if self.mode in ("replace", "insert_after") and not self.replacement:
            raise ValueError(f"{self.mode} requires replacement text")
        return self


class DocCommentAddOperation(_StrictToolModel):
    """One additive anchored comment."""

    kind: Literal["comment"]
    op: Literal["add"]
    content: str = Field(min_length=1)
    quote: str = ""
    occurrence: int = Field(default=1, ge=1)
    tab_id: str = ""
    start_index: int = Field(default=0, ge=0)
    end_index: int = Field(default=0, ge=0)
    assignee: str = ""

    @model_validator(mode="after")
    def validate_anchor(self) -> "DocCommentAddOperation":
        if not self.quote and not (self.start_index < self.end_index):
            raise ValueError("a comment requires quote or start_index < end_index")
        return self


class DocCommentReplyOperation(_StrictToolModel):
    """One additive reply to an existing comment thread."""

    kind: Literal["comment"]
    op: Literal["reply"]
    comment_id: str = Field(min_length=1)
    content: str = Field(min_length=1)


class DocImageSuggestionOperation(_StrictToolModel):
    """One native suggested inline-image insertion or text-scheme replacement."""

    kind: Literal["suggest_image"]
    mode: Literal["replace", "insert_before", "insert_after"] = "replace"
    quote: str = Field(min_length=1)
    occurrence: int = Field(default=1, ge=1)
    tab_id: str = ""
    uri: str = ""
    local_path: str = ""
    drive_file: str = ""
    width_pt: float | None = Field(default=None, gt=0, le=1000)
    height_pt: float | None = Field(default=None, gt=0, le=1000)

    @model_validator(mode="after")
    def validate_source(self) -> "DocImageSuggestionOperation":
        if sum(bool(value.strip()) for value in (self.uri, self.local_path, self.drive_file)) != 1:
            raise ValueError("give exactly one image source: uri, local_path, or drive_file")
        return self


DocReviewOperation = (DocSuggestionOperation | DocImageSuggestionOperation |
                      DocCommentAddOperation | DocCommentReplyOperation)


class DocTextReplacement(BaseModel):
    """One exact replacement for the direct patch tool."""

    model_config = ConfigDict(extra="forbid")

    find: str = Field(min_length=1)
    replace: str
    expected_occurrences: int | None = Field(default=None, ge=0)


def _caller_dispatch(tool: str, arguments: dict, project: str, chat_label: str, chat: str) -> dict:
    return _dispatch({"op": "call", "tool": tool, "arguments": arguments,
                      "project": project, "chat_label": chat_label, "chat": chat})


@mcp.tool(annotations=ToolAnnotations(
    title="Add Google Docs review",
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_doc_review_batch(
    file: Annotated[str, Field(min_length=1)],
    operations: Annotated[list[DocReviewOperation], Field(min_length=1, max_length=50)],
    idempotency_key: Annotated[str, Field(min_length=4, max_length=200)],
    required_revision_id: str = "",
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Add one bounded batch of native Google Docs suggestions and comments to a private connected document.

    Text suggestions and suggested inline images (public URI, safe local raster, or private Drive raster) remain
    accept/reject changes. The tool never changes source text directly, accepts/rejects suggestions, resolves/deletes
    comments, creates Docs files, or invokes another Hub operation. All anchors are preflighted on one revision. Reuse
    the same idempotency_key after a lost reply; the Hub returns the durable result without duplicating writes.
    """
    return _caller_dispatch("executor_doc_review_batch", {
        "file": file,
        "operations": [item.model_dump(exclude_none=True) for item in operations],
        "idempotency_key": idempotency_key,
        "required_revision_id": required_revision_id,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    title="Read Google Docs review receipt",
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_doc_review_batch_status(
    idempotency_key: Annotated[str, Field(min_length=4, max_length=200)],
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Read the durable receipt for one Google Docs review batch without repeating or changing the document.

    NOT_FOUND proves that this Hub did not receive the supplied key. Use the exact key from hub_doc_review_batch.
    """
    return _caller_dispatch("executor_doc_review_batch_status", {
        "idempotency_key": idempotency_key,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    title="Read Google Docs review state",
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_doc_review_state(
    file: Annotated[str, Field(min_length=1)],
    comment_ids: list[str] | None = None,
    include_content: bool = False,
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Read revision, comments/replies and suggestions through the Hub's own Google authorization.

    This bounded read omits document body text. Use it for post-write verification and receipt reconciliation instead
    of calling a separate Google Drive connector. Filter known comment threads with comment_ids and request their text
    only when needed with include_content.
    """
    return _caller_dispatch("executor_doc_review_state", {
        "file": file,
        "comment_ids": comment_ids or [],
        "include_content": include_content,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    title="Read Google Docs suggestion projection",
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_doc_review_projection(
    file: Annotated[str, Field(min_length=1)],
    tab_id: str = "",
    mode: Literal["accepted", "rejected", "inline"] = "accepted",
    offset: Annotated[int, Field(ge=0)] = 0,
    max_chars: Annotated[int, Field(ge=1, le=100000)] = 40000,
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Read one tab as if all suggestions were accepted/rejected, or in inline review mode.

    This is a paged read-only projection: it never accepts, rejects, deletes, or edits a suggestion. Continue a long
    result with offset=next_offset. Use accepted to verify the effective post-review text through the same Hub channel.
    """
    return _caller_dispatch("executor_doc_review_projection", {
        "file": file,
        "tab_id": tab_id,
        "mode": mode,
        "offset": offset,
        "max_chars": max_chars,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    title="Insert into Google Doc",
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_doc_insert(
    file: Annotated[str, Field(min_length=1)],
    quote: Annotated[str, Field(min_length=1)],
    content: Annotated[str, Field(min_length=1)],
    occurrence: Annotated[int, Field(ge=1)] = 1,
    where: Literal["before", "after"] = "before",
    format: Literal["markdown", "text"] = "markdown",  # noqa: A002
    tab_id: str = "",
    required_revision_id: str = "",
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Insert one formatted block before or after an exact quote in a private connected Google Doc.

    The quote and revision guard prevent a guessed location; an already present block is returned as duplicate_reused.
    This tool cannot replace/delete existing text or invoke another Hub operation.
    """
    return _caller_dispatch("executor_doc_insert", {
        "file": file, "quote": quote, "content": content, "occurrence": occurrence, "where": where,
        "format": format, "tab_id": tab_id, "required_revision_id": required_revision_id,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    title="Create Google Doc",
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False,
))
def hub_doc_create(
    title: str,
    content: str,
    format: Literal["markdown", "html", "text"] = "markdown",  # noqa: A002
    folder: str = "",
    idempotency_key: str = "",
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Create one formatted document in the owner's private connected Google Drive and verify it by readback.

    Repeating the same request and idempotency_key returns the existing document instead of creating a duplicate.
    This tool cannot edit, replace, move, share, or delete an existing file.
    """
    return _caller_dispatch("executor_doc_create", {
        "title": title, "content": content, "format": format, "folder": folder,
        "idempotency_key": idempotency_key,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    title="Patch Google Doc text",
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False,
))
def hub_doc_patch_text(
    file: str,
    replacements: Annotated[list[DocTextReplacement], Field(min_length=1, max_length=50)],
    tab_id: str = "",
    required_revision_id: str = "",
    project: str = "",
    chat_label: str = "",
    chat: str = "",
) -> dict:
    """Directly replace exact text occurrences in one private connected Google Doc tab.

    This is intentionally separate and marked destructive because it changes source text. Count mismatches or a stale
    revision refuse the whole patch; an exact retry is idempotent.
    """
    return _caller_dispatch("executor_doc_patch_text", {
        "file": file,
        "replacements": [item.model_dump(exclude_none=True) for item in replacements],
        "tab_id": tab_id,
        "required_revision_id": required_revision_id,
    }, project, chat_label, chat)


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True,
))
def hub_host_exec(host: str, command: str, timeout_s: int = 60, idempotency_key: str = "") -> dict:
    """Run arbitrary audited PowerShell (Windows) or bash (Linux) through the Hub: the RDC-parity route.

    The Hub's host guard, readable-root/secret rules, timeout, output cap, idempotency receipt and audit remain active.
    A long command returns call_id; recover it with hub_read(operation='executor_host_exec_recent', ...).
    """
    return _dispatch({"op": "call", "tool": "executor_host_exec", "arguments": {
        "host": host, "command": command, "timeout_s": timeout_s, "idempotency_key": idempotency_key,
    }})


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True,
))
def hub_host_run(host: str, name: str) -> dict:
    """Run one named Hub host command. Use hub_host_exec when free-form PowerShell/bash is required."""
    return _dispatch({"op": "call", "tool": "executor_host_run", "arguments": {"host": host, "name": name}})


PROCESS_ACTIONS = {"executor_proc_start", "executor_proc_send", "executor_proc_stop", "executor_proc_extend"}


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True,
))
def hub_process_action(
    operation: Literal["executor_proc_start", "executor_proc_send", "executor_proc_stop", "executor_proc_extend"],
    arguments: dict,
) -> dict:
    """Start/control/stop a long-running or interactive audited host process.

    Read process output with hub_read(operation='executor_proc_read', ...). This is the persistent-process half of
    RDC parity; it keeps the exact executor_proc_* guards instead of inventing a second execution backend.
    """
    if operation not in PROCESS_ACTIONS:
        return {"ok": False, "error": "PROCESS_ACTION_NOT_ALLOWED", "allowed": sorted(PROCESS_ACTIONS)}
    return _dispatch({"op": "call", "tool": operation, "arguments": arguments or {}})


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True,
))
def hub_job_deliver(
    order_id: str,
    target_ref: str,
    owner_approved_by: str,
    reason: str,
    cleanup: bool = True,
) -> dict:
    """Push and fast-forward a completed, tested and independently reviewed Hub order, then clean its work branch.

    The inner tool refuses anything except READY_FOR_HUMAN_ACCEPTANCE, verifies the exact receipt commit, uses an
    ordinary non-force fast-forward push, and never edits a dirty canonical checkout. Repeating the same request
    returns its durable delivery receipt.
    """
    return _dispatch({"op": "call", "tool": "executor_order_deliver", "arguments": {
        "order_id": order_id, "target_ref": target_ref, "owner_approved_by": owner_approved_by,
        "reason": reason, "cleanup": cleanup,
    }})


_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>AIYE hub: подключение</title>
<body style="font-family:system-ui;max-width:28rem;margin:4rem auto;padding:0 1rem">
<h2>Подключить чат к хабу AIYE</h2>
<p>Клиент: <b>{client}</b>. Он получит доступ к очереди, файлам, PowerShell/bash, процессам, Docs и Git через аудит Хаба.</p>
<form method=post action=/consent><input type=hidden name=pid value="{pid}">
<input type=password name=passphrase placeholder="Парольная фраза владельца" autofocus required style="width:100%;padding:.6rem">
<p><button style="padding:.6rem 1rem">Разрешить</button></p></form>{msg}</body>"""


@mcp.custom_route("/consent", methods=["GET", "POST"])
async def consent(request: Request) -> Response:
    if request.method == "GET":
        pid = request.query_params.get("pid", "")
        entry = provider.pending.get(pid)
        if not entry or entry[0] < time.time():
            return HTMLResponse("<p>Запрос устарел или не найден. Начните подключение заново.</p>", status_code=400)
        name = html.escape(entry[1].client_name or entry[1].client_id or "?")
        return HTMLResponse(_PAGE.format(client=name, pid=html.escape(pid), msg=""))
    form = await request.form()
    pid, passphrase = str(form.get("pid", "")), str(form.get("passphrase", ""))
    url = provider.complete(pid, passphrase)
    if url is None:
        locked = time.time() < provider.locked_until
        msg = "<p style=color:#b00>Заблокировано на 15 минут.</p>" if locked else "<p style=color:#b00>Неверно или запрос устарел.</p>"
        entry = provider.pending.get(pid)
        if not entry:
            return HTMLResponse("<p>Запрос устарел. Начните подключение заново.</p>", status_code=400)
        name = html.escape(entry[1].client_name or entry[1].client_id or "?")
        return HTMLResponse(_PAGE.format(client=name, pid=html.escape(pid), msg=msg), status_code=403)
    return RedirectResponse(url, status_code=302)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    return Response(json.dumps({"ok": True, "tools": len(_registered)}), media_type="application/json")


@mcp.custom_route("/doc-image/{token}", methods=["GET", "HEAD"])
async def doc_image(request: Request) -> Response:
    """Serve one unguessable, short-lived raster while Google copies it into Docs."""
    try:
        meta, data = doc_image_assets.read_asset(str(request.path_params.get("token") or ""))
    except doc_image_assets.ImageAssetError:
        return Response("not found", status_code=404, media_type="text/plain")
    headers = {"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"}
    return Response(b"" if request.method == "HEAD" else data, media_type=meta["mime_type"], headers=headers)


def build_app():
    host = urlparse(PUBLIC_URL).netloc
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[host, f"127.0.0.1:{PORT}", f"localhost:{PORT}"],
        allowed_origins=[f"https://{h}" for h in ("chatgpt.com", "chat.openai.com")] + [PUBLIC_URL])
    # stateless_http: every POST stands alone, so a chat that comes back after a pause longer than the 30-minute session idle
    # timeout is not answered "unknown or expired session ID" (18 such rejections in server.err.log, 2026-12-08; ChatGPT then
    # reports "Code Mode continuation is no longer available"). The facade tools are plain request/response, no server push.
    return _CallerProbe(mcp.streamable_http_app(transport_security=security, stateless_http=True))


class _CallerProbe:
    """Owner 2026-12-20: chats die ("You stopped") and the hub cannot wake them because calls carry no chat identity (chat_label
    is empty on almost every call). This records WHICH header names and `_meta` keys OpenAI really sends on tools/call (names plus a
    short hash of identity-like values, never the values, never Authorization/Cookie), to STATE_DIR/caller-probe.jsonl, 400 lines max,
    so the hub can map a call to its chat and push the result back instead of the chat waiting. Pure ASGI: the body is replayed."""
    LIMIT = 400
    SKIP = {"authorization", "cookie", "x-forwarded-for", "cf-connecting-ip"}

    def __init__(self, app):
        self.app = app

    def __getattr__(self, name):
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" or not str(scope.get("path", "")).endswith("/mcp"):
            return await self.app(scope, receive, send)
        chunks, more = [], True
        while more:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        body = b"".join(chunks)
        try:
            self._record(scope, body)
        except Exception:  # noqa: BLE001 - a probe must never break a call
            pass
        try:
            hdr = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            data = json.loads(body.decode("utf-8", "replace"))
            meta = ((data.get("params") or {}).get("_meta") or {}) if isinstance(data, dict) else {}
            CALLER_SESSION.set(session_hash(hdr.get("x-openai-session") or meta.get("openai/session")))
        except Exception:  # noqa: BLE001
            CALLER_SESSION.set("")
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()
        # Measurement only (owner 2026-12-22, "You stopped" hunt): size/time of every POST /mcp answer, turn accounting per chat session.
        t0 = time.time()
        acc = {"resp": 0, "first": None, "status": None}

        async def counting_send(message):
            if message.get("type") == "http.response.start":
                acc["status"] = message.get("status")
            elif message.get("type") == "http.response.body":
                acc["resp"] += len(message.get("body", b"") or b"")
                if acc["first"] is None:
                    acc["first"] = time.time() - t0
            await send(message)
        try:
            return await self.app(scope, replay, counting_send)
        finally:
            try:
                self._measure(body, t0, acc)
            except Exception:  # noqa: BLE001 - measurement must never break a call
                pass

    _TURNS: dict = {}
    TURN_GAP_S = 120

    def _measure(self, body: bytes, t0: float, acc: dict) -> None:
        data = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(data, dict):
            return
        method = data.get("method") or "?"
        params = data.get("params") or {}
        name = params.get("name") if method == "tools/call" else None
        sess = CALLER_SESSION.get("") if hasattr(CALLER_SESSION, "get") else ""
        turn = self._TURNS.get(sess)
        if method == "tools/call":
            if not turn or t0 - turn["last"] > self.TURN_GAP_S:
                turn = {"start": t0, "last": t0, "n": 0, "bytes": 0, "n_tools": 0}
                self._TURNS[sess] = turn
            turn["n"] += 1
            turn["bytes"] += acc["resp"]
            turn["last"] = time.time()
            if len(self._TURNS) > 500:
                self._TURNS.pop(next(iter(self._TURNS)))
        row = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t0)), "port": PORT, "method": method, "tool": name,
               "inner": ((params.get("arguments") or {}).get("tool") if name in ("hub_call", "hub_read") else None),
               "session": sess, "req_bytes": len(body), "resp_bytes": acc["resp"], "status": acc["status"],
               "ms": round((time.time() - t0) * 1000), "first_byte_ms": round((acc["first"] or 0) * 1000)}
        if method == "tools/call" and turn:
            row.update(turn_n=turn["n"], turn_bytes=turn["bytes"], turn_s=round(t0 - turn["start"], 1))
        path = STATE_DIR / "facade-probe.jsonl"
        if path.exists() and path.stat().st_size > 30 * 1024 * 1024:
            path.replace(STATE_DIR / "facade-probe.prev.jsonl")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _record(self, scope, body: bytes) -> None:
        import hashlib
        data = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(data, dict) or data.get("method") != "tools/call":
            return
        path = STATE_DIR / "caller-probe.jsonl"
        if path.exists() and path.stat().st_size > 400 * 1024:
            return
        short = lambda v: hashlib.sha256(str(v).encode()).hexdigest()[:10]  # noqa: E731
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        ident = ("session", "conversation", "thread", "chat", "request-id", "user", "subject", "device", "agent")
        hdr = {k: (short(v) if any(i in k for i in ident) else "") for k, v in headers.items() if k not in self.SKIP}
        meta = (data.get("params") or {}).get("_meta") or {}
        row = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "tool": (data.get("params") or {}).get("name"),
               "headers": hdr, "meta": {k: (short(v) if isinstance(v, (str, int)) else type(v).__name__) for k, v in meta.items()}}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    import uvicorn
    print(f"aiye-hub remote MCP: {len(_registered)} tools, public {PUBLIC_URL}/mcp, state {STATE_DIR}", flush=True)
    from access_log import AccessLog  # timestamped access lines (uvicorn's own carry no time); its default access_log is off
    uvicorn.run(AccessLog(build_app()), host="127.0.0.1", port=PORT, log_level="info", access_log=False)
