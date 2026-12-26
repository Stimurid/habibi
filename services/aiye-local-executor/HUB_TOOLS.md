# Справка по инструментам Хабиби Хаба (генерируется)

Не править руками: `python scripts/hub_tools_reference.py` пересобирает файл из `services/aiye-local-executor/mcp_server.py`.
Proteus: `world resolve "справка хаба"` (entity.reference.hub_tools). Протокол вызывающего: `CALLER_PROTOCOL.md`.

## Как вызывать
- Из ChatGPT: два инструмента фасада, `hub_catalog` (список) и `hub_call`/`hub_read` с `operation=<имя ниже>`.
- Из OpenClaw/Гестии и локальных агентов: MCP-сервер `aiye-executor`, имена как ниже.
- Из терминала: `aiye-exec <команда>` (`aiye-exec --help`).
- Живой список у любого клиента: `hub_catalog` или список инструментов MCP-сервера. Если нужного действия нет в этой справке — сначала посмотри живой список.

## Жёсткие правила
- **CI только на своих раннерах на Mint через хаб.** GitHub-hosted раннеры не используются (не оплачены). В workflow `runs-on: [self-hosted, linux, aorus-ci]`; перед заказом, который запускает CI, вызови `executor_ci_runner_ensure(repo="owner/name")` — хаб сам поднимет или создаст раннер `mint-<repo>`. Python на Mint ставить через uv, не `actions/setup-python`.
- Делегирование CLI-агентам — только через хаб (`executor_submit` / `aiye-exec submit`), не прямым вызовом CLI.
- **Задачи человеку (владелец Owner) → `executor_google_tasks_write` (action=ensure/edit/complete, список `Арена`, стабильный `key` в notes).** Отдельный Google Tasks путь с собственным OAuth по дизайну (см. `GOOGLE_TASKS.md`). Не плодить параллельные «task-to-human» инструменты — одна точка.
- **Задачи агентам (Agentum, Hestia, …) → `executor_task_to_agent`.** Открывает gh issue в репе актора (если есть) и пишет Proteus-claim в его сущность с темой `proposed-task-<slug>-<date>`. Для акторов без публичной репы — только claim.


Всего инструментов: 179.


## Задачи агентам (submit, статус, отчёт)

- `executor_cancel` — Request cancellation; a running job's process tree is killed by the supervisor.
- `executor_list` — List jobs (newest last). active_only keeps QUEUED and RUNNING.
- `executor_models` — Which providers (agent=) and models the hub can run, their cheap/standard/premium rungs, who is available right now, and
- `executor_order` — ONE call for a whole chain - and the right size for most real work: give a GOAL (a whole feature/module/refactor), not a crumb; trust the agent.
- `executor_order_deliver` — Push and fast-forward one fully tested and independently reviewed Hub order, then clean its work branch.
- `executor_order_prepare_pr` — Validate a draft PR plan from a completed protected-project order. Does not push or create a PR.
- `executor_order_status` — State of every step of an order and an overall verdict (RUNNING / AUTHOR_FAILED / TESTS_FAILED / REVIEW_NOT_DONE /
- `executor_plan` — GOAL -> plan. request = {goal (REQUIRED), references[] (strings are pointers the executors CANNOT read unless inside `repo`; to hand over
- `executor_plan_accept` — The owner's ONE decision on a PROPOSED plan: its moves become hub jobs (workers on cheap rungs, the final reviewer on a stronger
- `executor_plan_status` — State of a plan; once the planner has finished it is parsed and forecast (PROPOSED) or rejected with reasons (PLAN_INVALID).
- `executor_rate` — Record whether a finished job's result was good: verdict = accepted | rework | rejected.
- `executor_recommend_action` — READ-ONLY. Call BEFORE submitting work or asking the user to do something by hand: compares the ways to get
- `executor_report` — READ FIRST when a job finished: human-readable report (what was produced: files, diffstat, commits, committed or
- `executor_report_bug` — Report a BUG of the hub itself (a hang, a wrong or lost result, a broken rule, an awkward panel): one call, one report.
- `executor_report_rdc` — Report the Remote Desktop Commander (RDC) monthly call counter to the hub's panel. Call it after you read the remote status tool
- `executor_route` — Preview which CLI agent and model agent=auto would pick. Submits nothing.
- `executor_stats` — Outcomes per (agent, model, role): clean-completion rate, empty/out-of-turns/limit rates,
- `executor_submit` — Queue a bounded job for a coding-agent CLI.

## CI на своих раннерах (Mint)

- `executor_ci_runner_ensure` — Make sure a self-hosted runner for owner/name is up BEFORE ordering CI work (workflow: runs-on: [self-hosted, linux, aorus-ci]).
- `executor_ci_runner_missing` — Read-only: repositories with workflows and no self-hosted runner (candidates; creating one needs the owner's word).
- `executor_ci_runner_status` — Read-only: CI runners on the iMac-Linux (state, memory, busy, limits); with repo=owner/name also its GitHub runner and queued runs.
- `executor_ci_runner_stop` — Stop the runner service of owner/name to free memory (refused while a job runs; the runner stays registered).
- `executor_ci_runner_sweep` — Wake runners whose repo has queued runs and stop runners idle for 15 minutes (never a busy one). dry_run=true (default) only reports.

## Команды и процессы на хостах (AORUS, Mint, ...)

- `executor_host_exec` — Run ANY command on a host (Desktop Commander parity, no allowlist): PowerShell on Windows hosts (aorustim, lenovo),
- `executor_host_exec_recent` — Recover the result of an executor_host_exec whose reply you lost (chat error such as 'Code Mode continuation is no
- `executor_host_fetch` — Binary-safe read of ANY file on a host (docx, pdf, zip, images): returns base64 of bytes [offset, offset+max_bytes),
- `executor_host_find` — Search filenames on a host without shell access. Read-only and bounded to configured readable roots.
- `executor_host_list` — Hosts reachable through the hub (aorustim, lenovo, server1, linux-box): OS, readable roots, named commands.
- `executor_host_read` — Read one file (first max_bytes, <=200000) on a host. Only under that host's allowed roots (see executor_host_list);
- `executor_host_run` — Run one NAMED command from the host's allowlist (executor_host_list shows names). No arguments, no free text.
- `executor_host_status` — Fixed status of one host: hostname, uptime/boot time, free disk (and memory on Linux).
- `executor_proc_extend` — Push the lifetime deadline of a running process by add_s (<=21600); total life is capped at 24 h.
- `executor_proc_list` — Processes started with executor_proc_start: host, state (running|exited|lost), age, expires_in_s, exit, output size.
- `executor_proc_read` — Output of a process from byte offset `since` (stdout+stderr merged): output, next_offset (pass it as the next `since`),
- `executor_proc_send` — Write text (plus a newline unless newline=false) to the stdin of a process started with interactive=true. The text
- `executor_proc_start` — Start a command on a host and return at once with proc_id (use instead of executor_host_exec when it may run longer
- `executor_proc_stop` — Stop a process: stdin is closed, 5 s grace, then the whole process tree is killed. Returns the final state.

## Багрепорты

- `executor_bug_status` — State of one bug report: {id, status (open | taken | resolved | wont_fix), viewer_url, doctor_review?}. Read-only.

## Прочее

- `executor_antigravity_list` — List Antigravity conversations (IDE and agy CLI), newest first: address antigravity:<id>, title, workspace, steps.
- `executor_antigravity_send` — Write into an EXISTING Antigravity conversation (IDE or agy CLI), address `antigravity:<conversationId>` (list them
- `executor_projectd_runtime_artifacts` — Read stored intermediate editorial forms (P1) from the PROJECTD runtime (GET /v1/artifacts). Pass op_id to read stages
- `executor_projectd_runtime_forms` — Run a typed PROJECTD /v1/forms contract operation (thesaurus, lifecycle, patchset, readback, criterion, function, compete, build, audit).
- `executor_projectd_runtime_metrics` — Read p50/p95 latency and token/cost accounting per accepted edit (P5) from the PROJECTD runtime (GET /v1/metrics).
- `executor_projectd_runtime_result` — Result of executor_projectd_runtime_run(op_id): status RUNNING, or the final typed result (DONE with text/receipt/envelope/document, or FAILED
- `executor_projectd_runtime_run` — Run ONE editorial pass of the PROJECTD runtime over a manuscript, WITHOUT waiting: returns op_id at once; read executor_projectd_runtime_result(op_id).
- `executor_projectd_runtime_status` — Read-only state of the PROJECTD editorial RUNTIME (the one Projectd Dock calls through its native host, op gateway-ask; Dock is only a client):
- `executor_avito_chats`
- `executor_avito_message_prepare`
- `executor_avito_message_recent`
- `executor_avito_message_send`
- `executor_avito_message_status`
- `executor_avito_messages`
- `executor_avito_open_conversation`
- `executor_avito_order_status` — Read status and evidence for a previously submitted Avito Hub request.
- `executor_avito_search` — Search current Avito ads using authenticated AORUS Chrome, record a Hub order and return listings.
- `executor_avito_watch` — Check Avito for newly seen ads, record a Hub order, return unseen listings only.
- `executor_backlog_add` — REGISTER a task in a project's backlog. Nothing is executed: this is NOT an order (use executor_order for work).
- `executor_backlog_get` — Read one registered task: its backlog entry (section), status (open | done | dropped), whether it is committed, and its spec file(s). Read-only.
- `executor_backlog_locate` — Where a project's canonical backlog lives: project (name or alias from executor_projects) -> repo, backlog file, folder for detailed
- `executor_backlog_search` — Find tasks in a project's backlog and spec folder by words (use it before executor_backlog_add to spot duplicates). Read-only.
- `executor_backlog_update` — Change a registered task: spec_md replaces its spec text, append_note adds a dated section to the spec, status open | done | dropped
- `executor_branch_allocate` — Preview or allocate all repo leases and exact work/<WORK_ID> branches. Dry-run by default.
- `executor_branch_archive` — Create a hashed bundle/dirty-state archive and prove a fresh restore.
- `executor_branch_audit` — Verify the tamper-evident Branch Manager event hash chain.
- `executor_branch_close` — Preview or delete a branch/worktree only after proof. Dry-run by default.
- `executor_branch_exception_decide` — Approve or deny a pending exception from a non-agent Hub surface.
- `executor_branch_exception_request` — Ask the owner for a narrow, expiring branch-policy exception. A request grants nothing.
- `executor_branch_exception_status` — Read one exception request or the latest requests by an agent identity.
- `executor_branch_lease_check` — Revalidate GitHub files/head/branch/scope and publish branch-manager/lease.
- `executor_branch_merge` — Merge only a fully checked PR with explicit owner identity and reason.
- `executor_branch_open_pr` — Open one canonical-repository draft PR from work/<WORK_ID> to main.
- `executor_branch_policy_inventory` — Branch-policy coverage for every Hub-registered Git checkout.
- `executor_branch_preserve_repository` — Preview or create a verified all-refs bundle and hashed dirty-state archive. Never deletes or merges.
- `executor_branch_reconcile` — Report drift; apply only places uncertain leases on hold and never deletes.
- `executor_branch_renew` — Renew an active lease; expiry never causes automatic deletion.
- `executor_branch_repository_inventory` — Read refs, worktrees, dirty state, stashes, reflogs and unique commit counts for one managed repository.
- `executor_branch_request` — Create or queue a durable Work Order for the managed repositories.
- `executor_branch_restore` — Preview or restore a verified archive to a new local path. Dry-run by default.
- `executor_branch_review_status` — Read approvals and exact required checks, persisting the evidence receipt.
- `executor_branch_status` — Read Work Orders, leases and free global/repository slots.
- `executor_branch_submit` — Validate a lease-bound patch, then let Branch Manager commit and push it.
- `executor_branch_sync` — Read back an agent's ordinary Git push, validate scope and persist the actual remote HEAD.
- `executor_chat_browser_status` — State of one open browser chat, including generating/run state; separate from CLI jobs and Uzda session status.
- `executor_chat_follow` — Plan following: when ALL hub jobs of a ChatGPT chat are finished, the hub writes into that chat ONCE (results +
- `executor_chat_get` — Read a window of messages of one chat found by executor_chat_search: chat_id (+source if the id is ambiguous),
- `executor_chat_read` — Read a browser chat by its ordinary link or provider-qualified address (chatgpt:<UUID>, gemini:<id>): last `turns` messages
- `executor_chat_resume` — Один вызов для восстановления контекста после обрыва (You stopped): то, что хаб помнит об этом чате за один round-trip,
- `executor_chat_search` — Search past chats, mode=hybrid (default: exact full-text + meaning, fused) | exact (FTS only; if no fragment has all the words it
- `executor_chat_send` — Send a message into an OPEN browser chat and PRESS SEND: ChatGPT link/chatgpt:<UUID>,
- `executor_chat_status` — Freshness and size of the chat-memory index: per-source chat/fragment counts, last successful update, `stale` flag.
- `executor_chat_stop` — Stop generation in this exact open browser chat. Does not stop unrelated tabs or CLI jobs.
- `executor_code_get` — Source text of a hit of executor_code_search, read from git, with `context` extra lines on both sides.
- `executor_code_search` — Find existing code in ANY of the owner's repositories by meaning or name, before writing it again. Query: a plain
- `executor_code_status` — Size and freshness of the code index: repositories, files, fragments, commits, vectors still pending, last scan.
- `executor_codex_mosaic_groups` — Read owner-reviewed Mosaic semantic folders; cannot write or merge groups.
- `executor_codex_mosaic_projects` — Read native Codex projects and optional history roots without moving folders.
- `executor_codex_mosaic_sessions` — Read-only search of Codex threads across local accounts, no raw conversation text.
- `executor_codex_mosaic_status` — Read-only inventory of AORUS Codex local sessions, projects, and account classes.
- `executor_codex_mosaic_thread` — Read one Codex thread's local metadata and source app link, never change ownership.
- `executor_computer_use` — AORUS. Default auto selects API, HYDRA DOM, Chromium, UIA or isolated visual by target.
- `executor_computer_use_health` — Read the live computer-use adapter status and its current scope.
- `executor_doc_append` — APPEND Markdown (or text) at the end of a Google Doc (file = id or link), in chunks, with headings / bold / links / bullets. A write that failed
- `executor_doc_comment` — Comments in a Google Doc (Docs API, available since 2026-09-30). file = doc id or link. op: 'add' (anchored on `quote`, the n-th `occurrence`,
- `executor_doc_create` — CREATE a new Google Doc from Markdown (or html / text) through the hub's own Google access, not the chat's Drive connector. Headings, lists, tables,
- `executor_doc_info` — Read-only metadata of a Google Doc or any Drive file (file = id or link): id, name, mimeType, `parents` (folder ids and names), owners,
- `executor_doc_insert` — INSERT formatted Markdown/text before or after an exact quote in any Google Doc tab. The quote must be unique (or select occurrence),
- `executor_doc_move` — MOVE a Google Doc (file = id or link) into a Drive folder (folder = id or link). Only the parent changes: no copy, no sharing change, no trash,
- `executor_doc_patch_text` — Atomically apply exact non-cascading text replacements in one Google Doc tab. Each item is {find, replace,
- `executor_doc_replace` — REPLACE the whole body of an existing Google Doc (file = id or link) with Markdown (or html / text). Same id and link; the old text stays in the Docs
- `executor_doc_review_batch` — Apply a whole Google Docs editorial pass in ONE Hub call, avoiding a new ChatGPT write gate for every suggestion.
- `executor_doc_review_batch_status` — Read the durable receipt of executor_doc_review_batch by idempotency_key. Never repeats or changes the document.
- `executor_doc_review_projection` — Read one Google Docs tab as if all open suggestions were accepted or rejected, without changing them.
- `executor_doc_review_state` — Read current Google Docs review state through the Hub's own Google authorization.
- `executor_doc_suggest` — A suggestion (tracked change) in a Google Doc: the text does not change until a person accepts it. mode 'replace' (quote -> replacement),
- `executor_download_list` — List recent bounded downloads and their live state. Read-only; limit 1..100.
- `executor_download_start` — Start OR resume one large public HTTPS download without shell commands. The same call is idempotent and never
- `executor_download_status` — Read live progress, remaining bytes, integrity result and any error for one executor_download_start call.
- `executor_evolution_case` — READ-ONLY: one sanitized evolution case and its phase history.
- `executor_evolution_cases` — READ-ONLY: show case identifiers and phases from the Hub's own durable evolution loop.
- `executor_file_edit` — Change a text file on AORUS by exact replacements - the way to edit source from a chat (not a whole file inside
- `executor_google_tasks` — Google Tasks: lists, list (including completed), get by stable HYDRA key in notes. No consent UI.
- `executor_google_tasks_write` — Personal Tasks: ensure by stable key, edit or complete with current etag. Due YYYY-MM-DD. Read back.
- `executor_gphotos` — Route owner-authorized Google Photos searches and approved exports through GATI's local,
- `executor_mcp_call` — Run one allowed tool of one AORUS MCP server, e.g. server="drive-fetch", tool="drive_fetch_body", arguments={...}. See executor_mcp_tools for parameters.
- `executor_mcp_servers` — Which AORUS MCP servers and tools are reachable through executor_mcp_call (fixed allow-list).
- `executor_mcp_tools` — Parameters (JSON schema) of the allowed tools of one server from executor_mcp_servers.
- `executor_owned_window_uia_action` — Execute real UIA InvokePattern and ValuePattern against a fresh disposable owned WPF HWND.
- `executor_owned_window_uia_probe` — Read UIA only from a fresh disposable owned WinForms HWND.
- `executor_owner_queue` — What the hub is waiting on a PERSON for right now (logins, captchas of the web chats, hub alerts): the queue the Windows widget «Нужен человек» shows
- `executor_ozon_cart` — Read the Ozon cart: every item with its title, price, quantity and tick.
- `executor_ozon_cart_set` — Set how many of a product sit in the Ozon cart (quantity 0 removes it).
- `executor_ozon_product` — Read one Ozon product card by SKU: title, prices, variants, stock.
- `executor_ozon_search` — Search the Ozon storefront and get product tiles (sku, title, price, link).
- `executor_ozon_status` — Read the Ozon session state: whether it still acts as the account and what the
- `executor_procedure` — Run one procedure by name. No language model is started. Runs at once, no owner step: a committed
- `executor_procedures` — Catalog of registered procedures (read-only): id, title, project, allowed params, test bounds, acceptance
- `executor_project_forecast` — READ-ONLY: how long until a project is done. remaining = open backlog items (or backlog = a .md file under C:\projects whose numbered items not marked DONE are
- `executor_projects` — The hub's registry of projects: name, aliases and the ONE canonical checkout of each. Read-only.
- `executor_related_passages` — Find up to ten semantically close passages in documents of other work lines.
- `executor_repo_status` — Git state of up to 8 local repositories in ONE call, with no command text to compose: for each absolute path
- `executor_stage` — Send LONG text in small pieces. Chats lose their tool session on big calls, so no hub_call should carry more than
- `executor_status` — Status, receipt (when finished) and the tail of stdout/stderr for one job.
- `executor_stream_health` — Live-transcription engine state: WhisperLive server up/down, free VRAM, active sessions, microphone names for mic: sources.
- `executor_stream_list` — Recent live transcription sessions (newest last) and which are active.
- `executor_stream_read` — New committed segments after cursor (pass back next_cursor), the current unfinished line in `partial`, status; finished=true when the session is over.
- `executor_stream_server_stop` — Stop the WhisperLive server to free GPU memory; refuses while sessions are active unless force.
- `executor_stream_start` — Start a live transcription session on the local GPU and return at once with session_id.
- `executor_stream_stop` — End a live session cleanly (the tail is flushed within seconds; keep reading until finished=true).
- `executor_swarm_exchange` — External/runtime work. publish(route=executor_...,brief,acceptance,readers=2-8 names) returns swarm_id.
- `executor_swarm_status` — Read a shared card and descendants by sw-ID, hub:jx-ID, projectd:op_id, delivery:ID or web:order_id.
- `executor_tabs_get` — Is this chat open now and where: address 'chatgpt:<conversationId>' from executor_tabs_list.
- `executor_tabs_list` — Chats open right now in the owner's browsers, with where each is open. Each chat: address
- `executor_task_to_agent` — Post a task to a Proteus actor: open a gh issue in its repo (if any) and write a Proteus claim that
- `executor_topic_enter` — Enter a topic in mode auto|narrow|registry. Narrow resumes one work line with chat tails and current
- `executor_transcribe` — Queue a local Whisper organ job. No language model is started.
- `executor_transcribe_health` — Whisper service + free VRAM check. Call before executor_transcribe_start; if ok=false do not start.
- `executor_transcribe_list` — Recent transcription jobs (newest last).
- `executor_transcribe_start` — Start the job in the background and return at once (one heavy run at a time). Follow with executor_transcribe_status, not faster than every 30 s.
- `executor_transcribe_status` — Job state (created/fetching/extracting/transcribing/qa/done/failed), QA and errors; transcript_chars once the text exists.
- `executor_transcribe_submit` — Create a transcription job (does not run it). source: drive:ID[.ext] | yadisk:/path | yadisk:https://disk.yandex.ru/d/... | url:https://... | youtube:URL.
- `executor_transcribe_text` — Transcript text in chunks (offset/limit in characters, max 60000); follow next_offset until it is null.
- `executor_projectg` — Projectg / Тримурти + SciGit publishing research on Mint. Owner only.
- `executor_upload_local_source` — Upload a file that lies on this host (AORUS) into a Google Drive folder, WITHOUT waiting: returns op_id at once, read the
- `executor_upload_local_source_status` — Result of executor_upload_local_source(op_id): RUNNING, or the typed final result with the Drive file_id and read-back checksums.
- `executor_uzda_result` — Result of an executor_chat_read / executor_uzda_* call that returned status PENDING (the browser was slow).
- `executor_uzda_start` — Start HYDRA «Узда» on open chats given by their links. mode='zero': exactly two workers talk to each other
- `executor_uzda_status` — State of the «Узда» session started from the hub (the last one if session_id is empty): state, turns used/left, participants.
- `executor_uzda_stop` — STOP the «Узда» session (the last one started from the hub if session_id is empty); also stops a reply in progress.
- `executor_watch` — READ-ONLY. The hub's own control summary, collected by the hub every 20 minutes (stuck/queued/failed/empty jobs,
- `executor_web_order_create` — Create a ChatGPT pull-model web order in DRAFT. `ticket` is mandatory.
- `executor_web_order_get` — Return an order and brief; by default the first READY read marks it DELIVERED.
- `executor_web_order_ingest` — Hub-side fallback: ingest a Drive-synced RESULT.json when ChatGPT cannot call a write tool.
- `executor_web_order_list` — List web orders, optionally filtered by an exact status name.
- `executor_web_order_progress` — Heartbeat a delivered order and preserve self-reported calibration data.
- `executor_web_order_ready` — Move a web order from DRAFT to READY so a ChatGPT chat may pull it.
- `executor_web_order_send` — Send a READY web order to ONE open chat (its link https://chatgpt.com/c/<id> or 'chatgpt:<id>'): HYDRA types
- `executor_web_order_send_status` — Raw status of a queued browser command (PENDING / DONE / FAILED / EXPIRED, outcome = reason).
- `executor_web_order_submit` — Submit ChatGPT's result evidence. Test names are claims until `web-order verify`.
- `executor_web_order_verify` — Verify a submitted web order. Diff orders use an isolated worktree; docs require a human.
