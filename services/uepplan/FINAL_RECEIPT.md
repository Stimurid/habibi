# Local execution receipt

- Task: `USER-EFFORT-PREDICTIVE-PLANNING-001`
- Version: `0.1.0-experimental`
- Date: `2026-10-11` (UTC)
- Location: `C:\Users\<user>\Documents\Codex\2026-10-11\task\user-effort-predictive-planning-001`
- Local branch: `feature/user-effort-predictive-planning-001`
- Initial commit: `a4e1980` (local only; not pushed)
- Adversarial hardening commit: `7939f71` (local only; not pushed)
- Complete numeric/provenance validation commit: `1263722` (local only; not pushed)
- Fail-closed execution/budget recovery commit: `1890e10` (local only; not pushed)
- Final recommendation-contract commit: `c760309` (local only; not pushed)
- Mode: local-only, no publication/deploy

## Evidence

- Unit/scenario/safety/adversarial tests: **45 passed, 0 failed, 2 skipped**.
- Passed adversarial cases include absolute/traversal/junction paths, overwrite,
  post-plan action substitution, unknown/denied permission, hard quality/participation
  gates, invalid/non-finite intervals, shared child budget, and restart idempotency.
- Decisions: 10 recommendations, 1 research action, 1 abstention.
- Counterfactual changes verified for unavailable media, bad Git donor, denied executor
  permission, and missing reusable-tool payback.
- Safe adapter action: `local_copy`, status `VERIFIED`.
- Measured active execution: recorded in `artifacts/safe_execution.json` (machine timing,
  not a forecast).
- Hash: source = destination =
  `e1f0583129b18fd8f481892172dc3004f5a67ed1caf5a5ca9c6ea81602c31b70`.
- User mechanical effort for executed action: 0 actions, 0 switches.
- Ledger integrity: valid hash chain.

## Non-claims

No forecasted saving is reported as measured. No full K-surface coverage is claimed.
No integration into the existing global queue is claimed.
`local_copy` proves only the narrow allowlisted action path, not general delegation.
The checked-in adapter configuration now disables explicit execution. Current tests
cover a real two-process budget race, crashed owner lock recovery, forged decision,
competing destination writer, and uncertain post-copy receipt state. Windows
handle-relative TOCTOU elimination and full crash durability remain unproved.
The final recommendation engine also has explicit optional mechanism coverage, strict
unit matching, hard route limits, and bounded/snapshot-only evidence freshness.

Compact independent-review archive is described in `REVIEW_PACKAGE_MANIFEST.md`; it is
local-only and is not claimed as an externally downloadable attachment.

## Rollback

Delete or ignore this isolated prototype folder. It changed no existing repository,
service, daemon, startup entry, global instruction, network, credential, or access rule.

