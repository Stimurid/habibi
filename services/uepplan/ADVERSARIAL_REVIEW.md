# Adversarial review — 2026-10-11

## Defects found and fixed

- Action payload was not bound to the planning decision. Added input and selected-
  alternative hashes; post-plan mutation is refused.
- Cost validation accepted non-finite and negative numbers. Added finite, non-negative,
  ordered range validation and `[0,1]` quality validation.
- Availability assertions lacked provenance. Viability, permission, and safety now each
  require source plus observation time.
- Destination overwrite was possible. Existing destinations are refused.
- Sandbox checks did not explicitly reject in-sandbox links/reparse points. Absolute,
  `..`, symlink, junction, and Windows reparse components are refused.
- Research reserve was descriptive only. Added persistent, lock-protected, idempotent
  reservation ledger scoped to the root task; restart replay cannot spend twice and
  sibling reservations share one cap.
- `RESEARCH` could be misread as performed. It now says `executed: false`, requires a
  reservation before execution, and never emits `ACTION_EXECUTED` in recommendation mode.
- A forged decision could rely on hashes as if they were authorization. Execution now
  repeats all gates and requires the same selection from a fresh plan.
- Destination creation was non-atomic. It now uses `O_CREAT|O_EXCL`; a competing-writer
  regression proves the competitor's bytes are not overwritten.
- Copy receipt failure left no recoverable state. Stable operation ids, source-content
  binding, `ACTION_STARTED`, and terminal `EXECUTED/FAILED/UNCERTAIN` events now block
  automatic replay until reconciliation.
- Empty crash locks had no owner recovery. Lock files now contain PID, unique owner and
  creation time; only a stale lock with a confirmed dead owner is recovered.
- Six mandatory mechanisms forced artificial alternatives and blocked fast paths.
  Coverage now blocks only when the task explicitly declares required mechanisms.
- Cost units were decorative strings. A complete unit contract is now enforced across
  alternatives, hard limits, research costs, and budget dimensions; no conversion is
  guessed.
- The main route ignored budget ceilings. Explicit dimensioned hard limits now gate all
  action alternatives before selection.
- Evidence timestamps were not parsed and implied freshness. They now require
  timezone-aware ISO-8601; optional bounded freshness turns stale evidence into unknown,
  otherwise output says snapshot-only.

## Remaining security boundary

The adapter is an experimental local filesystem action, not a hardened privileged file
broker. Parent-directory replacement remains a Windows handle-relative TOCTOU boundary.
The checked-in execution capability is therefore disabled. Production integration needs
an OS-level sandbox/handle-based open and the existing executor authority. No arbitrary
command execution is implemented.

Budget state uses fsync on the temporary file and atomic replace. POSIX also fsyncs the
directory. Windows stdlib does not provide equivalent directory-handle durability here;
full crash durability is not claimed. An incomplete/unparseable lock fails closed and
requires reconciliation rather than unsafe removal.

## Test result

`45` tests passed; `2` symlink tests were skipped because this Windows account lacks
symlink privilege. A real unprivileged Windows junction/reparse test ran and passed.
The skipped ordinary and dangling-link cases are not reported as live symlink tests.

