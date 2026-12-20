"""The investigator must SEE the failed job (2026-10-13: it sat in an empty workspace, found nothing and all 14 cases stayed 'no coherent answer'),
and a failure that was already repaired is closed by the hub on a mechanical check, not on a model's word."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evolution_cycle as ev
import repair_review as rr


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env={**os.environ, **(env or {})}).stdout.strip()


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        (self.root / "jobs").mkdir(parents=True)
        self.repo = Path(self.tmp.name) / "hub"
        self.repo.mkdir()
        test_support.use_git_identity(self)
        git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("1", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first")
        self._env = mock.patch.dict(os.environ, {"AIYE_HUB_OWNER_REPO": str(self.repo)})
        self._env.start()
        self.addCleanup(self._env.stop)
        folder = self.root / "jobs" / "jx-failed"
        folder.mkdir()
        (folder / "diagnosis.json").write_text(json.dumps({"class": "agent_error", "explanation": "the agent exited with code 1", "evidence": "Error: streaming is not supported",
                                                           "autorepair": "retry_next_provider"}), encoding="utf-8")
        (folder / "receipt.json").write_text(json.dumps({"state": "FAILED", "quality": None, "seconds": 3, "outcome": {"evidence": "ANSWER_ONLY"}}), encoding="utf-8")
        (folder / "report.md").write_text("# report\nline", encoding="utf-8")
        (folder / "stderr.log").write_text("\x1b[91mError: \x1b[0mstreaming is not supported through queue-api yet; Authorization: Bearer abcdefghijklmnop12345", encoding="utf-8")
        (folder / "stdout.log").write_text("partial answer", encoding="utf-8")
        self.case = {"case_id": "ev-" + "a" * 20, "source_job": "jx-failed", "provider": "tyumgu", "model": "qwen", "source_role": "classify", "ticket": "T-1",
                     "failure_class": "agent_error", "hypotheses": ["Bad CLI launch"], "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "repo": str(self.repo)}

    def test_the_investigator_prompt_carries_the_logs_the_diagnosis_and_the_hubs_recent_commits(self):
        p = ev.investigate_prompt(self.case, self.root)
        self.assertIn("streaming is not supported", p)                       # from stderr (colour codes removed)
        self.assertIn("agent exited with code 1", p)                         # from the diagnosis
        self.assertIn("RECENT HUB COMMITS", p)
        self.assertIn("first", p)                                            # a commit subject of the hub repository
        self.assertIn("do NOT try to read", p)

    def test_credentials_in_logs_never_reach_the_prompt(self):
        p = ev.investigate_prompt(self.case, self.root)
        self.assertNotIn("abcdefghijklmnop12345", p)
        self.assertIn("<removed>", p)

    def test_a_sensitive_case_shows_no_logs_and_no_commits(self):
        p = ev.investigate_prompt({**self.case, "sensitive": True}, self.root)
        self.assertNotIn("streaming is not supported", p)
        self.assertNotIn("RECENT HUB COMMITS", p)
        self.assertIn("sensitive", p)

    def test_without_a_root_the_old_short_prompt_still_works(self):
        self.assertIn("Read-only investigation", ev.investigate_prompt(self.case))

    def test_the_proposal_carries_resolution_and_evidence_and_unknown_values_are_neutralised(self):
        p = ev.parse_proposal('{"fix_kind":"none","resolution":"already_fixed","evidence":"abc1234","hypothesis":"fixed by the adapter"}')
        self.assertEqual((p["resolution"], p["evidence"]), ("already_fixed", "abc1234"))
        self.assertEqual(ev.parse_proposal('{"fix_kind":"none","resolution":"close_everything","hypothesis":"x"}')["resolution"], "unknown")

    def test_an_already_fixed_claim_is_accepted_only_for_a_real_newer_commit(self):
        failed_at = datetime.now(timezone.utc) - timedelta(hours=1)
        later = (datetime.now(timezone.utc)).isoformat(timespec="seconds")
        (self.repo / "b.txt").write_text("2", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the fix", env={"GIT_COMMITTER_DATE": later, "GIT_AUTHOR_DATE": later})
        sha = git(self.repo, "rev-parse", "--short", "HEAD")
        full = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(ev.verified_fix_commit(str(self.repo), f"fixed in {sha}", failed_at.isoformat()), full)
        self.assertIsNone(ev.verified_fix_commit(str(self.repo), "fixed in deadbeef1234", failed_at.isoformat()))                  # no such commit
        self.assertIsNone(ev.verified_fix_commit(str(self.repo), f"fixed in {sha}", (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()))  # older than the failure
        self.assertIsNone(ev.verified_fix_commit(str(self.repo), "I am sure it was fixed", failed_at.isoformat()))                 # no sha at all

    def test_the_cycle_closes_a_case_by_itself_when_the_claim_checks_out_and_not_when_it_does_not(self):
        later = datetime.now(timezone.utc).isoformat(timespec="seconds")
        (self.repo / "b.txt").write_text("2", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the fix", env={"GIT_COMMITTER_DATE": later, "GIT_AUTHOR_DATE": later})
        sha = git(self.repo, "rev-parse", "--short", "HEAD")
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        for name, evidence, expect in (("good", f"fixed in {sha}", "AUTO_CLOSED"), ("bad", "fixed in deadbeef1234", "LEARNED_NO_REPAIR")):
            cid = "ev-" + (("1" if name == "good" else "2") * 20)
            case = {**self.case, "case_id": cid, "phase": "INVESTIGATING", "investigation_job": "jx-inv-" + name, "created_at": old, "history": [], "sensitive": False}
            ev.write(ev.case_path(self.root, cid), case)
            inv = self.root / "jobs" / ("jx-inv-" + name)
            inv.mkdir()
            (inv / "status.json").write_text(json.dumps({"state": "SUCCEEDED"}), encoding="utf-8")
            (inv / "receipt.json").write_text(json.dumps({"state": "SUCCEEDED"}), encoding="utf-8")
            (inv / "stdout.log").write_text(json.dumps({"fix_kind": "none", "resolution": "already_fixed", "evidence": evidence, "hypothesis": "adapter fixed it"}), encoding="utf-8")
            ev.advance(self.root, cid, dispatch=False)
            self.assertEqual(ev.read(ev.case_path(self.root, cid))["phase"], expect, name)
        self.assertEqual(ev.read(ev.case_path(self.root, "ev-" + "1" * 20))["auto_close"]["fix_commit"], git(self.repo, "rev-parse", "HEAD"))

    def test_incomplete_cases_can_be_sent_back_for_a_fresh_investigation_in_one_call(self):
        for i, reason in enumerate(("investigation_incomplete", "three_repair_attempts_exhausted", "investigation_incomplete")):
            cid = "ev-" + str(i + 3) * 20
            ev.write(ev.case_path(self.root, cid), {**self.case, "schema": ev.SCHEMA, "case_id": cid, "phase": "NEEDS_REVIEW", "history": [{"phase": "NEEDS_REVIEW", "reason_code": reason}]})
        moved = rr.retry_incomplete(self.root, "owner")
        self.assertEqual(sorted(moved), ["ev-" + "3" * 20, "ev-" + "5" * 20])
        self.assertEqual(ev.read(ev.case_path(self.root, "ev-" + "3" * 20))["phase"], "TRIAGE_PENDING")
        self.assertEqual(ev.read(ev.case_path(self.root, "ev-" + "4" * 20))["phase"], "NEEDS_REVIEW")     # other reasons are left for a human


    def test_the_owners_collection_of_the_mysterious_is_kept_and_left_alone(self):
        cid = "ev-" + "7" * 20
        ev.write(ev.case_path(self.root, cid), {**self.case, "schema": ev.SCHEMA, "case_id": cid, "phase": "TRIAGE_PENDING", "history": [{"phase": "TRIAGE_PENDING"}]})
        rr.keep_mystery(self.root, cid, "owner", "nobody can say why the model stopped")
        self.assertEqual(ev.read(ev.case_path(self.root, cid))["phase"], "MYSTERY_KEPT")
        self.assertEqual(rr.view(self.root)["mystery_total"], 1)
        with mock.patch.object(ev, "submit", side_effect=AssertionError("the cycle must not touch a kept mystery")):
            ev.tick(self.root, dispatch=True)


if __name__ == "__main__":
    unittest.main()
