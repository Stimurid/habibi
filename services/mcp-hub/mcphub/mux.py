"""ServerRuntime: one lazily started stdio child serving any number of clients.

Used by the shim (one client = the agent's stdin) and by the gateway (many HTTP sessions).
Answers initialize/ping/tools/list/... from the manifest cache, starts the child only for real work
(tools/call, prompts/get, resources/read, ...), remaps JSON-RPC ids and progress tokens, routes replies,
translates cancellation, and stops the child when idle.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from .child import ChildRegistry, ManagedChild
from .config import ServerSpec
from .manifest import ManifestStore

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LIST_METHODS = {  # method -> (capability, manifest key, result key)
    "tools/list": ("tools", "tools", "tools"),
    "prompts/list": ("prompts", "prompts", "prompts"),
    "resources/list": ("resources", "resources", "resources"),
    "resources/templates/list": ("resources", "templates", "resourceTemplates"),
}
LOCAL_ONLY = {"ping", "logging/setLevel"}


class Client:
    """Anything that talks to a runtime. send() delivers a JSON-RPC message to that client."""
    id: str = ""

    async def send(self, msg: dict) -> None:  # pragma: no cover - interface
        raise NotImplementedError


def _err(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


class ServerRuntime:
    def __init__(self, spec: ServerSpec, manifests: ManifestStore, clock: Callable[[], float] = time.monotonic,
                 log_dir=None, registry: ChildRegistry | None = None,
                 child_factory: Callable[..., ManagedChild] = ManagedChild,
                 on_activity: Callable[[Client], None] | None = None):
        self.spec, self.manifests, self.clock = spec, manifests, clock
        self.log_dir, self.registry, self.child_factory = log_dir, registry, child_factory
        self.on_activity = on_activity
        self.child: ManagedChild | None = None
        self.clients: dict[str, Client] = {}
        self.pending: dict[int, tuple[Client, object, str | None, object]] = {}   # upstream id -> (client, orig id, token)
        self.tokens: dict[str, int] = {}                                    # upstream token -> upstream id
        self.internal: dict[int, asyncio.Future] = {}
        self.manifest: dict | None = None
        self.last_activity = clock()
        self.starts = 0
        self.events: list[tuple[str, str]] = []
        self._next_id = 0
        self._start_lock = asyncio.Lock()
        self._bg: set[asyncio.Task] = set()
        self.key = spec.fingerprint()

    # ---- state -----------------------------------------------------------------------------------------
    @property
    def child_alive(self) -> bool:
        return self.child is not None and self.child.alive

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def attach(self, client: Client) -> None:
        self.clients[client.id] = client

    async def detach(self, client: Client) -> None:
        """Client left: cancel its in-flight work upstream so the shared child does not keep computing for nobody."""
        self.clients.pop(client.id, None)
        for uid in [u for u, (c, _, _, _) in self.pending.items() if c is client]:
            await self._cancel_upstream(uid, "client left")

    def _load_manifest(self) -> dict | None:
        if self.manifest is None:
            self.manifest = self.manifests.load(self.spec.name, self.key)
        return self.manifest

    # ---- child lifecycle -------------------------------------------------------------------------------
    async def ensure_child(self) -> None:
        async with self._start_lock:
            if self.child_alive:
                return
            child = self.child_factory(self.spec, self._on_child_message, self._on_child_exit,
                                       self.log_dir, self.registry)
            await child.start()
            self.child = child
            self.starts += 1
            self.events.append(("start", ""))
            try:
                init = await self._request_internal(
                    "initialize", {"protocolVersion": PROTOCOL_VERSIONS[0], "capabilities": {},
                                   "clientInfo": {"name": "mcp-hub", "version": "0.1.0"}}, timeout=60)
                await child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                cached = self._load_manifest()
                if cached is None or self._differs(cached.get("initialize"), init):
                    await self._build_manifest(init)
            except BaseException:
                await self._stop_child("start_failed")
                raise
            self.last_activity = self.clock()

    @staticmethod
    def _differs(a: dict | None, b: dict) -> bool:
        a = a or {}
        return (a.get("serverInfo"), a.get("capabilities")) != (b.get("serverInfo"), b.get("capabilities"))

    async def _build_manifest(self, init: dict) -> None:
        caps = init.get("capabilities") or {}
        manifest: dict = {"initialize": init, "tools": [], "prompts": [], "resources": [], "templates": []}
        for method, (cap, key, rkey) in LIST_METHODS.items():
            if cap not in caps:
                continue
            cursor, items = None, []
            for _ in range(100):
                res = await self._request_internal(method, {"cursor": cursor} if cursor else {}, timeout=60)
                items += res.get(rkey, [])
                cursor = res.get("nextCursor")
                if not cursor:
                    break
            manifest[key] = items
        self.manifest = manifest
        self.manifests.save(self.spec.name, self.key, manifest)

    async def _request_internal(self, method: str, params: dict, timeout: float) -> dict:
        uid = self._id()
        fut = asyncio.get_running_loop().create_future()
        self.internal[uid] = fut
        try:
            assert self.child
            await self.child.send({"jsonrpc": "2.0", "id": uid, "method": method, "params": params})
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self.internal.pop(uid, None)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    async def _stop_child(self, reason: str) -> None:
        child, self.child = self.child, None
        if child:
            self.events.append(("stop", reason))
            await self._fail_all("server stopped: " + reason)
            await child.stop()

    async def stop(self, reason: str = "shutdown") -> None:
        await self._stop_child(reason)
        for t in list(self._bg):
            t.cancel()

    async def tick(self) -> str | None:
        """Idle policy for a runtime on its own (shim). The hub uses LeaseTable.decide instead."""
        if self.child_alive and not self.pending and self.clock() - self.last_activity >= self.spec.idle_ttl:
            await self._stop_child("idle")
            return "idle"
        return None

    async def _fail_all(self, why: str) -> None:
        pend, self.pending, self.tokens = self.pending, {}, {}
        for uid, (client, orig, _, _) in pend.items():
            await self._deliver(client, _err(orig, -32603, why))
        for fut in self.internal.values():
            if not fut.done():
                fut.set_exception(ConnectionError(why))

    async def _on_child_exit(self, child: ManagedChild) -> None:
        if self.child is child:
            self.child = None
            self.events.append(("exit", "unexpected"))
            await self._fail_all("server process exited")

    # ---- client -> server ------------------------------------------------------------------------------
    async def handle(self, client: Client, msg: dict) -> None:
        method, mid = msg.get("method"), msg.get("id")
        if method is None:  # a client's response to a server request: we never forward server requests
            return
        if mid is None:
            await self._client_notification(client, msg)
            return
        if self.on_activity:
            self.on_activity(client)
        try:
            if method == "initialize":
                await self._initialize(client, msg)
            elif method in LOCAL_ONLY:
                await self._deliver(client, {"jsonrpc": "2.0", "id": mid, "result": {}})
            elif method in LIST_METHODS:
                await self._list(client, msg)
            else:
                await self._forward(client, msg)
        except Exception as e:
            await self._deliver(client, _err(mid, -32603, f"mcp-hub: {type(e).__name__}: {e}"))

    async def _client_notification(self, client: Client, msg: dict) -> None:
        m = msg["method"]
        if m == "notifications/cancelled":
            rid = (msg.get("params") or {}).get("requestId")
            for uid, (c, orig, _, _) in list(self.pending.items()):
                if c is client and orig == rid and type(orig) is type(rid):
                    await self._cancel_upstream(uid, (msg.get("params") or {}).get("reason"))
                    break
        # notifications/initialized and the rest are per-client handshake state: the hub owns the child's handshake

    async def _cancel_upstream(self, uid: int, reason) -> None:
        entry = self.pending.pop(uid, None)
        if entry and entry[2]:
            self.tokens.pop(entry[2], None)
        if entry and self.child_alive:
            params = {"requestId": uid}
            if reason:
                params["reason"] = reason
            try:
                await self.child.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params})
            except ConnectionError:
                pass

    async def _initialize(self, client: Client, msg: dict) -> None:
        manifest = self._load_manifest()
        if manifest is None:
            await self.ensure_child()
            manifest = self.manifest
        res = dict(manifest["initialize"])
        asked = (msg.get("params") or {}).get("protocolVersion")
        if asked in PROTOCOL_VERSIONS:
            res["protocolVersion"] = asked
        await self._deliver(client, {"jsonrpc": "2.0", "id": msg["id"], "result": res})

    async def _list(self, client: Client, msg: dict) -> None:
        cap, key, rkey = LIST_METHODS[msg["method"]]
        manifest = self._load_manifest()
        if manifest is None:
            await self.ensure_child()
            manifest = self.manifest
        if cap not in (manifest["initialize"].get("capabilities") or {}):
            await self._deliver(client, _err(msg["id"], -32601, f"{msg['method']} not supported"))
            return
        await self._deliver(client, {"jsonrpc": "2.0", "id": msg["id"], "result": {rkey: manifest.get(key, [])}})

    async def _forward(self, client: Client, msg: dict) -> None:
        await self.ensure_child()
        uid = self._id()
        params = dict(msg.get("params") or {})
        token = orig_token = None
        meta = params.get("_meta")
        if isinstance(meta, dict) and "progressToken" in meta:
            orig_token = meta["progressToken"]
            token = f"hub-{uid}"
            params["_meta"] = {**meta, "progressToken": token}
            self.tokens[token] = uid
        self.pending[uid] = (client, msg["id"], token, orig_token)
        self.last_activity = self.clock()
        await self.child.send({"jsonrpc": "2.0", "id": uid, "method": msg["method"], "params": params})

    # ---- server -> client ------------------------------------------------------------------------------
    async def _on_child_message(self, msg: dict) -> None:
        self.last_activity = self.clock()
        method, mid = msg.get("method"), msg.get("id")
        if method is None and mid is not None:
            fut = self.internal.get(mid)
            if fut:
                if not fut.done():
                    fut.set_result(msg)
                return
            entry = self.pending.pop(mid, None)
            if entry is None:
                return  # response to a cancelled / unknown request: drop
            client, orig, token, _ = entry
            if token:
                self.tokens.pop(token, None)
            out = dict(msg)
            out["id"] = orig
            await self._deliver(client, out)
        elif method is not None and mid is not None:
            # server->client request (sampling/roots/elicitation): a shared child has no single client to ask
            try:
                await self.child.send(_err(mid, -32601, "mcp-hub: server-initiated requests are not supported"))
            except Exception:
                pass
        elif method is not None:
            await self._server_notification(msg)

    async def _server_notification(self, msg: dict) -> None:
        method, params = msg["method"], msg.get("params") or {}
        if method == "notifications/progress":
            uid = self.tokens.get(params.get("progressToken"))
            entry = self.pending.get(uid) if uid is not None else None
            if entry:
                client, _, _, orig_token = entry
                await self._deliver(client, {**msg, "params": {**params, "progressToken": orig_token}})
            return
        if method.endswith("/list_changed"):
            self.manifest = None
            self.manifests.drop(self.spec.name)
        for c in list(self.clients.values()):
            await self._deliver(c, msg)

    async def _deliver(self, client: Client, msg: dict) -> None:
        try:
            await client.send(msg)
        except Exception:
            pass
