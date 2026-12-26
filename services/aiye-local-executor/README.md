# AIYE LOCAL EXECUTOR v0.1 вЂ” AORUSTIM temporary control port

Status: local execution support, not HESTIA ownership, not Projectg production.
Source: C:\projects\aorus-ecosystem\services\aiye-local-executor\executor.py
Runtime: C:\AI\llm\aiye-executor\ (separate from source)
Desktop Commander device: Aorustim / 0192792d-a4ec-48f4-a4c3-eba7d3ba8bd4.

## Intent
ChatGPT/Aiye can submit bounded local work directly to subscription-backed
CLI agents. User need not copy prompts into GUIs. Hestia/OpenClaw may later
take over coordination using the same port. No HTTP listener.

## Organ jobs (HUB-ORGAN-JOBS-001)
A job `kind: organ` runs a local tool, not an LLM. First organ: transcription.
`aiye-exec transcribe <source> [--language ru] [--deliver-inbox] --ticket KEY`,
MCP `executor_transcribe`, or `submit --organ transcribe`. The organ itself is
`services/transcribe/transcribe.py` (README there); runtime data stays in `C:\AI\transcribe`. `plaud:<id>` reuses
`services/plaud-watch` download and inbox delivery. Health must be OK before
the scheduler starts the job; `SUCCEEDED` only when `transcript.txt` is larger
than 500 bytes. Audio to text never goes to a coding agent. Kill switches:
`AIYE_ORGAN_JOBS`, `AIYE_ORGAN_ROUTE=enforce|advice|off`, `AIYE_EXPECTED_OUTPUTS`.
Missing or broken health-check code fails before launch with a receipt and diagnosis.
Temporary health holds are retried once a minute, keep their original wait timestamp across restarts,
warn after 15 minutes and fail after one hour. Execution time limits are separate.
Cancellation is handled before health, dependencies or deferred launch. An explicit requeue after repair starts a new wait.

## Local Qwen4 capacity
The resident llama.cpp server uses one model and two 65536-token slots (`-c 131072 -np 2`), measured and enabled by the owner on 2026-12-16.
`local_llm.PARALLEL` is the common default for the server, Hub local cap and OpenClaw gateway. `AIYE_LOCAL_LLM_PARALLEL` can override it;
keep any runtime `slots.json` override and OpenClaw model `contextWindow` consistent. Hub OpenCode tasks get the calculated per-slot context.
The gateway (`qwen4_gateway.py`, 127.0.0.1:8793) queues a request in one FIFO for up to 120 s (`AIYE_QWEN4_GATEWAY_QUEUE_WAIT`, per request
header `X-Qwen4-Queue-Wait` 0..600; start + queue stay under 240 s, below OpenClaw's 300 s first-event timeout for a local provider).
Only the queue head is admitted, after one `/slots` probe, and the take is one step with the check. Refusals are machine readable:
`reason` = `maintenance` (503) | `slots_unknown` (503, `/slots` unreadable is never taken for free) | `slots_busy` | `gateway_full` |
`queue_full` (429), with `retry_after_s`, `retry_at`, `waited_s`, `queue_position`, `request_id` and Retry-After. Direct clients of :8089
(Hub local jobs, Chiron) occupy slots too and are counted through `/slots`; they do not queue. A client that disconnects while queued leaves
the queue; one that disconnects during generation closes the upstream connection so llama-server frees the slot. `gateway.log` has one
line per border with `rid=` (queued / admitted / upstream sent / done / refused); `GET /v1/status` shows in-flight, queue and last `/slots`.
An expiring `<local-llm logs>/maintenance.json` pauses new local admission without interrupting work already in flight; it also prevents idle unload.
Manual benchmark: `scripts/benchmark-qwen4-slots.py --out <run-dir>` (requires a drained maintenance window, never CI).
It uses bounded synthetic requests, writes telemetry and results outside Git, checks resource limits and restores one slot on failure.

## Outside-hub observer
`aiye-exec outside` lists running Claude, Codex, Cursor Agent and OpenCode CLIs
whose process ancestry is not rooted in a running hub job or supervisor;
`--json` gives the same sanitized observations to scripts. The supervisor
checks every ten minutes and writes only aggregate counts and the oldest
headless age to `<root>/outside_hub.json`, which the dashboard API includes.
It emits one `OUTSIDE_HUB_LONG_RUN` event per process when a headless CLI is
older than 30 minutes. It never stops processes. Set `AIYE_OUTSIDE_WATCH=off`
to disable the periodic check and CLI observation. A process with no reliable
terminal or script parent is labeled `unknown`; Windows CIM does not expose
another process's environment, so hub PID ancestry is the primary signal.

## Ecology preflight (2026-10-11)
Before a project-bound or code-mutation job runs, the executor builds a machine-readable
`ecology_preflight` record (`AIYE_ECOLOGY_PREFLIGHT_v0.1`) at validate/submit and re-checks
at execute (hard gate before worktree mutation). Verdicts: `PASS`, `PARTIAL`, `BLOCKED`, `UNKNOWN`.
`BLOCKED` refuses enqueue (validate) or fails the job before the CLI starts (execute).

- **Non-project audit** (no `--repo`, no `--project-target`, audit mode): lightweight `PASS`; ordinary
  `classification` / routing jobs are not blocked.
- **Code mode** requires `--repo`, readable `AGENTS.md`, `allow_edits=true`, and repo under
  `C:\projects` (or `AIYE_PROJECTS_ROOT` in tests). Optional `--ref-sha` pins the resolved commit;
  mismatch is `BLOCKED` (stale ref).
- **AUTHORITY vs CARRIER**: carrier = host/client/agent; authority = local repo sources
  (`AGENTS.md`, optional `.proteus/ENTRY.md`, optional `--authority-pointer` file) with SHA-256
  only when the file was actually read.
- **`--actor-mount`**: never auto-`MOUNTED`; use `--require-actor-mount` to hard-block when mount proof
  is missing.
- Artifacts: `jobs/<id>/ecology_preflight.json`; terminal `receipt.json` includes `ecology_preflight`,
  honest `publish` (`github`/`drive`/`ci` = `PENDING` until proven), and `test_evidence`.

CLI flags: `--project-target`, `--ref-sha`, `--authority-pointer`, `--actor-mount`, `--require-actor-mount`.
See `docs/ECOLOGY_PREFLIGHT_EXECUTION_RECEIPT_20261011.md`.

## Ecology cold entry in CLI handoff (2026-10-11)
Every agent launch prepends a bounded **ecology cold entry** block to the task body
(`ecology_cold_entry.py`): machine `AGENTS.md` + Archivarius portable entry + routing index
metadata/excerpts, and optional typed index lookup from `--project-target` or `--ticket` prefix.
This is executor byte observation for the delegated worker, not proof the model read sources.
See `docs/ECOLOGY_COLD_START_FIX_RECEIPT_20261011.md`.

## Hub test coverage

The committed `.aiye/pipeline.json` runs the executor suite through
`run_tests_parallel.py` (see "Tests" below) and `packages/llm_shell` pytest
(`tests -q`, with `PYTHONPATH=src`). The hub reads
this declaration from the base ref, then runs each command in the job worktree.
A test command may declare only a worktree-local `PYTHONPATH` and `AIYE_*`
variables in its `env`; anything else is refused. The top-level
`test_pipeline_coverage.py` checks that new `services/` and `packages/` test
files are reachable by these commands or named in its explicit exception list;
it treats `run_tests_parallel.py` as the same discovery root `unittest discover`
would have had in that `cwd`.
`services/limits-reader` currently has no test files, so it has no command.
The llm shell tests use a minimal LiteLLM stub only when LiteLLM is absent;
live tests remain excluded by that package's pytest configuration.

**Test commands do not inherit the hub's tuning (HUB-TEST-ENV-001, 2026-10-22).**
`pipeline.sanitised_env` removes every `AIYE_*` variable from the environment of a
test command unless `.aiye/pipeline.json` lists it under that command's `env` (and
that declaration is read at the base ref, so an author cannot set it for the hub).
Without this a machine-wide tuning value decided a project's tests: with the burn
setting `AIYE_RESERVE_TOP=0.10` in the supervisor's environment,
`budget.exhausted_at()` dropped to 0.90 and `packages/llm_shell`
`test_order_keeps_table_when_healthy_and_bends_under_pressure` failed on correct
code, so a green order was reported as `TESTS_FAILED`. Scrubbing in the supervisor
would not have been enough: `executor.child_env` refills any name the process lacks
from `HKCU\Environment`, so a value persisted with `setx` comes back for the child.
`packages/llm_shell/conftest.py` does the same for `AIYE_*` and `AORUS_*` when that
suite is started by hand rather than by the hub.

## TyumGU mini-agent: a compact coding executor for small units (2026-10-20)

Owner order 2026-10-19: TyumGU (Qwen 3.8 27B AWQ, the university's shared vLLM) is a normal mid model, not junk — it
should carry a real share of SMALL, well-specified coding units directly, instead of only answering through the
opencode CLI. opencode's fixed overhead (its full skill/tool schema set, plus the ecology/policy handoff every agent
gets) already ate most of its 32k context window before the task even started.

`tyumgu_agent.py` is the hub-native replacement for that one case: a minimal OpenAI-tools agent loop with its own
7 tools (`list_dir`, `read_file`, `search`, `edit_file`, `write_file`, `run_tests`, `done`) instead of opencode's full
schema set, talking to the same local adapter (`tyumgu_proxy.py`) that already holds the real bearer token and the
owner's gate. Its system prompt stays under ~900 tokens. Design points, each a direct answer to a failure mode seen in
earlier TyumGU opencode jobs (7 coding jobs 2026-10-13..17: 1 NO_CHANGES, 1 cancelled, 4 TIMED_OUT — two with
uncommitted edits — 1 INTERRUPTED):

- **History compaction** (`compact_history`): the system+task head and the most recent 4 turn-groups are kept
  verbatim; older turns collapse to one-line summaries. The budget (~14k tokens, the hub's own 4-chars/token
  heuristic) shrinks further under context pressure instead of ever exceeding the request size.
- **`<think>` stripping**: reasoning blocks are removed from history before the next request, so they are paid for
  once (the turn they were produced) and never again.
- **Native tool calls first, text-protocol fallback second**: a live probe 2026-10-19 found the queue API DOES accept
  the OpenAI `tools` parameter and returns real `tool_calls` (4.2s) — the earlier Tinkuy-runbook claim that vLLM here
  ignores tool schemas is outdated. If the model ever answers with an embedded `<tool_call>{...}</tool_call>` instead
  of the structured field, the agent parses that and switches protocols for the rest of the run (the Tinkuy shim's
  text protocol, kept as the safety net it was built as).
- **No-progress and turn-budget stops**: the same (tool, arguments) pair repeated on consecutive turns stops the run
  (`no_progress`) instead of burning the remaining budget; a hard cap of 25 turns stops it regardless
  (`max_turns`). Only an explicit `done` tool call counts as success (hub exit code 0); every other stop is a nonzero
  exit, same as any other agent that did not finish.
- **`run_tests` allowlist comes from the job, never the model**: for a code job with a repository, the allowlist is
  `pipeline.resolve_commands(repo, base_sha, workspace)` — the same project-declared or hub-default commands the hub
  itself would run post-hoc — resolved once at startup; the tool can only run one of those BY NAME.
- **The raw prompt, no ecology handoff**: unlike every other agent, the task text goes over stdin unmodified (see
  `direct.py`'s identical bypass for answer-only jobs) — a unit this small cannot afford the preface either.

**Eligibility is data, not code** (`routing_rules.json`, key `tyumgu_miniagent`): a tyumgu code job routes here only
when the raw prompt is at most `max_prompt_chars` (6000) and names at most `max_files` (5) distinct file-like tokens;
a job that also carries `project_target`/`actor_mount`/`goal_doc` is excluded (it needs the ecology context this path
skips). Anything bigger, or `AIYE_TYUMGU_MINIAGENT=off`, keeps using the opencode CLI's existing slim agent
(`OPENCODE_SLIM_CODE_AGENT`) exactly as before 2026-10-20.

`tyumgu_bench.py` is the measurement harness this loop was sized against: 7 small, deterministic coding units (add a
function + test, fix a failing assertion, rename a field across 2 files, add an argparse flag, write a unit test for
an existing function, fix an off-by-one, change a constant), each checked with a fresh `python -c` subprocess, never
the agent's own claim. Live mode (`AIYE_TYUMGU_BENCH_LIVE=1`) talks straight to the upstream queue API (never through
the proxy, which exists only for opencode's forced streaming), resolves the bearer token in-process
(`aorus_llm.secrets.resolve`), checks the owner's gate itself before every call, and caps the whole run to
`AIYE_TYUMGU_BENCH_MAX_REQUESTS` (default 60) regardless of how many units or turns ask for one. It never runs in the
hermetic test suite.

**Measured table** (live run 2026-10-20 against the real queue, qwen3.8-27b-w4a16-awq, 21 requests, 7/7 units passed):

| Unit | Pass | Turns | Avg s/call | Avg prompt tok | Think tok | Protocol |
| --- | --- | --- | --- | --- | --- | --- |
| add_function_with_test | PASS | 3 | 4.5 | 897 | 0 | native |
| fix_failing_assertion | PASS | 3 | 3.0 | 852 | 0 | native |
| rename_field_across_two_files | PASS | 3 | 6.3 | 958 | 0 | native |
| add_argparse_flag | PASS | 3 | 4.8 | 941 | 0 | native |
| write_unit_test_for_existing_function | PASS | 3 | 6.5 | 926 | 0 | native |
| fix_off_by_one | PASS | 3 | 3.6 | 869 | 0 | native |
| change_a_constant | PASS | 3 | 3.2 | 848 | 0 | native |

About 900 prompt tokens per call (against the 32768 window), 3 to 6 seconds per call: the model is fine for small well-specified units when the fixed overhead is not eaten by a CLI preamble. Rerun with:

```
AIYE_TYUMGU_BENCH_LIVE=1 python services/aiye-local-executor/tyumgu_bench.py
```

## TyumGU queue politeness (2026-10-21, HUB-TYUMGU-QUEUE-001)

Owner order 2026-10-21: the university queue API now runs up to 4 requests in parallel, shared with every other
client and the students' own bots (measured live: 4 concurrent small requests finished in 3.8 s, one alone takes
4.2 s), and it publishes `GET /queue/stats` (header `X-Queue-Token`, the same token as the API key) so a client can
back off on its own; the administrator's rule is simple: `queued > 5` means somebody else is already working the
model.

`tyumgu_queue.py` is the self-limiting read: `stats()` is a short-TTL in-memory cache (default 10 s) over one GET,
never raising — a timeout, a bad answer or an unresolved token all come back as `unknown` rather than stopping any
work. `may_dispatch()` is the gate built on it: `False` only when the queue is KNOWN to be busy (`queued` over
`max_queued`); unknown or quiet never holds a job back. All three thresholds live in `routing_rules.json` under
`tyumgu_queue` (`max_queued`: 5, `max_parallel`: 3, `stats_ttl_seconds`: 10) — never as code constants.

Three call sites use it:

- `tyumgu_proxy.py` bounds concurrent upstream forwards with a `threading.Semaphore(max_parallel)` instead of the
  implicit one-at-a-time it had before (per-caller ordering and the SSE replay are unchanged; the semaphore only
  throttles how many forwards are in flight to the upstream at once).
- `executor.py`'s `slot_config()` makes the `tyumgu` per-agent slot cap follow the same `max_parallel` by default
  (was hardcoded to 1); `<root>/slots.json` still overrides it.
- `executor.py`'s `can_start()` holds a queued tyumgu job back when `may_dispatch()` says the queue is busy — the job
  simply stays `QUEUED` and is tried again next scheduler tick, exactly like the existing per-agent cap wait; this is
  routing advice, never a job failure and never a budget-limit hit.

`AIYE_TYUMGU_QUEUE=off` (default: on) is the kill switch: it restores the original one-request-at-a-time behaviour
everywhere (proxy concurrency, the per-agent slot default, and the dispatch gate) without touching the data file.

`executor.py models` and `executor.py route`, and the dashboard's tyumgu limits row, show the queue's
`queued`/`running`/`max_in_flight` for visibility; this is display-only (wrapped so a bad read never breaks the
command or the dashboard) and plays no part in any gating decision.

## Worktree janitor (2026-10-22, HUB-JANITOR-001)

Every repository job gets its own `git worktree` at `<root>/worktrees/<job_id>` on its own branch
`aiye/exec-<id>`, and nothing ever removed them: the folder passed 900 checkouts, which costs disk and makes
every `git worktree list` in the owning repository slower. `worktree_janitor.py` is the bounded cleanup.

    python $EX janitor                      # dry run: what is there and what is safe to remove
    python $EX janitor --json               # the same as machine-readable data
    python $EX janitor --no-size            # skip the on-disk size walk (much faster on a big folder)
    python $EX janitor --apply --keep-last 20

A dry run is the default and touches nothing — no removal, no report file. `--apply` removes and writes the
evidence to `<root>/logs/janitor-<date>.json` (removed / kept and why, bytes freed; a second run the same day
gets `-2`, never an overwrite).

A worktree is removable only when EVERY condition holds, and every reason to keep it is written down:

- its job is TERMINAL (`SUCCEEDED`/`FAILED`/`CANCELLED`/`TIMED_OUT`/`INTERRUPTED`) and finished more than
  `--days` ago (default 3). A non-job worktree (`integ-*`, a checkout made by hand) has no job evidence, so it
  needs `--other-days` (default 7) **and** its branch fully merged into `origin/master`;
- the working tree is clean, or every uncommitted path is already inside the hub's own snapshot commit for
  that job (`aiye snapshot <job_id>`), so no delivered work is lost. The hub's `AIYE_EXECUTOR_TASK.md` handoff
  file is the hub's own and never counts;
- the branch ref still exists in the owning repository. Removal deletes the **checkout**, never a branch: the
  work stays reachable through `aiye/exec-<id>`, and the job folder under `<root>/jobs` is never touched;
- nothing live is in it: a RUNNING/QUEUED job, a job process still alive, a worktree git itself marks
  `locked`, or the directory the janitor process runs in.

`--keep-last K` keeps the newest K job worktrees whatever their age. Anything the janitor cannot read — a
damaged `.git` gitfile, an unreadable `git status`, a missing job record, a worktree the repository no longer
lists — is KEPT with the reason; uncertainty never removes. Removal goes through the owning repository (read
from the worktree's `.git` gitfile) with `git worktree remove --force`, then one `git worktree prune` per
repository; a removal git refuses is recorded as an error and never counted as freed bytes.
Tests: `test_worktree_janitor.py` (throwaway repositories and real git worktrees throughout).

## Boundaries

- Providers: claude, cursor, codex, opencode.
- One running job at a time; others stay QUEUED.
- Default audit mode; code mode requires --allow-edits.
- Wall-clock timeout per job 20..7200 seconds; cancellation kills process tree.
- Never uses CLI bypass flags (--dangerously-skip-permissions, --force, --yolo).
- Repo jobs run in isolated Git worktree and branch aiye/exec-<job>.
  Existing checkouts remain untouched; no automatic merge/push/deploy.
- Existing GUI agent sessions/processes are never killed.
- No production rights granted; forbidden by task policy, though this
  user-account-based worker is NOT an OS sandbox against an unsafe agent.
- Local prompt/stdout/stderr may be sensitive; no automatic upload or sharing.
- No auto restart after computer reboot (intentional until Hestia owns policy).
  Detached supervisor continues after the current ChatGPT turn or GUI closes.

On Windows, supervisor launches use the installed Python 3.14 under
`%USERPROFILE%\AppData\Local\Programs\Python\Python314`, matching `aiye-exec.cmd`
and the executor watchdog. They do not inherit the calling MCP/CLI's interpreter:
bare uv Python lacks the Google Drive dependencies. `AIYE_HUB_PYTHON` explicitly
overrides the runtime for both WMI and detached fallback launches.

## Commands (PowerShell)
$EX = "C:\projects\aorus-ecosystem\services\aiye-local-executor\executor.py"
python $EX doctor
python $EX start
python $EX submit --agent claude --mode audit --prompt-file "C:\AI\llm\aiye-executor\smoke.txt" --max-seconds 120 --max-turns 2
python $EX list
python $EX show jx-xxxxxxxxxxxx
python $EX cancel jx-xxxxxxxxxxxx
python $EX stop

For a code job:
python $EX submit --agent claude --mode code --allow-edits --repo "C:\projects\projectg\whitecrow-work" --ref feature/real-task-intake-trm061-20261010 --prompt-file "C:\AI\llm\aiye-executor\pr38_rpass.txt" --max-seconds 3600 --max-turns 45

## Live source guard (2026-10-22, HUB-LIVE-SOURCE-GUARD-001)

Several clients (OpenClaw, Claude Code, Codex, ChatGPT through the MCP/aiye-exec) each run their own
`mcp_server.py`/`executor.py` out of the shared checkout and can call `start`/`restart`. A `restart` from a
stale shared-tree checkout can `--takeover` the lock from the live supervisor and silently put the hub back on
old, unfixed code for every job that runs until someone notices.

`<root>/live_source.json` (e.g. `C:\AI\llm\aiye-executor\live_source.json`) names the ONE checkout that
`start`/`daemon`/`restart` (and the takeover handover inside `daemon`) may run from. It is the hub's own data,
never committed, written once by the owner/orchestrator:

python $EX set-live-source --path "C:\projects\aorus-ecosystem-live" --branch master

While that file exists, `start`, `daemon` and `restart` refuse to run from any other checkout, naming the live
path and the command to run instead, unless `--force-source` is passed (the mismatch is recorded as event
`SUPERVISOR_SOURCE_REFUSED` with the caller's argv/cwd either way, so a misfire is visible). The MCP tools
(`executor_submit` and everything else that brings the supervisor up) call `start_daemon` directly and get the
same refusal - they never pass `--force-source`. `AIYE_LIVE_SOURCE_GUARD=off` is the kill switch (skips the
check entirely, no event) for when no `live_source.json` is configured yet or the owner needs to work around it.
The dashboard's `/data.json` carries a `wrong_source` field (data only, no enforcement) when the running
supervisor's recorded source path differs from `live_source.json`.

## Source and base guards

Every `submit` compares the checkout containing its `executor.py` with `source_root` in the running
`supervisor.json`. A mismatch is returned as `source_mismatch` advice and written to stderr; set
`AIYE_SOURCE_MISMATCH=refuse` to reject it instead of warning.

Repository submissions keep the existing default-base rule: a configured `default_ref.json` (or
`AIYE_DEFAULT_REF`) wins, otherwise `origin/HEAD` is used, with an unambiguous local `master` or `main` as the
legacy fallback. An explicit named ref is preserved, and an explicit `HEAD` keeps ordinary Git HEAD semantics.
Independent submissions whose base is at least 20 commits behind that default receive `stale_base` advice
with ahead/behind counts; set
`AIYE_STALE_BASE_COMMITS` to change the threshold and `AIYE_STALE_BASE=refuse` to reject them. `@after` and
Hub-created plan moves, children, and retries are exempt from the stale-base intake guard.

## Auto routing (agent=auto)
The caller may describe the work instead of choosing a CLI:
python $EX route --kind code                       # preview only, submits nothing
python $EX submit --agent auto --kind code --prompt-file ... --max-seconds 900
python $EX submit --agent codex --effort high --require-artifact docs/REPORT.md --require-section "Выводы" --prompt-file ...
  --effort low|medium|high|xhigh|max: claude --effort / codex model_reasoning_effort (max -> xhigh); other agents record effort_applied=false.
  --require-artifact / --require-section (repeatable): deterministic judge after the run; a miss = FAILED REQUIRED_ARTIFACT_MISSING
  (receipt.missing_required, report, why), `--after` dependents cancelled. See CALLER_PROTOCOL.md.
JSON: {"agent": "auto", "kind": "code-review", "fast_path": false, ...}
Kinds: classification, extraction, reasoning, code, code-review, structured, unknown.
Flags: fast_path, long_context, structured, sensitive.
Rules: routing_rules.json (first matching rule; candidates in order).
Providers marked NOT_AUTHENTICATED / NO_CREDENTIALS / FAILED_AUTH in
runtime/provider-readiness.json are skipped, so auto only uses providers with
receipts. The resolved agent/model and the decision are written to spec.json
and receipt.json ("routing"). sensitive=true and agent=auto together are
refused: sensitive work must name an explicit agent. An explicit model
requires an explicit agent.

Output lives in jobs/<job_id>/status.json, receipt.json, stdout.log,
stderr.log, launch.json, plus isolated worktree at worktrees/<job_id>.
A CLI may still request permission to perform risky commands and can time out.

## Models, limits, parallelism, diagnosis (2026-10-11)

The binding coding ceiling is data in `models.json`: Codex and codex2 code through `gpt-5.6-sol` (standard), while `gpt-6-sol` (premium) and `gpt-6-astra` (extra) are TOP and reserved for review, analysis and planning. Implement/fix/structured jobs and internal retries that select a TOP model fail with `CODING_CEILING_EXCEEDED`; only recorded owner approval overrides the guard per job. Cross-provider coding retries resolve their tier on the destination ladder, clamp to that provider's ceiling, and skip destinations whose ceiling model is unavailable. An explicit `role=review`/`analyze`/`plan` is never coding work regardless of `mode` or `kind` (owner 2026-10-20, HUB-TOPGATE-001: `mode=code`/`kind=code` may just describe that the artifact under review/analysis/planning is code) - unless the spec sets `edits_source: true`, meaning this author really does edit the repository. Ordinary Codex review uses Sol and Astra requires an explicit extra request. `top_gate.py` (`AIYE_TOP_GATE=advice|enforce|off`, default advice) records evidence-only signals for whether a job deserves the TOP rung on `spec.top_gate`; it never changes routing yet (HUB-TOPGATE-002). `AIYE_MODEL_GUARD=off` affects advisory model policy but not this ceiling. The owner-machine-only emergency switch is `AIYE_CODING_CEILING=off`; delegated agents cannot change the supervisor environment. `aiye-exec models` prints TOP/CEILING markers; prices for `gpt-5.6-sol` remain unknown.

- **Model ladder** (`models.json`): cheap / standard / premium / extra (where offered) per CLI. Order: explicit `model` > `model_tier`
  (`default` = the CLI's own, on purpose) > rule model (auto) > tier from the ROLE > tier from `kind`.
  `aorus-llm budget model-stats` shows measured tokens per job per model for recalibration.
- **Roles, advice, statistics** (owner 2026-10-19: coding ceiling is binding; recommendations still guide permitted choices). The caller
  says what the job is FOR (`role`: implement/fix/review/analyze/plan/classify), not which model; without it the role
  is inferred (code mode -> implement, audit -> review, tiny prompt -> cheap). implement/fix sit on the cheap rung
  (implement escalates to standard above 12000 prompt chars), analyze/plan on the premium rung; review has the policy below. The bigger-context
  model holds the whole, the cheaper one codes a bounded unit for less. Permitted pairings are accepted; `submit` returns `advice`
  (premium_on_implementation, cheap_on_review, cli_default, reviewer_is_author, weak_track_record,
  better_track_record_elsewhere). `experiment="why"` silences advice and counts the job separately.
  `rate <job> accepted|rework|rejected` and `stats` aggregate per (agent, model, role); n<5 is low confidence.
- **Work lines**: `ticket` keys jobs of one line (explicit or inferred from the text); `after=<job>` makes a job wait for
  another (cancelled if it did not SUCCEED), `ref=@after` starts from that job's committed branch (author -> reviewer).
- **Budget** (`aorus_llm.budget`): usage per job, exact observations (Codex logs), limit refusals; `agent=auto` reorders
  providers by pressure (green < yellow 60% < red 85% < exhausted) and drops exhausted ones; nothing left => `HUMAN:`.
- **Slots**: shared pool of 6 (default), with a per-CLI cap (`claude` 2, `codex` 4, `codex2` 2, `cursor` 4, `opencode` 3, `openrouter` 2, `tyumgu` 1, `anthropic` 1); 2 of the pool stay reserved for children. Override in `<root>/slots.json` (unknown top-level keys are dropped). Optional `reserved` is kept: a list of `{label, agent, extra>=1, match:{ticket_prefixes, repo_name_prefixes}}`. Several rules per agent are allowed; the first matching rule wins, and each rule's extra is exclusive to its own group. Matching is a case-insensitive prefix of `spec.ticket` or of the repo basename. A matching job may start when `(N+M) < cap+extra` and the pool is below `total+extra`; a non-matching job may start only when `N + max(0, M-extra) < cap` (it cannot take a free reserved extra). For a matching job the depth-0 children-reserve ceiling and the urgency half-pool also use `total + that rule's extra` in place of `total`; `reserved_for_children` is still computed from the base total. Malformed entries are dropped with one `RESERVED_SLOT_IGNORED` event per distinct bad entry per `slots.json` version (not on every supervisor tick). Example: one extra Claude slot exclusive to Metaxi/Metaxy (`ticket_prefixes` `METAXI-`/`METAXY-`, `repo_name_prefixes` `metaxi`/`metaxy`) lets a matching job run beside two ordinary Claude jobs; a third ordinary Claude still waits. The dashboard shows this as `claude 2/2 +1 metaxi 1/1` and counts reserved extras in the pool total (`7/7`, not `7/6`). `aiye-exec` doctor/list stay as they are. The live Claude cap additionally follows the 5-hour window's own reserve line (HUB-5H-GUARD-001): 3 under 40%, 2 under 55%, 1 under 70%, 0 at the reserve. An owner cap in `slots.json` may lower it but never raise it above the window's ceiling; `AIYE_RESERVE_MODE=global` keeps the static Claude cap of 2.
- **Delegation** (`AGENTS-SPAWN`): a running job's agent may `aiye-exec submit`; depth <= 2, no provider cycles, audit cannot
  spawn code, child time is cut from the parent's remaining time; a failed parent cancels its children.
- **Diagnosis & autorepair**: every non-healthy job gets `diagnosis.json` (max_turns, limit, auth, needs_approval,
  transient_network, timeout, suspect_empty, ...). Auto-routed jobs that were refused, unauthenticated or answered
  emptily are retried on another provider (one tier up for empty answers); a network hiccup is retried on the same
  provider after a back-off; max 3 attempts. Exhausted turns and approvals are never retried blindly.
  `executor.py why <job>` explains finished jobs and samples a running one (CPU, log growth, probable MCP hang).
- **Code deliverable gate (2026-10-12)**: `exit_code` in the receipt is always the real CLI process exit. For **code**
  jobs with a repo, terminal `state` becomes `FAILED` when the process exited 0 but git shows **no** commit advance and
  **no** dirty worktree (`diagnosis.class=no_code_deliverable`, `quality=NO_CODE_DELIVERABLE`). Quoted words like
  `BLOCKED` in stdout are ignored; only git evidence counts. A real diff (committed or uncommitted) stays `SUCCEEDED`
  with `quality=UNREVIEWED` вЂ” not self-accepted. **`after=`** dependencies treat that failure like any other non-success.
  **Audit** jobs: substantial empty output stays `SUSPECT_EMPTY`; non-empty output is `ADVISORY` (not scientific proof).
- claude workers start with an empty MCP set (`--strict-mcp-config`): the owner's Plaud/Linear/Drive connectors are
  neither needed nor safe to inherit. cursor code mode uses `--auto-review` so tests and commits can run headless.
- **Windows Codex jobs** get a canonical PowerShell path (`windows_shell.py`: real `pwsh.exe` / `powershell.exe`, not
  `WindowsApps` stubs) via `CODEX_SHELL` / `SHELL` and `codex exec --shell` when supported. See
  `docs/CODEX_WINDOWS_SHELL_DIAGNOSIS_20261013.md` if `exec_command` is rejected by policy.

## Hestia / OpenClaw access
OpenClaw MCP server "aiye-executor" (mcp_server.py) exposes route / submit /
status / list / cancel to HESTIA; same queue, same supervisor.
## Future Hestia adoption
See HESTIA_PORT_v0.1.md. Hestia takes over planning/dispatch, NOT this
temporary supervisor's actor identity, and must not run a second worker.

## Tests
Set-Location C:\projects\aorus-ecosystem\services\aiye-local-executor
python run_tests_parallel.py                      # the whole suite, what the pipeline runs
python run_tests_parallel.py --module test_executor --module test_code_deliverable
python -m unittest -v test_executor test_code_deliverable

`run_tests_parallel.py` is the hub unit test command in `.aiye/pipeline.json` (HUB-TEST-SPEED-001, 2026-10-22). It discovers the same modules `unittest discover -p "test_*.py"` would (top-level `test_*.py` plus `test_*.py` in importable sub-packages), runs each module in **its own interpreter** - so `test_support`'s process-wide `AIYE_*` scrub and its `TestCase.run` wrapper stay as isolated as under plain discovery - and merges the counts and tracebacks into the usual `Ran N tests in X s` / `OK` / `FAILED (failures=.., errors=..)` report and exit code. The pool is `--workers N` processes, default `min(4, cpu)`: this machine is RAM-limited, so 4 is the ceiling, not the core count. Module lines are sorted by name, so the output does not depend on which worker finished first. `--module NAME` (repeatable) filters, `--failfast` stops at the first failing module, `--timeout S` caps one module, `--durations N` lists the slowest individual tests. Because each module is a separate child, one module that hangs or kills its interpreter is reported as an error against that module and does not hide the others - `test_run_tests_parallel.py` checks exactly that with fake pass/fail/error/skip/crash/hang modules.

**Measured on this machine: the same 1191 tests in 123.4 s, against 482.8 s for `python -m unittest discover -p "test_*.py"` - 3.9x, both ending `OK (skipped=4)`.** Per-module numbers, the slowest tests, and why the remaining `time.sleep` calls were measured and left alone are in [TEST_TIMINGS.md](TEST_TIMINGS.md).

**Fallback** (same behaviour, ~4x slower; use it if the runner itself is ever suspect):
python -m unittest discover -p "test_*.py"

The suite is hermetic: every `test*.py` has `import test_support` as its FIRST statement (after the docstring and `from __future__`); `test_support` saves the caller's original `AIYE_*` variables, removes them from the process (so running the suite inside a hub job, with `AIYE_EXEC_JOB_ID` etc. set, does not change the result) and wraps every test in `hermetic_env()` (clear `AIYE_*`, apply the baseline `AIYE_TICKET_REQUIRED=0`, restore afterwards). The caller's original values are put back when the outermost `TestSuite.run` finishes and again at process exit (`atexit`, for runners that do not use `TestSuite`). `test_hermetic_env.py` guards this by parsing every test module with `ast`: `test_support` must be the first statement and no module may write `os.environ` at import time. Tests that need a variable set it themselves with `patch.dict(os.environ, ...)`; tests that commit in throwaway repos call `test_support.use_git_identity(self)` (`ExecBase.setUp` does), never a process-wide `GIT_AUTHOR_*`. Class-level fixtures (`setUpClass`/`setUpModule`) are not covered and are rejected by the guard.

## Plan self-repair (HUB-LOOP-020)

The accepted-plan repair loop is **on by default** for repository-backed ACCEPTED plans with at least one failed move. Kill switch: set `AIYE_PLAN_SELF_REPAIR=off` (the old `plan_self_repair.enabled` file is no longer required). Each fix is an ordinary isolated code job with the source model and authority constraints, an exact starting commit and the original test declaration commit. The hub runs those tests on the committed result and checks that the test run left the tree clean. A separate read-only review job must pass on that SHA and provide a `DIFF_FINDING: path:line: exact added source line | analysis` that the hub matches to the real diff before the original dependency lineage can succeed.

The durable record is `state/plan_loops/<plan-id>.json`. A repair intent is written before submission, and the job's `loop_key` permits reconciliation after a crash. Corrupt state receives a separate `.blocked.json` receipt and cannot be reset into success. `continuation.retry_job` carries the same lineage already used for executor retries. No plan DAG edge is rewritten. Dependency-cancelled jobs are requeued only after the repair review passes; their original dependencies remain intact. The evolution observer retains its case but does not dispatch a second repair for a plan owned by this loop. On a stop, pending continuation is released as failed, preserving the source failure and queued descendants for inspection. Reverting code alone does not alter an existing runtime queue: set `AIYE_PLAN_SELF_REPAIR=off` and inspect any already queued jobs before rollback.

The loop allows at most three code rounds and a 2700-second total budget counted from the moment the plan is ACCEPTED (plan.accept stamps one absolute deadline on every move's original job, so waiting in the queue spends it too) through all technical retries, CLI work, and hub tests. The same deadline is passed to every retry. Before each pinned-provider request it checks the local subscription budget; `red` or `exhausted` stops dispatch. Repeated failure evidence, blocked provider or permission, missing SHA, changed test set, missing hub test PASS, and unstructured review cannot produce a PASS. A review PASS is still a technical gate, not publication or semantic acceptance. Regression tests: `python -B -m unittest test_hub_plan_loop`.
A CLI path alone does not establish live authentication. Trust only bounded
execution receipts. See runtime/provider-readiness.json for live evidence.
Verified 2026-10-10: Claude audit + isolated code PASS, Codex audit PASS;
Cursor Agent CLI FAILED_AUTH (agent login needed), OpenCode auth list reports
zero credentials. No claim that MiniMax is authenticated.
Update 2026-10-11 (direct CLI smokes, NOT executor receipts yet): Cursor
Agent logged in as owner@example.com; OpenCode wired to MiniMax International
(minimax/MiniMax-M3, key in MINIMAX_API_KEY user env). Cursor needed --trust
for headless runs; the executor now passes it for its own isolated
workspace. Readiness stays NOT_READY until bounded audit jobs for cursor and
opencode pass through this executor (requires a supervisor restart after the
current job, so the --trust change is loaded). Codex max_turns
is advisory (not enforced by Codex CLI); the wall-clock limit is enforced
for all providers by the supervisor.
# Hub loops (B20)

`AIYE_LOOPS=off` disables review rework, acceptance audits, and `backlog-pull`.
The existing B18 hub test fix cycle keeps its historical behavior under either
setting. The supervisor does not pull backlog items on its own.

When an order's terminal reviewer reports `REVIEW_VERDICT: rework` with findings,
the hub queues a scoped fix and a fresh dependent review. It allows two rework
rounds by default. The loop records its decision under the runtime root's
`state/loops/review-<order_id>.json`; repeat findings, exhausted rounds, missing
evidence, or budget exhaustion produce `LOOP_ESCALATED` for the owner.

Orders with `acceptance_criteria` receive a read-only verifier after an accepted
review. Criteria must have stable `id` fields. The verifier reports one
`CRITERION <id>: PASS | evidence: <ref>` line per criterion and ends with
`ACCEPTANCE_VERDICT: PASS` or `FAIL`. The hub checks its candidate SHA,
criteria hash, hub test receipt, and complete parsed table before marking the
audit ready for **human** acceptance. The verdict is never publication approval.

`python services/aiye-local-executor/executor.py backlog-pull B20` manually
pulls a READY item from `backlogs/llm-hub.md`. A pullable heading needs a
standalone `STATUS: READY` line and a fenced JSON order with `goal`,
`references`, `scenarios`, `acceptance_criteria`, `repo`, `ref`, `scope`,
`edit_grant: true`, `route`, `budget`, and `author.prompt`. The command stores
an order binding by content revision; an unresolved pending intent blocks a
blind retry for owner reconciliation.

Each READY job reserves `loop_engine.TOKEN_RESERVATION` tokens before it starts.
The scheduler admits it only if measured prior usage plus reservations for other
running jobs of that order and its own reservation fit `budget.max_tokens`.
Unknown prior usage blocks a new job. The reservation is an admission estimate:
a running CLI job can still exceed it, so this is not a hard token cap.

## Surplus

`python executor.py surplus` prints read-only ledger scores per provider: state,
used/forecast fractions, hours to reset, projected headroom, bonus and eligibility.
Subscription capacity near reset gives green providers a bounded routing bonus:
`rank = original_index + pressure_penalty - bonus` (original index breaks ties).
When the bonus changes the selected candidate, `spec.routing.surplus` records
the provider, bonus and reason.
For each known, unexpired reset, horizon is `min(48 hours, 0.4 * window length)`,
urgency is `clamp((horizon - hours_left) / horizon, 0, 1)`, projected usage is
`max(used, forecast)`, and bonus is `3 * (1 - projected) * urgency` when headroom
is at least 0.30. The provider gets the maximum window bonus, never their sum;
any observed yellow/red/exhausted window, including a window absent from the
static provider list, or any still-active limit hit vetoes it. Promotion also
requires fresh observations for every limiting window: Codex weekly; Codex2
and Claude 5h plus weekly; Cursor and Cursor Auto monthly; OpenCode every
window reported by its plan. Missing windows give no bonus. Observations older
than 30 minutes (three collector periods) give no bonus; Codex log freshness
uses the source record's measurement timestamp, not its import time. Damaged
ledger records and partial JSONL lines cannot grant surplus. The CLI shows the
age and reason of the window whose bonus it displays. No observation/reset
means no bonus.

The supervisor's existing 10-minute limits collection now asks each Codex CLI
app-server for `account/rateLimits/read`. It sets `CODEX_HOME` explicitly for
Codex 1 and Codex 2, sends no prompt or model request, and reads only the
ordinary Codex quota windows. The app-server protocol does not expose a
provider-issued timestamp, so `observed_at` is the UTC time its response
arrives. If the read fails, the collector falls back to session logs and keeps
their original source timestamp; an old log cannot become fresh by import.
The read path has no model-token charge. This was verified against the installed
CLI protocol schema and offline fixtures; a successful live read on both
accounts still needs verification outside the delegated sandbox.
Only claude, codex, codex2, cursor,
cursor_auto and opencode qualify; paid/free-cap/unmetered providers never do.

Non-urgent implement/fix/analyze/plan jobs with bonus >= 1.0 move one rung
after normal role/urgency resolution, capped at the coding ceiling for implement/fix. Explicit
model/tier/default choices, experiments, sensitive jobs, `now`, classify and
already-top jobs are unchanged. Owner model blocks still apply. Surplus never
promotes coding from standard to a TOP model, regardless of bonus.
must belong to the pool the promoted model spends: Cursor Auto headroom cannot
pay for a named model. Identical models on adjacent rungs are not promoted.
The persisted spec contains `surplus` (provider, window in minutes, bonus,
headroom, hours_to_reset, from_tier, to_tier), `model_source` begins `surplus:`,
and submission records `SURPLUS_PROMOTED`. Hub promotions do not produce the
premium-on-implementation warning. This does not enqueue extra work itself.

`fast_path` jobs are never promoted. `AIYE_SURPLUS=off` (also `0`, `false`, or
`no`, case insensitive) disables ordering bonuses and promotions immediately.
Runtime numeric overrides (defaults): `AIYE_SURPLUS_MAX_BONUS=3.0` (hard cap 3),
`AIYE_SURPLUS_HORIZON_HOURS=48`, `AIYE_SURPLUS_HORIZON_FRACTION=0.4`,
`AIYE_SURPLUS_MIN_HEADROOM=0.30`, `AIYE_SURPLUS_PROMOTION_THRESHOLD=1.0`.
`AIYE_SURPLUS_PROVIDERS` may narrow the comma-separated subscription allowlist;
it cannot make an excluded provider eligible.
Fractions are clamped to 0..1; other values are nonnegative; malformed/nonfinite
values use defaults. With no surplus, model choice and routing remain unchanged.

## Usage by job

`aiye-exec usage-by-job --days 1|7` reads local Claude and OpenCode usage and
shows the job window beside the account snapshot window. Cursor has no local
per-job session store: its job rows remain `unknown` with provenance
`cursor: account totals only, no per-job store`. A Cursor account total can
appear in `unattributed` only when the snapshot records the exact start and
end of the displayed job window. Older snapshots without window metadata show
`reconciliation: window mismatch` and no Cursor remainder. The account total
includes interactive Cursor use, so an unattributed balance is expected.

At job completion the hub inspects only that job's window, with five minutes
on either side. It opens Claude files or the OpenCode database only when their
modification time falls within that interval. Claude parses are cached by
path, modification time and size. A contradictory job ID and workspace leave
the record unattributed, even if just one job overlaps in time.

## New project repository
For a first code job, supply `new_repo: "short-lowercase-name"` in `submit-json` or MCP `executor_submit`, or `--new-repo short-lowercase-name` with `submit`. The hub creates a Git top-level checkout under `AIYE_PROJECTS_ROOT` (default `C:\projects`), with README, local AGENTS.md, a Proteus entry stub and one initial hub-authored commit. An existing checkout is reused. `aiye-exec repo-init short-lowercase-name` only initializes or reuses it and prints the path. Code jobs continue in isolated worktrees. The submit answer, saved spec and receipt include `repo` and `repo_state` (`created` or `reused`).

Validation does not create the checkout. Submission creates it after the ref, ecology, ticket and duplicate gates. Initialization builds and commits in a temporary sibling directory, then publishes the checkout under a per-name lock. If initialization fails, the temporary directory is removed and the same name can be retried. A pre-existing empty directory is refused as an occupied name; move or rename it explicitly before retrying. Junctions and symlinks in the projects root or destination are refused.

## Binding model guard and review reserve

`AIYE_MODEL_GUARD=off` restores advisory model-choice behavior, but never
disables the binding coding ceiling. Only the owner may set
`AIYE_CODING_CEILING=off` in the supervisor machine environment as an emergency
switch; job agents cannot change that environment. Otherwise an
implement/fix job on the premium rung is refused with
`PREMIUM_IMPLEMENTATION_REFUSED` unless the hub verifies a lower-rung job in the
same ticket/order that FAILED, failed hub tests, or received `rework`; the job
has a hub-computed surplus promotion with bonus >= 2.0; or the caller supplies
nonempty `owner_approved="<why>"`. The latter is stored on the job and emitted
as `MODEL_GUARD_OWNER_APPROVED`. Free text in `escalation_reason` alone is not
proof. Explicit model IDs and model tiers are both checked.

For `code-review` or `role=review`, auto routing starts with codex/codex2
`gpt-6-sol` ($10/M output), then Claude/Cursor Opus when Sol is blocked or
exhausted. `model_tier=premium` (`--model-tier premium`) or `extra_high: true`
(`--extra-high`) explicitly requests the extra-high route, starting at Astra;
an explicit `model=gpt-6-astra` also selects it for a named Codex agent.
After an author job, the hub compares market output prices in `models.json`
and raises the reviewer floor to the author's price, including Astra when
required. A cheaper reviewer is refused with `REVIEWER_WEAKER_THAN_AUTHOR`
unless the owner explicitly approves it; missing prices produce advice.
Exhausted pools are recorded in `routing.review_policy.exhausted`. Reserves are
per provider and per window (`routing_rules.json` `reserves`, default
`AIYE_RESERVE_MODE=per_window`): Claude's 5-hour window keeps 30% so the hub
stops starting new Claude work at 70% (the owner and the orchestrator share
that Team plan), Claude weekly is 10%, Codex/codex2 and everyone else stay at
7%. `AIYE_RESERVE_MODE=global` restores today's single 7% cutoff on every
window. `AIYE_RESERVE_TOP` still overrides every window in an emergency.
`owner_approved` does not override this headless-work cutoff or allow a
below-top review model while a top model is available. A queued job that
crosses the reserve is not cancelled: unlocked jobs are rerouted, locked jobs
wait with a visible reset time, and dependents keep waiting. Cancel only after
`AIYE_RESERVE_WAIT_HOURS` (default 8). A dashboard pin over its reserve yields
to the normal order and comes back when the pin has room. Usage readings go to
2 minutes when a window is at least 50% used or a job of that provider is
RUNNING; a RUNNING Claude job also adds an estimated burn from the
tokens-per-job table. `executor.py surplus` / `models` and the dashboard show
the active reserve per window. The owner still controls reserve use through
the pin/gate/dashboard block.

## Remote hosts (P1+P2)

Read-only, repository-less audits can be placed explicitly on a configured Windows SSH worker with
`submit --mode audit --host lenovo`. There is no automatic placement. The default `<runtime-root>/hosts.json`
is created on first use and can override the host's SSH user/key, expected hostname, MAC, last known IP,
CLI list, remote work directory, RAM floor, enabled state, and independent slot cap.

Resolution first verifies TCP/22 and `hostname` at `last_ip`, then checks the AORUS neighbor/ARP table for
the configured MAC, and finally performs a bounded parallel port-22 scan of local `/24` networks. A candidate
is accepted only when SSH reports the configured hostname; successful discovery updates `last_ip`. Discovery
and remote free-RAM readings are cached for 60 seconds. `aiye-exec hosts` shows readiness, address, discovery
method, free RAM, slots, and installed CLIs.

The hub uploads `worker.ps1` and the already-built task body to `<workdir>\jobs\<job-id>`. The detached worker
owns the CLI deadline and cancellation file, while the hub polls status and copies the final logs back into the
normal job folder. SSH loss does not kill the worker; the hub reconnects for up to five minutes before marking
the attempt `INTERRUPTED`. No local API keys or tokens are copied. Codex uses its read-only sandbox, Claude uses
plan mode with only `Read,Glob,Grep`, and OpenCode receives a deny-edit/deny-shell config.

Remote jobs use the host's own heavy-process cap and do not consume the local `total` pool; provider caps such
as the global Claude quota still apply across hosts. If an explicitly requested worker is not ready at launch,
the audit follows the unchanged local transport. Remote code, Git mirrors/worktrees, fetch-back, merge, and
deployment are intentionally not implemented; `--host` with `mode=code` fails with the P3 error.

## Self-watch every 20 minutes (2026-11-23, `watch.py`)

The hub controls its own executors without ChatGPT automations (at most hourly) or paid Desktop Commander access.
One supervisor thread (`watch.worker`) runs `watch.collect` every 20 min (read-only): supervisor heartbeat, ports 8765/8766,
stuck RUNNING jobs (silent > 30 min, over deadline), QUEUED > 60 min (jobs waiting on `--after` excluded), FAILED / TIMED_OUT /
INTERRUPTED in the last hour that the hub did not already retry, `SUSPECT_EMPTY` / `NO_CODE_DELIVERABLE` results. Exhausted provider limits are information only (`limits_exhausted` field and a line suffix): no anomaly, no notice.
- Summary: `<root>/state/watch/latest.json` (+ `latest.txt` one line, `journal-YYYY-MM-DD.jsonl`, `ALERT.txt` while anomalies exist).
- Read by ChatGPT: facade tool `executor_watch` (read-only), dashboard `http://127.0.0.1:8765/watch.json`, `executor.py watch --status`.
  `signal` is `CONTROL_NOT_RUNNING` when the summary is older than 40 min (computed by the reader, not trusted from the hub).
- Owner notice only for a NEW anomaly (again after 24 h if it persists): event `WATCH_ANOMALY`, `doctor` HUMAN lines, and the existing
  OpenClaw Telegram bot (`scripts/backup_alert_lib.py`).
  Permanent organ-health failures request a check on the watcher's next minute tick.
  `latest.json.notification` records confirmed `SENT` (with Telegram message ID), `FAILED`, `DISABLED` or `NOT_REQUIRED`.
  Only alerts actually included in a confirmed message are acknowledged; failed deliveries and remaining batches retry after five minutes.
  Queue age uses the original queued/created timestamp, not the last refresh of a changing error message.
- Off/on: `executor.py watch --set enabled=false` / `true`; Telegram only: `--set telegram=false`; thresholds in `<root>/state/watch/config.json`.
- `executor.py watch --once` collects live and prints (writes and sends nothing).

## Order reason and the one-folder guard (2026-11-25)
- `reason` / `reason_note` on `submit`, `submit-json`, `executor_submit`; soft `chat_reason_hint` advice and `stats` table by (source, reason): see `CALLER_PROTOCOL.md`, section "Why a chat sends work to the hub". Code: `chat_reason.py`, thresholds `chat_reason.json`, kill switch `AIYE_CHAT_REASON_HINT=off`.
- `host_exec` refuses commands that create new project folders / git worktrees under `C:\projects` (rule `ONE_PROJECT_ONE_DIR`): `dir_guard.py`, config `dir_guard.json` (`roots`, `hosts`, `allow_names`), kill switch `AIYE_DIR_GUARD=off`, preview `python dir_guard.py check "<cmd>"`.

## Host processes: executor_proc_* (2026-11-25)
- `executor_proc_start/read/send/stop/extend/list` (`host_procs.py`): long and interactive commands on the `host_exec` hosts; contract and chat rules in `CALLER_PROTOCOL.md`, section "Long and interactive commands on hosts". (`executor_host_list`/`executor_host_read` already existed with other meanings, hence the `proc` prefix.)
- A detached runner per process (`python host_procs.py --run <dir>`, started via WMI like the supervisor, survives a handover) spawns the command (local PowerShell, or `ssh <target>` for other hosts; runner and files stay on AORUS), merges stdout+stderr into `out.log` (5 MB cap), feeds `stdin.in`, enforces the deadline. State: `<root>/state/host-procs/<proc_id>/` (`meta.json`, `out.log`, `stdin.in`, `exit.json`, `stop.req`, `deadline`).
- Passive observation uses lane `observe` with the target proc_id as command. No process, queue slot or stdin. Read the returned watch ID and discard it to detach.
- Admission is separate from execution (ГИМ-46, 2026-12-18): lane `work` (default) has 32 places, lane `diag` 8 more of its own for short non-interactive checks (ttl <= 900 s). A full lane queues the start (`state: queued`, `running: true`, `queue_position`); it starts by itself oldest-first when a place frees (promotion in every `proc_*` call and the supervisor loop, under the cross-process lock `.admit.lock`); `executor_proc_stop` cancels a queued one without running it ("cancelled before start"); `queue_wait_s` (default 1800) ends it with "queue timeout"; `queue=false` keeps the immediate refusal (`reason: lane_full`).
- Limits: ttl 6 h default (<=6 h, extendable to 24 h total; counted from the real start), 32 concurrent in lane work + 8 in lane diag, 5 MB output. `host_procs.gc()` (supervisor loop and every tool call) removes finished processes 2 h after the end. Same guard as `host_exec` (`host_relay_hub_tools.guard_refusal`, also over stdin). Tests: `python -m unittest test_host_procs` (real runners on AORUS).

## Warm facade dispatch (2026-12-18)

ChatGPT's `hub_call`/`hub_read`/`hub_host_exec` used to start `remote_dispatch.py` as a fresh Python process per call (2.0-2.5 s of start + `import mcp_server`; p99 of host_exec hit the chat's ~45 s cut). Now the supervisor keeps a pool of `AIYE_WARM_SLOTS` (default 3) long-lived workers (`warm_dispatch.py --slot N`) with `mcp_server` already imported; `remote_dispatch.py` is a thin client that asks one over 127.0.0.1 (random port + token in `<root>/warm/slot-N.json`, owner-only file).

* A worker runs ONE call at a time (caller identity and the dispatch clock live in the process environment); concurrent chats use other slots. No free worker, no worker, code changed on disk, bad token -> the client runs the call the old way in its own fresh process (`AIYE_WARM_DISABLE=1` forces that).
* A call a worker has ACCEPTED is never re-run elsewhere: a worker lost mid-call gives `status: UNCERTAIN`; a call over 110 s gives the old timeout answer and the worker kills itself (the old path killed its subprocess).
* Fresh code: a worker watches the mtime of every module it loaded (and `remote_dispatch.py`); on change it declines the next call (the client falls back) and restarts. Workers also restart after ~30 min. `executor.py restart` restarts the pool. The supervisor pings workers every 20 s and respawns dead or unresponsive ones (events `WARM_WORKER_*`).
* Long `host_exec` still goes to the detached `host_exec_worker.py`.
* `remote/calls.jsonl` rows carry `warm: true|false`. Rollback: `git revert` the commits and `executor.py restart`, or set `AIYE_WARM_SLOTS=0`.

## Module index (2026-12-23, SW-HUB-008)

The runtime modules this README describes, one entry each. `test_readme_module_index.py` keeps the list true in
both directions: a listed module must exist in this folder and say what it does, and a module the README mentions
anywhere else must be listed here. The list continues the one of SW-HUB-003 and adds the modules that appeared
since then (2026-12-18): the bug-report inbox, the warm dispatcher and its detached worker, the provider
cooldown, the MAI endpoint and the server dependency guard.

- `backlog_watcher.py` — scans `backlogs/*.md` for items whose status is READY and turns each of them into a hub
  order. It runs inside the supervisor tick (no second daemon) and is idempotent: an item that already carries a
  job id is skipped (`test_backlog_watcher.py`).
- `bugreports.py` — the bug-report inbox: one client call writes one JSON file under `<root>/bugreports/<yyyy-mm-dd>/`,
  and working a report happens only on the owner's command (`aiye-exec doctor review <bug_id>`), with a token cap
  and at most two attempts. Nothing here starts by itself: no tick, no cron, no sweep (`test_bugreports.py`).
- `chat_reason.py` — the soft "why does a chat send work to the hub" rule: it reads the order's `reason` and
  `source` and adds a `chat_reason_hint` to a small order that would run on a paid provider. It never refuses a
  job; thresholds live in `chat_reason.json`, kill switch `AIYE_CHAT_REASON_HINT=off` (`test_chat_reason.py`).
- `dir_guard.py` — the owner's ONE_PROJECT_ONE_DIR rule as a static scan of the command text: a `host_exec`
  command that would create a new first-level folder under a guarded root is refused with
  `rule: ONE_PROJECT_ONE_DIR` instead of running (`test_dir_guard.py`).
- `direct.py` — answer-only runs straight against a provider API: no CLI agent, and no ecology handoff either
  (`test_direct.py`).
- `ecology_cold_entry.py` — builds the bounded ecology cold-entry block prepended to every agent task body
  (`test_ecology_cold_entry.py`).
- `executor.py` — the hub CLI itself (`submit`, `show`, `list`, `cancel`, `route`, `models`, `surplus`, `watch`)
  and the supervisor it starts (`test_executor.py`).
- `host_exec_worker.py` — the detached worker of one `host_exec` call: it outlives the short-lived facade
  process, runs the command with the hub's deadline and always writes the terminal receipt, so a long command no
  longer ends as `STARTED_NO_RESULT` (`test_host_exec_receipt.py`).
- `host_procs.py` — long and interactive commands on the hub's hosts (`executor_proc_start/read/send/stop/extend/list`):
  a detached runner per process, output in `out.log`, input in `stdin.in`, and two admission lanes (`work`, `diag`)
  that queue instead of refusing (`test_host_procs.py`).
- `loop_engine.py` — the declarative loop engine (trigger / step / check / feed / stop / climb / escalate). One JSONL
  row per round under `<root>/state/loops/<loop_id>/`; B18 (until-green, `pipeline.spawn_fix`) is its first instance,
  and `AIYE_LOOPS=off` switches the whole thing off (`test_loop_engine.py`).
- `loop_results.py` — read-only loop summaries for the dashboard: `view()` counts the phases of the strict loops in
  `<root>/state/loops/<kind>-<order>.json` and lists the newest ones, while `silence_seconds()` / `is_stalled()` tell
  a job whose logs stopped growing (600 s by default, `AIYE_STALL_AFTER_SECONDS`) from a merely slow one. It never
  raises (`test_loop_results.py`).
- `mai_endpoint.py` — the MAI base URL and CA choice in one place: `AIYE_MAI_BASE_URL`, then one line in
  `<root>/state/mai_base_url.txt` (the RU-exit proxy switch), then the direct URL.
- `mcp_server.py` — the `aiye-executor` MCP server that OpenClaw and Hestia call: the same queue, the same
  supervisor (`test_mcp_remote_live.py`).
- `provider_cooldown.py` — the short memory of a provider that just failed for the provider's own reason (network
  or auth): `<root>/state/provider_cooldown.json` holds the until-ts and the reason, routing reads it through
  `executor.not_ready_providers`, and the owner clears it with `aorus-llm provider clear <name>`
  (`test_provider_cooldown.py`).
- `qwen4_gateway.py` — OpenClaw's door to the local Qwen4: a thin OpenAI-compatible gateway on 127.0.0.1:8793 that
  loads the server on demand, keeps two 64k slots over one model and tells apart maintenance, busy, unknown-slot
  and queue states instead of refusing everything (`test_qwen4_gateway.py`).
- `remote_dispatch.py` — the client of the remote MCP facade: it asks a warm worker for the call and falls back to
  a fresh process when no worker answers, so a call always runs the code as it is on disk right now
  (`test_remote_dispatch_unicode.py`).
- `run_tests_parallel.py` — the hub's own unit-test runner, one interpreter per test module and one merged summary;
  it is what `.aiye/pipeline.json` runs (`test_run_tests_parallel.py`).
- `server_dependency_guard.py` — provider-independent check of the declared server topology before a deploy,
  cutover, failover, restart or install order runs: it reads the allowed hosts from the owner policy and refuses a
  host that is not declared (`test_server_dependency_guard.py`).
- `sleepwalk.py` — the sleepwalk rule as a pure function (`decide()`): the hub starts a run of unfinished project
  work when a provider's limit would otherwise expire unused. It is one more cycle of the supervisor's evolution
  worker, not a second daemon. The decision journal is `<root>/state/sleepwalk/journal-YYYY-MM-DD.jsonl`, the
  per-project queue is a `backlogs/sleepwalk-queue.md` file with `- [ ] KEY-001 | title | details` lines, and a run
  ends in its own branch and a ready PR — never a merge. The owner's switch is the panel's `/api/sleepwalk` (on by
  default; `live: false` is the dry run) (`test_sleepwalk.py`).
- `top_gate.py` — records the evidence-only signals for whether a job deserves the TOP model rung; it never changes
  routing by itself (`test_top_gate.py`).
- `tyumgu_agent.py` — the hub-native mini agent for small coding units: its own seven tools, compacted history
  (`test_tyumgu_agent.py`).
- `tyumgu_bench.py` — the measurement harness that agent loop was sized against: seven small deterministic coding
  units (`test_tyumgu_bench.py`).
- `tyumgu_proxy.py` — the local adapter that holds the TyumGU bearer token and the owner's gate, and that bounds
  the concurrent upstream forwards (`test_tyumgu_proxy.py`).
- `tyumgu_queue.py` — the read-only queue-stats read and the `may_dispatch()` gate built on it: a busy queue holds
  a job back, it never fails one (`test_tyumgu_queue.py`).
- `warm_dispatch.py` — the warm dispatcher of the ChatGPT facade: the supervisor keeps a pool of long-lived workers
  with the MCP server already imported, so a call does not pay the ~2 s of Python start plus import; a worker whose
  code changed on disk declines the call and the client falls back to a fresh process (`test_warm_dispatch.py`).
- `watch.py` — the hub's own 20-minute self-watch (heartbeat, ports, stuck jobs, recent failures); the summary is
  `<root>/state/watch/latest.json` (`test_watch.py`).
- `windows_shell.py` — the canonical PowerShell path (`pwsh.exe` / `powershell.exe`, not the WindowsApps stub) that
  Windows Codex jobs get (`test_windows_shell.py`).
- `worktree_janitor.py` — the bounded cleanup of finished job worktrees: a dry run by default, `--apply` removes and
  writes the evidence (`test_worktree_janitor.py`).
