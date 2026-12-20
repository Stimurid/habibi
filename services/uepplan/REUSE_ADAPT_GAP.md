# REUSE / ADAPT / GAP

## REUSE

- `C:\projects\aorus-ecosystem\services\aiye-local-executor`: existing queue,
  dependency scheduling, provider readiness, budget pressure, failure diagnosis, and
  terminal receipt. It must remain the executor and global queue authority.
- `C:\projects\hephaestus-runtime\packages\dialogue`: human authorization,
  event-sourced decisions, decision debt, and resumability patterns.
- `C:\projects\head-projectg-codex-kairoskopion`: decision-log presentation and
  evidence/UNKNOWN conventions.

## ADAPT

- Add a read-only pre-submit hook to AIYE executor instead of another scheduler.
- Put this decision id and alternative hash into the existing executor receipt.
- Translate executor readiness and budget observations into sourced alternative fields.
- Use Hephaestus-style human gates when a meaningful domain decision must remain human.

## GAP

No inspected component compares fundamentally different action mechanisms before work:
communication, delegation, Git reuse, existing tool, reusable tool, and physical path,
while carrying user attention/actions/switches plus setup, maintenance, risk, quality,
future horizon, evidence, and uncertainty.

## Why an isolated package first

This is not a claim that a second production planner is needed. `aiye-local-executor`
routes *which model executes an already chosen job*; Hephaestus plans a domain-specific
materialization dialogue; Kairoskopion plans publication work. None is a generic
pre-action mechanism comparator. The nearest executor checkout was also dirty with
other agents' changes. A stdlib-only isolated experiment makes the missing contract and
failure behavior reviewable without mutating queue/daemon/runtime authority. The next
step is an adapter into the existing executor; this package must not become a parallel
global queue.

