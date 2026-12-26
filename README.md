# Habibi: a home hub for coding agents

A local dispatch hub for CLI coding agents (Claude Code, Codex, Cursor, opencode and others), with an MCP facade.
One job queue, isolated git worktrees, timeouts, receipts, and routing by task kind and remaining provider limits.

**Looking for the password broker?** It is [`services/login-broker/`](services/login-broker/), and it runs without the rest of the hub.
Start with [docs/LOGIN_BROKER.md](docs/LOGIN_BROKER.md) (in Russian): the problem, the solution, setup, known issues and a roadmap.

This is a cleaned edition of a private working system: no keys, no personal data, no private history. Some modules still mention
parts of that system. The table under "What does not work out of the box" lists them.

## Guides

| Topic | Page |
|---|---|
| Password broker | [docs/LOGIN_BROKER.md](docs/LOGIN_BROKER.md) |
| Swarm: agents that volunteer for work | [docs/SWARM.md](docs/SWARM.md), [docs/SWARM_KANBAN_V1.md](docs/SWARM_KANBAN_V1.md) |
| Computer Use on Windows | [docs/COMPUTER_USE.md](docs/COMPUTER_USE.md) |
| What changed | [CHANGELOG.md](CHANGELOG.md) |
| All hub tools | [HUB_TOOLS.md](services/aiye-local-executor/HUB_TOOLS.md) |

## Layout

| Path | What |
|---|---|
| `services/aiye-local-executor/` | The hub: queue, router, MCP server, dashboard, `aiye-exec` CLI, swarm |
| `services/aiye-local-executor/computer_use/` | Addressed control of windows and pages |
| `services/login-broker/` | Logs in with passwords from the OS credential store; the agent never sees them |
| `services/limits-reader/` | Reads remaining provider limits |
| `services/hub-treasurer/` | Watches the job folders for wasted tokens |
| `services/uepplan/` | Cost and quality planner behind `aiye-exec recommend` |
| `services/mcp-hub/` | Starts stdio MCP servers on demand and stops idle ones |
| `services/ecosystem-map/` | A live map of your hosts and services |
| `services/code-search/` | Search for functions across your repositories |
| `services/transcribe/`, `services/voiceover/`, `services/presentation-video/` | Speech to text, long voice-over, slides over video |
| `services/drive-fetch/`, `services/drive-upload/` | Google Drive reading and uploading |
| `services/chat-transcript/`, `services/local-model-watch/` | Transcripts from a ChatGPT export; a watch for new local models |
| `packages/llm_shell/` | `aorus_llm`: provider gates, budgets, secret lookup |

## Setup

Windows 10/11, Python 3.12+, git, and at least one agent CLI on PATH.

1. Install the packages for the parts you use: `mcp`, `pydantic`, `starlette`, `uvicorn` and `pyyaml` for the hub,
   `services/login-broker/requirements.txt` for the broker, and the list in the Computer Use guide for windows.
2. Fill in the configs in `services/aiye-local-executor/`: `projects.json` (your repositories), `host_relay.json` (other machines),
   `branch_manager_repositories.json`. For the map, edit `services/ecosystem-map/catalog.json`.
3. Put provider keys in your OS credential store, never in files. See `packages/llm_shell/README.md` for the `secret://` scheme.
4. Start the hub through `executor.py` and open the dashboard at `http://127.0.0.1:8765/`.

Paths such as `C:\Users\<user>`, `C:\AI\llm` and `D:\projects` are the original defaults. Override them for your machine.
Host names (`aorustim`, `lenovo`, `server1`, `linux-box`) and project names (`projecta` ... `projecth`) are placeholders.
Look for the `EXAMPLE HOSTS ONLY` comments in `remote_host.py` and `host_relay_hub_tools.py`.

By default a submitted job may edit code, in its own worktree. Pass `--mode audit` for read-only work.

## What does not work out of the box

| Part | Why |
|---|---|
| `executor_chat_*` search, `topic_enter.py`, `code-search` | Need Thoth, a separate private package |
| `tab_*` operations of Computer Use, web-chat agents | Need the author's browser extension |
| Avito, Ozon, Nisaba, Indago and `projectd`/`projectg` tools | Gateways to the author's own services |
| Google Drive, Tasks, transcription, voice-over | Need your own OAuth client, or a local speech model |

## Tests

```powershell
cd services/aiye-local-executor
python -m unittest discover -s . -p "test_*.py"
```

Some files use pytest; `packages/llm_shell` needs `PYTHONPATH=src`. On 2026-12-26 every test file of this edition was run in its own
process: about 3650 tests, 16 failing.

- 8 need the author's private seed data or backlogs (`test_pipeline_coverage`, `test_project_registry`, `test_surplus`, `test_job_tools`).
- 4 need the author's private chat archive (`test_session_follow`).
- 4 fail in the private original too (`test_intake`, `test_google_consent`, `test_hermetic_env`).

`test_mcp_remote_live.py` is a manual check against a running server. Run the suite in a folder that is a git repository.

## Contributing and license

Issues and pull requests are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md); contributions are accepted under [CLA.md](CLA.md).

[PolyForm Noncommercial 1.0.0](LICENSE): free for noncommercial use. Commercial use needs a separate license, see [COMMERCIAL.md](COMMERCIAL.md).

Experimental. Read `services/aiye-local-executor/README.md` and `CALLER_PROTOCOL.md` before exposing anything beyond localhost.
