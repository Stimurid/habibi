# AIYE Hub Evolution Cycle v1 — owner implementation contract (2026-10-12)

## Architecture and authority
Existing control plane: `services/aiye-local-executor/executor.py`, one supervisor, one job queue.
Two independent flows: (A) WorkItem execution/recovery; (B) evolution from incident evidence.
A failure/decline by model A is a local observation; it does not become a universal veto on the task.
Source code, test results and committed SHAs remain Git evidence. AIYE, Proteus and Archivarius
retain their different authorities; a candidate claim is not a change in actor-global canon.

## Runtime stages
`OBSERVED -> TRIAGED -> INVESTIGATING -> REPAIR_PROPOSED -> REPAIR_RUNNING ->
 VERIFYING -> VERIFIED_CANDIDATE -> ADMISSION_PENDING -> ADMITTED`.

Branches: `NEEDS_AUTHORITY`, `ROUTING_LEARNING`, `NEEDS_REVIEW`, `REWORK`,
`PROTEUS_PENDING`, `LEARNED_NO_REPAIR`. A cause is a hypothesis until independently tested.
The evolution worker is a separate daemon thread, runs a bounded `tick` every 30 seconds,
and does not block the queue or terminal receipts. It checks memory before dispatching
another inference job. The active worker is an ordinary CLI job submitted through the
existing hub, never a second scheduler. Recursive evolution of its own jobs is suppressed.

## Evidence
`<executor-root>/evolution/cases/ev-*.json` — atomic per-case state and complete transitions.
`<executor-root>/evolution/events/YYYY-MM-DD.jsonl` — append-only transition record.
The source event records job ID, model, agent, role, original ticket, attempt, class and
bounded hypotheses, not raw prompts, cookies, exception/log tails or secrets.

Worker investigation uses bounded, schema-checked JSON and must be treated as
`MODEL_HYPOTHESIS`. Automated code repair targets only the explicitly configured
AORUS Hub repository and always creates an isolated worktree. Other project/organ
repairs require their owner/authority. A repair is not accepted just because the CLI
process exits zero; it requires a committed clean diff limited to the Hub's paths and
independently executed tests. Incomplete/dirty work is `REWORK`, not lost or certified.

## Durable return and acceptance
After verification, `proteus.world.classify_and_route(scope=ENTITY,status=unknown)`
writes a candidate claim for `entity.service.aiye_local_executor`.
`proteus.world.reconcile_entity` emits the Archivarius-compatible local bridge view;
`WorldStore.mount` reads the claim back. A verified, read-back candidate is
`ADMISSION_PENDING`, **not** a deployed/accepted body or current canon.
An owner-authorized admission additionally verifies the exact tested SHA in live source
ancestry, routes a current ENTITY decision via Proteus and checks its readback.
The local Archivarius bridge is not evidence of a separately invoked live Archivarius.
A full Drive mirror or cross-host independent readback needs separate proof; failure is
recorded as an unresolved transport gap, never as success.

## Operators
```powershell
python services/aiye-local-executor/executor.py evolution list
python services/aiye-local-executor/executor.py evolution tick --no-dispatch
python services/aiye-local-executor/executor.py evolution tick
python services/aiye-local-executor/executor.py evolution admit ev-... --verified-sha SHA --owner-approved
```

Tests (isolated working copy):
```powershell
python -m unittest test_evolution_cycle test_hub_fallback test_executor test_diagnose test_code_deliverable test_semantic_gate test_ecology_preflight test_ecology_cold_entry test_publication_manifest
```

## Spend limits (owner 2026-10-26, HUB-EVOLUTION-BUDGET-001)
Hard cap on self-repair spend. Numbers live in `evolution_limits.json`; the cycle
keeps the existing release gates below.

- **C — cheap or free empty output is not a hub bug.** `suspect_empty` and
  `no_code_deliverable` from a cheap-rung model, an OpenRouter job, or a `:free`
  model id skip investigation and repair. The case goes `ROUTING_LEARNING` →
  `LEARNED_RECORDED` so the routing record is still written. The same classes
  from a paid top/standard rung (for example Codex `gpt-5.6-sol`) still enter
  the bounded cycle.
- **A — 1M tokens per case per day.** If the source job plus the case's
  `HUB-EVO-*` jobs (and their retries) already used
  `tokens_per_case_per_day` in the last 24 h, the cycle does not dispatch
  another investigation or repair. Phase `NEEDS_REVIEW`, reason
  `case_token_budget_exhausted`. After 24 h, an owner retry may continue.
- **B — two repair attempts, then the owner.** A third repair job is never
  created. After the second failed attempt the case is `NEEDS_REVIEW`
  (`two_repair_attempts_exhausted`), an `EVOLUTION_NEEDS_OWNER` event is
  written, and `doctor` prints a `HUMAN:` line. A failed repair attempt does
  not hop to other providers: `AIYE_EVOLUTION` jobs skip the executor
  autorepair chain (exactly one repair job per attempt). Legacy cases with
  `three_repair_attempts_exhausted` stay owner-only.

## Case deduplication (owner 2026-10-26, HUB-EVOLUTION-BUDGET-001 rework)
`observe()` no longer opens a case per failed job. A failure is grouped by its source
ticket (or by `client`, for a job that carries no ticket) and its failure class. If a
case for that same key was created inside the last 24 h, the new failure is appended to
it as an `observations` entry (`job_id`, `at`, `outcome`) and `observation_count` is
bumped; no new case, and the existing case's phase and in-flight job are untouched — a
case already `NEEDS_REVIEW` stays `NEEDS_REVIEW`, nothing is (re)triaged or dispatched.
A failure outside the 24 h window, of a different class, or of a different ticket/client
opens its own case as before. Cases written before this change have no `dedup_key` and
are never matched against; they are read and advanced exactly as before.
HESTIA-QWEN-CYCLE-001 is the motivating incident: 30 cases opened in a day for one
flapping ticket, 550 cases ever, 3 verified.

One case, several observations, still needs several learning records: `ROUTING_LEARNING` /
`LEARNED_NO_REPAIR` / `EVENT_PENDING` write ONE Proteus claim per advance() call, for the
oldest observation not yet in `recorded_job_ids`. If the case still holds an observation
without a record, it stays/returns to `ROUTING_LEARNING` (`additional_observation_pending`)
instead of moving on to `LEARNED_RECORDED`. A new failure of the same ticket/class that
arrives after a case already reached `LEARNED_RECORDED` reopens it to `ROUTING_LEARNING`
(`new_observation_pending`) so that failure gets its own record too, instead of being
appended silently to a case nothing will ever look at again.

## Explicit release gates
- Independent tests in AORUS worktree, exact SHA and negative cases.
- Confirm no unrelated active jobs before replacing/restarting the live supervisor.
- Do not deploy a branch merely because a coding agent says SUCCEEDED.
- Human/authority-owned canon, permissions and production mutation still require their gate.
- Publish patch and verdict to issue #9 in OWNER/aorus-ecosystem; existing unrelated
  GitHub CI checkout issue #6 must not be hidden by a claimed CI green.

## Owner view and decisions (2026-10-13, `repair_review.py`, dashboard block "Ремонты хаба")
The cycle used to run in the dark. The dashboard now lists every open case: READY (ADMISSION_PENDING: branch passed the independent tests and was read back
into Proteus; buttons **принять (слить)** / **откатить**, each needs a second click), ATTENTION (NEEDS_REVIEW / NEEDS_AUTHORITY) and WORKING.
MERGE = `git merge --no-ff <verified sha>` into the hub repo on main (refused: other branch, unclean merge, uncommitted changes to the same files), then an
orderly `stop.request` once nothing runs (the watchdog restarts the supervisor within 3 minutes), then `finish()` closes the case through `admit()`.
REJECT = the case is closed as OWNER_REJECTED, git is not touched, the branch stays for the record. Not built yet: reverting an already merged repair.
