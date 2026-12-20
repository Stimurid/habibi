# mcp-hub: honest status (2026-10-23)

Run: `cd services\mcp-hub && python -m pytest tests -v -s` → **22 passed in ~17 s** (Python 3.14.7, Windows 11).

## Proven by tests (toy stdio server `tests/toy_server.py`, real processes, real Job Objects, real HTTP)
| Acceptance criterion | Test | Result |
|---|---|---|
| 1. Leases/TTL on fake clock + fake processes: counter, owner death (PID + creation time), PID reuse, heartbeat, idle TTL, last lease gone ⇒ stop | `test_leases.py` (9 tests) | pass |
| 1. No leak when the dispatcher dies: hard `taskkill /F` of a process that owns a job ⇒ child **and grandchild** die; terminating one job does not touch another | `test_jobobject.py` | pass |
| 1. Shim killed hard ⇒ its server child dies | `test_shim.py::test_shim_exit_kills_its_child_even_without_goodbye` | pass |
| 2. 3 clients through the gateway ⇒ ONE server process (`starts == 1`, 1 pid in pidfile); 3×15 concurrent echo calls with colliding client ids, no mix-ups; cancel of one client's slow call: server saw exactly one cancel, others unaffected, nothing else cancelled; last client leaves ⇒ process gone; idle TTL ⇒ stopped and transparently restarted; dead owner ⇒ swept; progress with the *same* token from two clients routed correctly | `test_gateway.py` | pass |
| 3. Lazy shim: `initialize`, `tools/list`, `ping` ⇒ 0 children; first `tools/call` ⇒ 1; idle ⇒ 0; next call ⇒ started again; command/env change ⇒ cache invalidated ⇒ server started once to relearn | `test_shim.py` | pass |
| 4. Measurement | `test_measure.py -s` | see below |

Measurement output (verbatim):
```
MEASURE per-session: 21 idle sessions -> 0 server processes (spawned since baseline: 0)
MEASURE per-session: 1 active session -> 1 server process
MEASURE hub: 21 sessions, 5 calling concurrently -> 1 server process, distinct pids seen: 1
```
Security rules of the gateway (401 without/with wrong token, 403 foreign Origin/Host, 405 GET, 404 unknown server,
400/404 session rules) are tested in `test_security_token_origin_host_and_session_rules`.

## Run on the REAL servers (read-only probe, temp state dir, no network use, no tool calls)
* `python -m mcphub warm scihub` → started the real server through the hub, got `initialize` + `tools/list` (5 tools), cached the
  manifest, stopped it. `ps` afterwards: no children left.
* `python -m mcphub warm paper-search` → same, tool list returned and cached.
* **plaud: NOT run** (npx fetch / OAuth state / the owner's tokens file; not touched).
* **No real `tools/call` was made** on any of the three (would use the network).
* Not tested with real Claude Code or Codex sessions (no config was changed): that the agents accept the shim, and how Claude Code
  treats a server that answers `tools/list` from cache, is expected from the protocol but unobserved.
* Codex Streamable-HTTP-by-URL mode: not tested; Codex stdio shim path: not tested with Codex itself.

## Known limits / not done
* 21 idle sessions still cost 21 small Python shims (not 0 processes); only the heavy server stacks are gone.
* Shared mode: server notifications other than progress (logging, list_changed) are not delivered to HTTP clients (no GET stream);
  the shim in direct mode forwards them. `resources/subscribe` is not supported in shared mode.
* `tools/list` etc. are served from cache without pagination. A manifest can be stale until the next server start or `list_changed`.
* The hub is not auto-started; `shared` + hub not running ⇒ shim falls back to a lazy per-session child (`--mode auto`). Starting the
  hub is the owner's call (see MIGRATION.md; `install` is dry-run only).
* In hub mode a lease heartbeat is a 30 s `ping`; if the shim stops pinging but its agent is alive, the lease dies after 120 s and the
  next call transparently re-initializes (the 404 → transparent re-initialize path in the bridge is implemented but has NO test).
* Windows only (Job Objects); POSIX paths are stubs for development.
* Research on existing gateways is from search summaries, not trials (see ADR-0001).

## Which servers must NOT be shared
See ADR-0001: sampling/roots/elicitation users, per-client state or subscriptions, exclusive resources (browser, serial, interactive login).
Of the three, plaud stays `per-session` until its first-login/token-refresh behaviour is checked; scihub and paper-search are `shared`-eligible.
