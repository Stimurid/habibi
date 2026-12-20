# Status — 2026-10-11

State: **local experimental vertical slice complete and adversarially verified**.

## Implemented

- Input validation and six-mechanism coverage check.
- Evidence ranges with sources/confidence; no weighted-sum score.
- Permission/safety/quality/meaningful-participation hard gates.
- Pareto or explicit-priority interval selection and honest abstention.
- Optional shared research reserve, default 10%, never auto-spent.
- Reuse payback/registration guard and second-use fixture.
- Baseline forecast label that forbids claiming unmeasured savings.
- Hash-chained JSONL decision/outcome ledger.
- Persistent shared research-budget reservations across children and restarts.
- Disable switch and recommendation-only adapter mode.
- Plan/action hash binding plus sandbox-only `local_copy` with SHA-256 verification.

## Verification

- `python -m unittest discover -s tests -v`: **45 passed, 2 skipped**.
- Real Windows junction/reparse escape check: passed.
- Real two-process reservation race and crashed-lock-owner recovery: passed.
- Competing destination writer preserved its file under atomic no-clobber: passed.
- Ordinary and dangling symlink creation: skipped because the account lacks symlink privilege.
- Twelve decision artifacts materialized under `artifacts/decisions/`.
- Recommendation-only adapter produced no action.
- Explicit safe action: **VERIFIED**, source/destination SHA-256 identical,
  user actions actual = 0, user switches actual = 0.
- `python -m uepplan verify-ledger state/decision_log.jsonl`:
  `valid_hash_chain = true`.

## Boundaries

- `academy_officer`, `fresh_gpt_mount`, and `global_queue` are `UNWIRED`.
- No live queue, daemon, provider, network, credential, global instruction, PR, merge,
  deploy, or publication was changed.
- No private memory was copied into the prototype. A read attempt through the remote
  connector was rejected by its data-transfer policy and was not bypassed.
- Scenario estimates are not empirical claims. Only the sandbox execution is measured.
- A–M closure is not claimed; see `A_M_ACCEPTANCE_MATRIX.md`.
- Checked-in execution capability is off. Windows handle-based TOCTOU hardening and
  directory-level crash durability are not claimed.
- Fast path without fictitious mechanisms, incompatible units, hard route limits,
  malformed timestamps, snapshot-only evidence, and stale-access evidence are covered.

