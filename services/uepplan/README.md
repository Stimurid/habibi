# USER-EFFORT-PREDICTIVE-PLANNING-001 — experimental v0.1

Working local prototype of a pre-action planner. It compares communication, delegation,
Git reuse, existing tools, reusable-tool construction, and a physical path before it
recommends the next move. It is stdlib-only, local, recommendation-only by default,
tamper-evident, and can be disabled in configuration.

This is not a global queue and does not invent a flow score. The Academy officer,
fresh-GPT mount, and global-queue hooks are explicitly `UNWIRED` in every decision.

## Why this location

The initial workspace was empty and not a Git checkout. The nearest implementation,
`C:\projects\aorus-ecosystem`, already had unrelated uncommitted changes in the local
executor and budget surfaces. Editing it would risk other agents' work. This prototype
therefore lives in its own folder and only produces an integration contract.

Nearest reusable implementations inspected:

- `aorus-ecosystem/services/aiye-local-executor`: provider routing, shared budget
  pressure, queue/dependency execution, diagnostics, and receipts. Reuse later as the
  delegation executor; do not build another global queue.
- `hephaestus-runtime/packages/dialogue`: event-sourced human gates, decision debt,
  authorization, and resumable materialization. Adapt its human-authority pattern.
- `head-projectg-codex-kairoskopion`: decision log surface and evidence/UNKNOWN data
  conventions. Reuse the trace presentation pattern.
- Projectf is a target educational runtime with protected API/template surfaces; it is
  not the right home for the generic planning core.

The missing shared capability was an evidence-bounded comparison across different
action mechanisms before user work or an expensive step is started.

## Decision method

The planner does **not** add arbitrary weighted scores.

1. Hard gates reject missing/denied permission, unsafe/unviable paths, quality below
   acceptance, loss of required meaningful user roles, and reusable tools without a
   registered asset plus a multi-use horizon.
2. Every cost is a range with unit, source, and confidence: time to result, money,
   user attention, manual actions, context switches, setup, maintenance, and risk.
3. A choice may win by strict interval Pareto dominance. Overlapping ranges are not
   silently treated as precise numbers.
4. If several feasible choices remain, only the task's explicit first priority may
   break the tie, and only when one interval is wholly better than all others.
5. Otherwise the planner abstains. A bounded research action may be recommended from
   one shared configurable reserve (default 10%); that reserve is not automatically
   spent and is not recreated for every child.

Mechanism coverage is diagnostic by default. A task may explicitly require selected
mechanisms through `acceptance.required_mechanisms`; only then can missing coverage block
selection. This permits a genuine fast path without invented placeholder alternatives.

Every cost dimension has an explicit task-level unit contract. Alternatives, hard
limits, research costs, and budget state must use exactly those units. The prototype
does not convert currencies or time units. Incompatible units make the input invalid.
Optional `acceptance.hard_limits` are applied to the main route before selection.

The reserve has a persistent idempotent reservation ledger. Sibling jobs share one root
scope and a restart replay of the same reservation cannot charge it twice. A consumed
reservation returns `ALREADY_CONSUMED`; this is not a claim of idempotent research
execution. The state file is fsynced before replace. Windows directory-level crash
durability is not claimed.

Scenario forecasts are fixture inputs, not measurements. The only measured v0.1 action
is the sandbox copy; its elapsed time and hashes are recorded as facts. Forecast savings
against an unexecuted baseline are labelled `forecast_only_not_measured_savings`.

## Input contract

JSON requires:

- `task_id`, desired `outcome`, and `acceptance` (quality floor, meaningful user roles,
  optional ordered priorities, optional required mechanisms, and explicit hard limits);
- a complete `unit_contract` for all cost dimensions;
- current plan/progress, confirmed capabilities and permissions;
- `budget_context` with a stable root scope, original budget, and already spent research;
- executors/tools/donors, dependencies, and shared remaining budget;
- optional `research_reserve.fraction` (0–1, default 0.10);
- alternatives covering the six required mechanisms;
- for every alternative: viability, permission, safety, quality range, actor/next move,
  verification/fallback, user-participation contract, evidence, and all eight cost
  ranges with units, source, and confidence;
- reusable-tool alternatives additionally declare asset id, registration, expected
  uses, verified reuse count, and whether horizon costs are included.

Evidence timestamps must be timezone-aware ISO-8601. Without an explicit
`planning_time` plus `evidence_max_age_seconds`, evidence is labelled snapshot-only and
does not claim runtime freshness. When a freshness window is supplied, stale access,
permission, safety, or viability evidence becomes unknown and cannot pass a hard gate.

See [`scenarios/delegation.json`](scenarios/delegation.json) for a full example.

## Output contract

Each decision contains schema/version, invocation and task ids, hook, status
(`RECOMMEND`, `RESEARCH`, `ABSTAIN`, or `INVALID_INPUT`), selected move and actor,
basis, forecast ranges, verification and fallback, material rejected alternatives,
unknowns, needed approvals, mechanism coverage, shared reserve state, baseline forecast,
decision hash, and explicit unwired surfaces.

The JSONL ledger records `PLANNER_INVOKED`, `DECISION_RECORDED`, and—only for an
explicit safe action—`ACTION_EXECUTED`. Each event points to the previous hash.

## Run

From this directory with Python 3.11+:

```powershell
python -m unittest discover -s tests -v
python -m uepplan plan scenarios\flash_drive.json --out artifacts\flash.json
python -m uepplan adapter scenarios\delegation.json --config adapter_config.json
# Expected refusal: checked-in policy keeps explicit execution disabled.
python -m uepplan adapter scenarios\delegation.json --config adapter_config.json --execute-safe
python -m uepplan verify-ledger state\decision_log.jsonl
```

The checked-in configuration disables execution. The adapter never executes unless
`--execute-safe` is passed and a separately reviewed configuration allows it,
the planner has a confident permitted selection, and the action is the sole v0.1
allowlisted operation (`local_copy`) with both paths inside `sandbox_root`. Set
`"enabled": false` (example: `adapter_config.disabled.json`) to turn it off.
Absolute paths, traversal, symlinks, junctions/reparse points, post-plan action changes,
and destination overwrite are refused.

Execution re-runs the planner and all hard gates, requires the planned source SHA-256,
uses atomic `O_EXCL` destination creation, and records a stable operation id with
`ACTION_STARTED` before the side effect. Any existing operation trace blocks automatic
replay. `ACTION_UNCERTAIN` means manual reconciliation is required. This is still not a
hardened Windows file broker: parent-directory replacement remains a handle-relative
TOCTOU boundary, so execution stays disabled by default.

Regenerate committed scenario JSON from the typed fixture builders:

```powershell
python scripts\materialize_scenarios.py
```

## Covered acceptance scenarios

- flash drive in 4–7 minutes vs a 120–240 minute download; absent media changes choice;
- audited fitting Git donor vs scratch; blocked donor changes choice;
- available executor vs asking the user to run shell; denied permission changes choice;
- registered reusable “shovel” for a repeated horizon and verified second use; direct
  action for a one-off where payback does not exist;
- assisted human domain decision wins over automation that removes meaningful agency;
- unknown permission/safety produces `ABSTAIN`, not false confidence;
- a three-minute probe fits an optional shared 10% time reserve and produces `RESEARCH`.

These numeric ranges are deliberately labelled scenario evidence. Replace them with
observations when wiring a real surface.

## Integration next step

Add a read-only `executor_recommend_action` hook to `aiye-local-executor` before submit
and before user shell instructions. Map its existing provider readiness, budget, queue,
and receipt fields into this contract; store the planner decision id in the executor
receipt. Do not replace its queue. Require reviewed authority before wiring Academy or
fresh-GPT surfaces.

See `ADVERSARIAL_REVIEW.md`, `A_M_ACCEPTANCE_MATRIX.md`, and `REUSE_ADAPT_GAP.md` for
the independent-review surface and the measured/fixture/untested split.

