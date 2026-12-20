# Habibi — home MCP hub (export)

A local dispatch hub for CLI coding agents (Claude Code, Codex, Cursor, opencode and others), with an MCP facade.
One job queue, read-only audit by default, isolated git worktrees, timeouts, receipts, and routing by task kind and remaining provider limits.

This is a cleaned export: no keys, no personal data, no history. It was extracted from a private working system,
so some modules still mention features of that system (Avito/Ozon gateways, Nisaba archive control, Indago jobs).
They are inert unless you configure them.

## Layout

| Path | What |
|---|---|
| `services/aiye-local-executor/` | The hub: queue, router, MCP server (`mcp_server.py`), dashboard, `aiye-exec` CLI |
| `services/limits-reader/` | Reads remaining provider limits |
| `services/login-broker/` | Logs in to services using credentials from the OS credential store |
| `services/uepplan/` | Cost/quality planner used by `aiye-exec recommend` |
| `services/mcp-hub/` | MCP aggregation |
| `packages/llm_shell/` | `aorus_llm`: provider gates, budgets, secret lookup |

## Requirements

Windows 10/11 (the original target), Python 3.12+, git, and at least one agent CLI on PATH.

## Setup

1. Copy the example configs and fill them in (they ship empty):
   `projects.json` (your repos), `host_relay.json` (other machines), `dir_guard.json`, `branch_manager_repositories.json`.
2. Put provider keys in your OS credential store, never in files. See `packages/llm_shell/README.md` for the `secret://` scheme.
3. Run the tests: `cd services/aiye-local-executor && python -m unittest discover -s . -p "test_*.py"`.
4. Start the hub through `executor.py` and open the dashboard on `http://127.0.0.1:8765/`.

Paths such as `C:\Users\<user>` and `C:\AI\llm` in code and docs are the original defaults; override them for your machine.

## Your hosts, projects and paths

Host names in the code and docs (orustim, lenovo, server1, linux-box) and project names (project-a ... project-f) are placeholders from the original author's setup.
Add your own machines in host_relay.json / <runtime-root>/hosts.json and your repos in projects.json; see the EXAMPLE HOSTS ONLY comments in emote_host.py and host_relay_hub_tools.py.

## Contributing

Issues and pull requests are welcome, see CONTRIBUTING.md.

## License

[PolyForm Noncommercial 1.0.0](LICENSE): free for noncommercial use; commercial use needs a separate license, see [COMMERCIAL.md](COMMERCIAL.md). Contributions are accepted under [CLA.md](CLA.md).

## Test status

python -m unittest discover -s . -p "test_*.py" in services/aiye-local-executor: 2632 tests, 22 fail, 2 skipped. Details:

- 8 fail in the original private repo too (process-exit/race tests, hermetic-env check, one prompt-length test, 	est_drive_tools needs the separate Drive service).
- 8 in 	est_hub_plan_loop expect the checkout to live in a folder named orus-ecosystem-live.
- 6 (	est_job_tools, 	est_pipeline_coverage, 	est_project_registry, 	est_surplus) rely on the author's private seed data (project registry, .aiye/pipeline.json, backlogs) that is not part of this export.

packages/llm_shell: run with PYTHONPATH=src python -m pytest; 194 pass, 2 fail (also failing in the original).

Fixing these so they are self-contained is a good first contribution.

## Status

Experimental. Read `services/aiye-local-executor/README.md` and `CALLER_PROTOCOL.md` before exposing anything beyond localhost.

