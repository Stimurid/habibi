# Hub unit suite timings (HUB-TEST-SPEED-001, 2026-10-22)

Machine: AORUS 17X (RTX 4080 laptop), Windows 11, Python 3.14. RAM-limited, so at
most 4 test interpreters run at once.

## Headline

| Run | Command | Tests | Reported time |
| --- | --- | --- | --- |
| Before, suite as it was | `python -m unittest discover -p "test_*.py"` | 1165 | 492.9 s |
| Before, same suite as now | `python -m unittest discover -p "test_*.py"` | 1191 | **482.8 s** |
| After | `python run_tests_parallel.py` (4 workers) | 1191 | **123.4 s** |
| Reference | `python run_tests_parallel.py --workers 1` | 1191 | 421.3 s |

**3.9x faster** like for like (482.8 s -> 123.4 s on the identical 1191 tests), against
a target of 150 s. Of that, 3.4x is the parallelism (421.3 s -> 123.4 s on the same
runner); the rest is that a fresh interpreter per module is cheaper than one process
accumulating 1191 tests' worth of state (482.8 s -> 421.3 s for the same work).

Pass/skip set is identical: both commands end `OK (skipped=4)` on 1191 tests. The
count rises from 1165 only because `test_run_tests_parallel.py` is new (1165 + 26).

## Where the time actually goes

Per-module seconds, `--workers 1` (no workers competing for the CPU). Everything
not listed is under 2 s; 66 of the 78 modules together account for ~35 s.

| Module | Tests | Seconds | What costs the time |
| --- | --- | --- | --- |
| test_new_repo | 20 | 57.5 | real git repos, publication/recovery locks |
| test_plan | 31 | 54.3 | real plan runs with child processes |
| test_executor | 105 | 38.5 | real subprocesses, git worktrees |
| test_code_deliverable | 16 | 36.7 | real git commits and fallback paths |
| test_hub_plan_loop | 45 | 34.8 | real test-runner subprocesses with deadlines |
| test_acceptance_gates | 39 | 27.5 | real gate runs |
| test_default_base | 23 | 23.4 | real git history pinning |
| test_report | 8 | 16.2 | real job snapshots |
| test_pipeline | 29 | 15.5 | real test commands |
| test_ecology_preflight | 29 | 13.1 | real preflight over several carriers |
| test_supervisor_lifecycle | 9 | 12.6 | real WMI launch, real window sampling |
| test_hermetic_env | 21 | 12.3 | nested `python -m unittest` child runs |
| test_run_tests_parallel | 26 | 7.5 | fake modules in real child interpreters |
| test_tyumgu_proxy | 15 | 7.6 | real HTTP servers on ephemeral ports |

Slowest individual tests (`--durations 25`, one worker):

```
10.28s  test_hermetic_env.AmbientEnvironmentTests.test_modules_that_failed_inside_a_hub_job_pass_with_ambient_job_env
10.18s  test_hub_plan_loop.PlanLoopTests.test_original_hub_tests_use_absolute_deadline_real_runner
 9.67s  test_new_repo.NewRepoTests.test_supervisor_cannot_see_job_before_enqueue_records_finish
 9.63s  test_new_repo.NewRepoTests.test_crashed_publication_keeps_repo_job_and_one_event
 8.60s  test_new_repo.NewRepoTests.test_recovery_cannot_invert_submit_publication_and_repo_locks
 8.57s  test_supervisor_lifecycle.HiddenConsoleTests.test_children_of_a_console_less_process_with_a_hidden_console_open_no_window
 8.18s  test_new_repo.NewRepoTests.test_submit_failure_after_publication_keeps_checkout_and_job
 7.78s  test_new_repo.NewRepoTests.test_rejections_do_not_create_repository
 6.64s  test_acceptance_gates.SampledProviderFailureTests.test_a_failed_sampled_repo_edit_is_handed_over_even_with_partial_work
 6.45s  test_plan.PlanVerdictTests.test_final_review_assembly_counts_criteria_and_fail_overrides_pass_verdict
```

## Sleeps: measured, not removed

The ticket asked for real sleeps and polling waits to be replaced with fake clocks or
shorter intervals. Measured, there is almost nothing there to take:

* every `time.sleep` left in the suite totals well under 10 s of the 421 s, and
  none of it sits in the modules on the critical path (`test_new_repo`,
  `test_plan`, `test_executor`, `test_code_deliverable` contain 0.3 s of sleep
  between them);
* the one candidate that looked worth it - `test_dashboard_pin.setUp`'s
  `time.sleep(0.5)`, five times over - was **tried and reverted**. Replacing it with
  a poll that returns as soon as the port accepts connections made the module
  *slower*: 2.67 / 2.69 / 2.70 s with the sleep against 2.94 / 3.01 / 3.68 s with the
  poll. The 0.5 s is the dashboard thread's genuine start-up time, not slack, and the
  probe connection costs more than it saves;
* `test_dashboard_snapshot`'s sleeps are the scenario under test (a stale snapshot
  being refreshed in the background), and `test_supervisor_lifecycle`'s are the
  sampling windows for real console windows. Shortening either trades 2-3 s of a
  non-critical module for flakiness.

The suite is slow because it does real work in real child processes - git repos,
HTTP servers, nested test runners - which is what makes it worth having. The fix for
that is running the modules at the same time, not shaving the waits.

## Scheduling

Module order matters more than it looks. Alphabetically, `test_new_repo` (57.5 s) and
`test_plan` (54.3 s) are submitted 48th and 54th of 78, so they are still running when
everything else is done and three of the four workers idle at the end: **154.2 s**.
Starting the known-slow modules first (`SLOW_FIRST` in `run_tests_parallel.py`)
brings the same suite to **123.4 s**. The hint is only a hint - a stale or missing
entry costs packing, never correctness, and `test_run_tests_parallel.py` checks that
every name in it still exists.

## Reproducing

```
cd services/aiye-local-executor
python run_tests_parallel.py --durations 25     # per-module lines + slowest tests
python run_tests_parallel.py --workers 1        # per-module seconds without CPU contention
python -m unittest discover -p "test_*.py"      # the documented fallback
```
