# ADR-0001: lifecycle of stdio MCP servers (mcp-hub)

Date: 2026-10-23 · Status: accepted · Owner decision needed only for install (see MIGRATION.md)

## Problem
Claude Code starts a separate copy of every user stdio MCP server per session and keeps it while the session is open.
21 sessions × ~9 processes (plaud via npx, scihub, paper-search) ≈ 190 live descendants of claude.exe. They are not
orphans, so "kill orphans" does not help; the fix has to be a lifecycle, not a cleanup.

## Decision: write our own (small, stdlib-only Python), do not adopt a gateway
Requirements that no candidate was found to meet *together*, on Windows, without Docker: (1) lease table keyed by
agent PID **and creation time**; (2) Job Object tree-kill that also fires when the manager itself dies; (3) one shared
child for several clients with id/progress/cancel remapping; (4) lazy start from a cached manifest so idle sessions
cost zero server processes.

| Candidate | What it does | Why not |
|---|---|---|
| supergateway (Node) | stdio ⇄ SSE/Streamable HTTP bridge; has a `--stateful` mode and session timeout | a bridge, no leases/owner liveness, no Job Object, no manifest cache, no lazy start |
| mcp-proxy (punkpeye TS, sparfenyuk Py) | same family; stateless mode = new server instance per request | per-request/per-session children, i.e. the opposite of sharing |
| hyper-mcp-proxy-style | one child per `Mcp-Session-Id`, idle kill 5 min | per-session children, no multiplexing |
| mcp-remote | adapts a *remote* HTTP server to a stdio client | wrong direction, useful only as a shim analogue |
| lazy-mcp / "lazy gateway" proxies | expose a few meta-tools and start servers on demand | changes the tool surface the agent sees (breaks plaud-* skills that call tools by name); Windows not confirmed |
| docker mcp gateway, mcpware | container-based | Docker runtime is forbidden on this machine |
| MetaMCP, mcp-router | multi-server managers | **not investigated beyond name**; both are app/Docker-oriented; not evaluated |

**Honesty note:** the assessment of the above comes from web-search summaries and READMEs, **not** from installing or
reading the source of each tool. Conclusion "none fits" is a judgement, not a measured fact. The code we need is ~1k lines
because the hard parts (Job Object, creation-time identity) are Windows-specific and no candidate targets them.

## Architecture
```
agent (claude/codex) ──stdio──> mcp-hub-shim <name> ──┬─ direct: lazy ServerRuntime, own child  (per-session servers)
                                                       └─ hub:    HTTP POST ─> mcp-hub (127.0.0.1) ─> ONE child (shared servers)
```
* **Manifest cache** (`manifests/<name>.json`): `initialize` result + tools/prompts/resources lists, keyed by sha256 of
  command, args, env, cwd and mtime+size of the executable/script args. Key changes ⇒ cache miss ⇒ server is started
  once to relearn. A restarted child whose serverInfo/capabilities differ also refreshes it; `*/list_changed` drops it.
* **Lazy**: `initialize`, `ping`, `tools/list`, `prompts/list`, `resources/list` are answered from the cache. The child
  starts on the first forwarded request (`tools/call`, `resources/read`, …) and stops after `idle_ttl` with nothing in flight.
* **Leases** (hub): one lease per gateway session; owner = agent process (shim walks its ancestors to claude/codex.exe, so a
  venv launcher or cmd.exe in between is harmless). Lease dies if owner PID is gone, **PID reused (creation time differs)**,
  or heartbeat is older than 120 s (owned) / 900 s (ownerless, e.g. a native HTTP client). Last lease gone ⇒ child stopped.
  Idle is measured from the last *call*, not from heartbeats.
* **Job Object**: each child is created `CREATE_SUSPENDED`, assigned to its own job with `KILL_ON_JOB_CLOSE`, then resumed
  (no window in which a grandchild can escape). Stop = close stdin, 2 s grace, `TerminateJobObject` (whole tree, e.g. node
  behind npx). If the hub/shim dies hard, the handle closes and Windows kills the tree.
* **Safety**: the hub only touches processes it created. `clean` reads our own child registry, is dry-run by default, and
  kills a PID only if its creation time still matches the record and its recorder is gone.
* **Gateway**: `127.0.0.1` only, `Authorization: Bearer <token from hub.json>`, Host and Origin must be loopback
  (DNS-rebinding rule from the spec), POST only (GET → 405, DELETE ends session), JSON or SSE reply.

## Is multiplexing several clients over one stdio child safe? (MCP 2025-06-18)
Safe **for tool-style stateless servers** because:
* stdio carries one logical session, but the *hub* is that session: it does the one `initialize` handshake with the child
  and gives each client its own `initialize` result from cache, honouring the version the client asked for.
* Request ids are only unique per sender ⇒ remapped to a hub-wide counter; replies mapped back.
* `notifications/cancelled` carries the sender's `requestId` ⇒ translated to the upstream id; a cancelled request gets no
  response by spec, so the gateway ends that HTTP exchange. A client leaving cancels its in-flight requests upstream.
* `progressToken` is chosen per client (two clients may both use `"tok"`) ⇒ replaced by a unique token, restored on the
  way back; progress is routed only to the owning request (SSE).
* Streamable HTTP: disconnect ≠ cancel (spec), and each server message goes to one stream only — hub never broadcasts a response.

**Not safe (such servers must stay `per-session`):**
1. servers that use server→client requests (sampling, roots, elicitation): there is no single client to ask; hub answers `-32601`;
2. servers with conversation/session state, per-client subscriptions (`resources/subscribe`), per-client log level
   (`logging/setLevel` is answered locally and has no effect), or a working state derived from client `roots`;
3. servers that drive an exclusive resource (browser/automation sessions, a serial port, an interactive login);
4. servers whose `*/list_changed` or log notifications matter to the user: in the gateway they are dropped (no GET stream),
   only the shim in direct mode forwards them.

`stateless: true` in `servers.json` is the owner's assertion; config refuses `mode: shared` without it.

## Classification of the three servers (source reading, 2026-10-23)
| server | stateless? | evidence | mode |
|---|---|---|---|
| scihub | yes | FastMCP, 5 `@mcp.tool()` functions, no `Context`, no module state | shared |
| paper-search 0.1.4 | yes | FastMCP, tools only, no `Context`/progress; downloads write files to a caller-given path (side effect, not session state) | shared |
| plaud 0.3.14 | yes at protocol level (McpServer + `registerTool`, no sampling/roots/progress); **auth state is a file** `tokens-mcp.json` that every copy refreshes | one process refreshing tokens is *safer* than 21 racing copies, but first login/refresh behaviour is unverified | `per-session` (lazy) until validated |

## Codex
Codex starts MCP servers over stdio too, so the same `mcp-hub-shim` command works there (`[mcp_servers.x] command/args`).
Codex also supports Streamable HTTP servers by URL + bearer token in newer versions; that was **not tested** here. A native
HTTP client has no owner PID headers, so its lease is ownerless (900 s TTL, re-initialize on 404 as the spec requires).

## Consequences
* Cost per idle session is one small Python shim (~tens of MB), not a Node/Python server stack. 21 idle sessions = 21 shims, 0 servers.
* The hub is optional: without it a `shared` server falls back to a lazy per-session child (`--mode auto`).
* Nothing persistent is installed; `install`/`uninstall` are dry-run unless `--apply`.
