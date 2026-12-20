# mcp-hub

Lifecycle manager for stdio MCP servers on this machine: lazy start, idle stop, leases with PID+creation-time owner
tracking, Job Object tree-kill, optional shared single child behind a localhost Streamable HTTP gateway. Stdlib-only Python.

* Why / design / what is safe to share: [docs/ADR-0001-mcp-lifecycle.md](docs/ADR-0001-mcp-lifecycle.md)
* What is proven and what is not: [docs/STATUS.md](docs/STATUS.md)
* Owner steps (nothing executed yet): [docs/MIGRATION.md](docs/MIGRATION.md)

```
python -m mcphub.shim <name>        # what the agent launches (lazy; hub if available)
python -m mcphub serve              # shared-mode hub on 127.0.0.1 (token in %LOCALAPPDATA%\mcp-hub\hub.json)
python -m mcphub warm <name>        # build the manifest cache once
python -m mcphub ps | clean         # our own children only; clean is dry-run unless --apply
python -m mcphub install|uninstall  # dry-run unless --apply (Scheduled Task; needs owner permission)
python -m pytest tests -v -s        # 22 tests
```
Config: `%LOCALAPPDATA%\mcp-hub\servers.json` (override dir with `MCP_HUB_HOME`), example in `servers.example.json`.
`mode: shared` is accepted only with `stateless: true`.
