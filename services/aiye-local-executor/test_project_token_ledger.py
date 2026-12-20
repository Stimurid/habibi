import test_support  # noqa: F401
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from project_token_ledger import ProjectPolicy, ProjectTokenLedger, Refused

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
SPEC = "a" * 64
RECEIPT = "b" * 64
LINEAGE = "jx-aaaaaaaaaaaa"

def jid(i):
    return f"jx-{i:012x}"


class ProjectLedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "budget.sqlite3"
        self.policy = ProjectPolicy("fixture-project", "e"*64, "Europe/Moscow",
                                    100, 80, 2, 3, 100, 2)
        self.ledger = ProjectTokenLedger.initialize_empty(self.path, self.policy)

    def reserve(self, i, amount=30, lineage=LINEAGE, depth=0, now=NOW):
        self.ledger.reserve(jid(i), lineage, SPEC, amount, depth, now=now)

    def claim(self, i, now=NOW):
        self.ledger.claim(jid(i), SPEC, now=now)

    def settle(self, i, usage, now=NOW):
        return self.ledger.settle(jid(i), SPEC, RECEIPT, usage, now=now)

    def reopen(self):
        self.ledger = ProjectTokenLedger(self.path, self.policy)

    def test_reserve_survives_reopen_and_never_reissued(self):
        self.reserve(1, 80)
        self.reopen()
        with self.assertRaisesRegex(Refused, "DAILY_BOUND"):
            self.reserve(2, 30)
        with self.assertRaisesRegex(Refused, "ATTEMPT_ALREADY_RECORDED"):
            self.reserve(1, 1)
        self.assertEqual(self.ledger.snapshot(now=NOW)["attempts"][0]["state"], "RESERVED")

    def test_claim_one_shot_after_reopen(self):
        self.reserve(1)
        self.claim(1)
        self.reopen()
        with self.assertRaisesRegex(Refused, "NOT_UNCLAIMED"):
            self.claim(1)
        with self.assertRaisesRegex(Refused, "POSSIBLE_DISPATCH"):
            self.ledger.cancel_unclaimed(jid(1), SPEC, now=NOW)

    def test_settlement_releases_unused_reserve_counts_actual(self):
        self.reserve(1, 80)
        self.claim(1)
        self.assertEqual(self.settle(1, 20), "SETTLED")
        self.reserve(2, 80)
        self.assertEqual(self.ledger.snapshot(now=NOW)["attempts"][0]["usage"], 20)

    def test_unknown_persists_beyond_day_and_restart(self):
        self.reserve(1)
        self.claim(1)
        self.assertEqual(self.settle(1, None), "UNKNOWN_STOPPED")
        self.reopen()
        with self.assertRaisesRegex(Refused, "PROJECT_STOPPED"):
            self.reserve(2, now=NOW+timedelta(days=2))
        self.assertTrue(self.ledger.snapshot(now=NOW+timedelta(days=2))["stopped"])

    def test_overshoot_records_actual_and_stops(self):
        self.reserve(1)
        self.claim(1)
        self.assertEqual(self.settle(1, 31), "OVERSHOOT_STOPPED")
        state = self.ledger.snapshot(now=NOW)
        self.assertTrue(state["stopped"])
        self.assertEqual(state["attempts"][0]["usage"], 31)

    def test_receipt_exact_idempotence_conflict_stops(self):
        self.reserve(1)
        self.claim(1)
        self.assertEqual(self.settle(1, 10), "SETTLED")
        self.assertEqual(self.settle(1, 10), "IDEMPOTENT")
        self.assertEqual(self.ledger.settle(jid(1), SPEC, "c"*64, 10, now=NOW), "RECEIPT_CONFLICT_STOPPED")
        self.assertTrue(self.ledger.snapshot(now=NOW)["stopped"])

    def test_same_receipt_different_usage_stops(self):
        self.reserve(1)
        self.claim(1)
        self.settle(1, 10)
        self.assertEqual(self.settle(1, 11), "RECEIPT_CONFLICT_STOPPED")

    def test_unclaimed_cancel_only(self):
        self.reserve(1, 80)
        self.ledger.cancel_unclaimed(jid(1), SPEC, now=NOW)
        self.reopen()
        self.reserve(2, 80)
        with self.assertRaisesRegex(Refused, "NOT_UNCLAIMED"):
            self.claim(1)
        with self.assertRaisesRegex(Refused, "ATTEMPT_ALREADY_RECORDED"):
            self.reserve(1, 1)

    def test_stop_blocks_existing_reservation_and_new_reserve(self):
        self.reserve(1)
        self.ledger.stop(now=NOW)
        self.reopen()
        with self.assertRaisesRegex(Refused, "PROJECT_STOPPED"):
            self.claim(1)
        with self.assertRaisesRegex(Refused, "PROJECT_STOPPED"):
            self.reserve(2)
        self.ledger.cancel_unclaimed(jid(1), SPEC, now=NOW)

    def test_stopped_claim_can_still_settle(self):
        self.reserve(1)
        self.claim(1)
        self.ledger.stop(now=NOW)
        self.assertEqual(self.settle(1, 0), "SETTLED")
        self.assertTrue(self.ledger.snapshot(now=NOW)["stopped"])

    def test_cross_day_outstanding_blocks_and_settlement_counts_both_days(self):
        self.reserve(1, 70)
        self.claim(1)
        tomorrow = NOW+timedelta(days=1)
        self.reopen()
        with self.assertRaisesRegex(Refused, "PREVIOUS_DAY_UNRESOLVED"):
            self.reserve(2, now=tomorrow)
        self.settle(1, 60, tomorrow)
        with self.assertRaisesRegex(Refused, "DAILY_BOUND"):
            self.reserve(2, 50, lineage=jid(2), now=tomorrow)

    def test_old_reservation_not_claimed_after_midnight(self):
        self.reserve(1)
        tomorrow = NOW+timedelta(days=1)
        with self.assertRaisesRegex(Refused, "STALE_RESERVATION"):
            self.claim(1, tomorrow)
        self.ledger.cancel_unclaimed(jid(1), SPEC, now=tomorrow)
        self.reserve(2, now=tomorrow)

    def test_moscow_boundary_and_daily_reset_for_resolved_jobs(self):
        before = datetime(2026,12,8,20,59,tzinfo=timezone.utc)
        after = before+timedelta(minutes=2)
        self.reserve(1, 80, now=before)
        self.claim(1, before)
        self.settle(1, 80, before)
        with self.assertRaisesRegex(Refused, "DAILY_BOUND"):
            self.reserve(2, 30, lineage=jid(2), now=before)
        self.reserve(2, 80, lineage=jid(2), now=after)

    def test_clock_rollback_refused_after_reopen(self):
        self.reserve(1)
        self.reopen()
        with self.assertRaisesRegex(Refused, "CLOCK_ROLLBACK"):
            self.reserve(2, now=NOW-timedelta(seconds=1))

    def test_parallel_bound(self):
        self.reserve(1, 10)
        self.reserve(2, 10)
        with self.assertRaisesRegex(Refused, "PARALLEL_BOUND"):
            self.reserve(3, 10)

    def test_lineage_bound_spans_days(self):
        self.reserve(1, 80)
        self.claim(1)
        self.settle(1, 80)
        with self.assertRaisesRegex(Refused, "LINEAGE_BOUND"):
            self.reserve(2, 30, now=NOW+timedelta(days=1))

    def test_attempt_count_includes_cancellations(self):
        for i in range(1,4):
            self.reserve(i, 10)
            self.ledger.cancel_unclaimed(jid(i), SPEC, now=NOW)
        with self.assertRaisesRegex(Refused, "ATTEMPT_BOUND"):
            self.reserve(4, 10)

    def test_depth_and_amount_validated(self):
        with self.assertRaisesRegex(Refused, "DEPTH_BOUND"):
            self.reserve(1, depth=3)
        for n in (0,-1,True,81):
            with self.assertRaisesRegex(Refused, "RESERVATION_BOUND"):
                self.reserve(1,n)

    def test_spec_identity_required_before_claim_and_settle(self):
        self.reserve(1)
        with self.assertRaisesRegex(Refused, "ATTEMPT_IDENTITY_MISMATCH"):
            self.ledger.claim(jid(1), "c"*64, now=NOW)
        self.claim(1)
        with self.assertRaisesRegex(Refused, "ATTEMPT_IDENTITY_MISMATCH"):
            self.ledger.settle(jid(1), "c"*64, RECEIPT, 10, now=NOW)

    def test_no_settlement_without_claim(self):
        self.reserve(1)
        with self.assertRaisesRegex(Refused, "NOT_CLAIMED"):
            self.settle(1, 0)

    def test_missing_database_not_recreated(self):
        self.path.unlink()
        with self.assertRaisesRegex(Refused, "LEDGER_MISSING_OR_LINK"):
            self.reserve(1)
        self.assertFalse(self.path.exists())

    def test_bootstrap_does_not_overwrite_and_policy_change_refused(self):
        with self.assertRaises(FileExistsError):
            ProjectTokenLedger.initialize_empty(self.path, self.policy)
        other = ProjectTokenLedger(self.path, replace(self.policy, daily_limit=101))
        with self.assertRaisesRegex(Refused, "POLICY_MISMATCH"):
            other.snapshot(now=NOW)

    def test_retention_independence(self):
        jobs=self.path.parent/"jobs"
        jobs.mkdir()
        (jobs/"dummy").write_text("synthetic")
        self.reserve(1)
        self.claim(1)
        self.settle(1, 20)
        jobs.rename(self.path.parent/"jobs-archive")
        self.reopen()
        self.assertEqual(self.ledger.snapshot(now=NOW)["attempts"][0]["usage"], 20)

    def test_process_race_daily_reservation(self):
        # Independent Python interpreters, same database and fixed trusted clock.
        script = """import sys,json
from pathlib import Path
from datetime import datetime
sys.path.insert(0,sys.argv[1])
from project_token_ledger import ProjectPolicy,ProjectTokenLedger,Refused
p=ProjectPolicy(**json.loads(sys.argv[3]))
ledger=ProjectTokenLedger(Path(sys.argv[2]),p)
try:
 ledger.reserve(sys.argv[4],sys.argv[4],'a'*64,60,0,now=datetime.fromisoformat(sys.argv[5]))
 print('RESERVED')
except Refused as e:
 print(str(e))
"""
        from dataclasses import asdict
        def call(i):
            r=subprocess.run([sys.executable,"-I","-B","-c",script,
                str(Path(__file__).resolve().parent), str(self.path),
                json.dumps(asdict(self.policy)),jid(i),NOW.isoformat()],
                capture_output=True,text=True,timeout=15)
            self.assertEqual(r.returncode,0,r.stderr)
            return r.stdout.strip()
        with ThreadPoolExecutor(max_workers=2) as pool:
            values=list(pool.map(call,(1,2)))
        self.assertCountEqual(values,["RESERVED","DAILY_BOUND"])
        self.assertEqual(len(self.ledger.snapshot(now=NOW)["attempts"]),1)

    def test_receipt_cannot_settle_two_distinct_attempts(self):
        self.reserve(1)
        self.reserve(2)
        self.claim(1)
        self.claim(2)
        self.settle(1, 20)
        self.assertEqual(self.settle(2, 20), "RECEIPT_REUSE_STOPPED")
        state = self.ledger.snapshot(now=NOW)
        self.assertTrue(state["stopped"])
        self.assertEqual(state["attempts"][1]["state"], "CLAIMED")

    def test_process_exit_after_claim_never_releases_reserve(self):
        from dataclasses import asdict
        script = """import sys,json,os
from pathlib import Path
from datetime import datetime
sys.path.insert(0,sys.argv[1])
from project_token_ledger import ProjectPolicy,ProjectTokenLedger
p=ProjectPolicy(**json.loads(sys.argv[3]))
ledger=ProjectTokenLedger(Path(sys.argv[2]),p)
now=datetime.fromisoformat(sys.argv[5])
ledger.reserve(sys.argv[4],sys.argv[4],'a'*64,80,0,now=now)
ledger.claim(sys.argv[4],'a'*64,now=now)
os._exit(7)
"""
        r=subprocess.run([sys.executable,"-I","-B","-c",script,
            str(Path(__file__).resolve().parent), str(self.path),
            json.dumps(asdict(self.policy)),jid(1),NOW.isoformat()],
            capture_output=True,text=True,timeout=15)
        self.assertEqual(r.returncode,7,r.stderr)
        self.reopen()
        with self.assertRaisesRegex(Refused, "NOT_UNCLAIMED"):
            self.claim(1)
        with self.assertRaisesRegex(Refused, "DAILY_BOUND"):
            self.reserve(2)
        with self.assertRaisesRegex(Refused, "PREVIOUS_DAY_UNRESOLVED"):
            self.reserve(2, now=NOW+timedelta(days=1))
