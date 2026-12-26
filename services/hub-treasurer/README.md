# Hub treasurer - "Harpagon" (HUB-TREASURER-001, phases 0+1)

A standing cost-watch over the AIYE hub: it looks for waste in the hub's own job/evolution/order
folders and, within a narrow authority ladder, stops the one kind of waste it is allowed to stop
by itself. Built after 2026-10-25/26, when the hub's own self-repair loop burned 21.2M tokens in
24h (15 evolution cases x 3 repair cycles, one free-tier model with zero successes) and the owner
noticed before the system did - token accounting was blind for six providers because the ledger
only ever learned tokens from Codex's own "tokens used" line.

## What it is not

Not a model. Not a second dispatcher. Not a gatekeeper of accounts, money, gates or provider
blocks. It never imports a model client, never makes a network call, never spends a token - a
tick only reads local JSON/JSONL files under the hub's own `--root` and writes small state files
of its own under `<root>/treasurer/`. A broken detector is logged and skipped, not raised; a
missing or corrupt state/config/class_pause file is always treated as "nothing to report", never
as a reason to stop.

## Authority ladder (owner decision 2026-10-26)

**L2 is authorised.** Harpagon may automatically pause a **background** job class (today: only
`AIYE_EVOLUTION`, see `treasurer.json`'s `background_classes`) for a TTL (`pause.ttl_hours`,
default 2h). If the condition still holds when the TTL expires it re-pauses itself, bounded by
`pause.max_repauses` (default 2, i.e. 3 pause windows total), then **stops pausing** and leaves a
`HUMAN:` escalation instead - it never pauses indefinitely by itself.

It may **never** touch: gates, provider blocks, interactive owner work, an explicit HESTIA call,
accounts, money, or data deletion. A huge spend by `CLAUDE_CODE`, a `CHATGPT` line, `HESTIA`, or
any client not listed in `background_classes` only ever produces an **alert**, never a pause -
this is enforced structurally (`treasurer._apply_pause` refuses any class not in
`background_classes`, and `detect_safety_exemption` never sets the `pause_class` action), not by
convention.

Notification channel for phase 0/1: the dashboard's compact "Гарпагон" pill and a `HUMAN:` line
in `executor.py doctor`. Nothing is sent anywhere else yet.

## The six detectors

Each tick runs all six; a failure in one never stops the others (`tick()` wraps every detector
call and only records the exception).

1. **`evolution_burn`** - a background class's tokens-this-hour (summed from `receipt.json`,
   same convention as `line_tokens.py`: measured input+output, falling back to the CLI-printed
   figure) against `max(3x its 7-day hourly median, a configured floor)`. Over threshold -> a
   `high` alert naming the top contributing case/ticket and model, and (only for background
   classes) a `pause_class` action.
2. **`safety_exemption`** - the same burn check, run instead over `safety_exempt_clients`
   (`CLAUDE_CODE`, `CHATGPT`, `HESTIA`). Always alert-only; the detector never emits a pause
   action for these clients.
3. **`blind_accounting`** - a provider with finished jobs in the last `window_hours` (default 6)
   but zero measured tokens across them, excluding `known_blind_clients` (`claude`, `cursor` -
   already a documented, expected gap, not a bug: see `dashboard.html`'s own note). Fires once
   per calendar day per provider (de-duplicated in `state.json`).
4. **`duplicate_orders`** - two orders (`<root>/orders/od-*.json`) for the same ticket created
   within `duplicates.window_minutes` (default 10) of each other. Names both order ids; each pair
   fires once (de-duplicated in `state.json`).
5. **`exhausted_repairs`** - an evolution case that reached `NEEDS_REVIEW` via
   `evolution_cycle.py`'s own `three_repair_attempts_exhausted` reason within the last
   `window_hours` (default 24): a waste signal independent of any single hour's burn rate (this
   is exactly the "15 cases x 3 cycles, mostly on a model with zero successes" pattern from the
   incident). Fires once per case.
6. **`watcher_cost`** - Harpagon's own tick time against `watcher_cost.max_tick_seconds`
   (default 5s). A treasurer that silently becomes slow is itself hub overhead.

## Files

- `treasurer.py` - the whole engine + CLI (`tick`, `status`, `digest`, `release`, `pause`).
- `treasurer.json` - static config (thresholds, background/safety-exempt classes, TTLs).
  Missing or corrupt -> hard-coded defaults in `treasurer.py` (`DEFAULT_CONFIG`) apply.
- `test_treasurer.py` - unit tests per detector/lifecycle/safety-invariant, plus a synthetic
  replay of the 2026-10-25/26 incident shape (the real jobs folder was not readable from the
  isolated session that built this; see the module docstring and the handoff's OPEN QUESTIONS).
- `<root>/treasurer/state.json`, `class_pause.json`, `alerts.jsonl` - runtime state, created on
  first tick. Not checked into git; `<root>` is the hub's own data root
  (`AIYE_EXECUTOR_ROOT`, default `C:\AI\llm\aiye-executor`), same convention as `executor.py`.

## CLI

```
python treasurer.py tick                      # run all six detectors once, apply pause lifecycle
python treasurer.py status                    # read-only: current pauses, recent alerts, HUMAN: lines
python treasurer.py digest                    # 24h summary of alerts by detector
python treasurer.py release AIYE_EVOLUTION --by "owner"
python treasurer.py pause AIYE_EVOLUTION --hours 2 --by "owner"   # only background classes
```

`status` and `digest` never run a tick themselves - only `tick` does, and only `tick` (or the
owner commands) ever writes `class_pause.json`.

## Hooks into `services/aiye-local-executor` (small, deliberately decoupled)

- `evolution_cycle.py`: one isolated call at the start of `tick()`
  (`_treasurer_dispatch_allowed`) reads `<root>/treasurer/class_pause.json` for `CLIENT`
  (`AIYE_EVOLUTION`) directly - no import of this package, so a problem here can never break the
  evolution loop. When paused, existing cases still advance; no new investigation/repair job is
  dispatched.
- `executor.py submit()`: a backstop refusal (`PAUSED_BY_TREASURER`) for any job whose `client`
  is currently paused, same direct-file-read pattern (`_treasurer_paused`). Since only background
  classes can ever appear in `class_pause.json` (enforced in `treasurer.py`, not here), this can
  never catch a safety-exempt or ordinary client.
- `dashboard.py` / `dashboard.html`: a defensive `_treasurer()` block (same try/except pattern as
  `_line_tokens`) and one compact header pill, hidden when there is nothing to report.
- `executor.py doctor`: Harpagon's `HUMAN:` lines (active pauses, escalations, unresolved standing
  items) are appended to the existing `warnings` list.

## Running it for real (not done by this change)

`install-task.ps1` registers a Windows Scheduled Task that runs `treasurer.py tick` on an
interval. It was written but **not executed** as part of this change (see the handoff report) -
the owner decides when to turn the watcher on for real.

## Known limitations (phase 0/1, documented rather than silently assumed)

- Token figures come only from finished jobs' `receipt.json` (no mid-flight accounting for a
  still-running job), the same limitation `line_tokens.py` already has.
- `blind_accounting` only looks at jobs already in `<root>/jobs`, not external per-provider usage
  stores (Claude's own session JSONL, the opencode sqlite db) - those require paths outside this
  service's own root and are out of scope for phase 0/1.
- Six detectors were designed from the order brief's usage scenarios and the Background section,
  not from the spec Google Doc's own section 5 (that document could not be fetched in the session
  that built this - see OPEN QUESTIONS in the handoff report). If the real section 5 names a
  different six, treat this file and `treasurer.py`'s module docstring as the record of what was
  actually built and reconcile against the doc separately.
