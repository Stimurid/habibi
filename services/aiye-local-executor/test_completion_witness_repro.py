"""Completion witness: does the hub SEE an agent's uncommitted edits? (evolution case ev-92d7466c4f1503782b43)

The model hypothesis behind this case was that the hub's completion witness filed a code job as
NO_CHANGES although the agent had really edited files: job jx-1f943d756ef7 (ticket
METAXY-IDENTITY-164) exited 0 with a full report, yet its receipt says
quality=NO_CODE_DELIVERABLE / evidence=NO_CHANGES.

This module is the reproduction instrument the hypothesis asked for. It runs a real code job in a
throwaway repo and asserts what the receipt says:

  A. an uncommitted edit under src/                     -> must be seen and snapshotted by the hub;
  B. an edit inside a NESTED git worktree the agent made  -> must not be filed as NO_CHANGES;
  C. an agent that changed nothing (the reported case)   -> NO_CHANGES is the correct verdict.

Outcome of the reproduction: the witness SEES A and B, so the hypothesis is unfounded for
jx-1f943d756ef7 - that agent's own tool trace contains no write/edit call at all (6 Read, 3 Glob,
1 Grep), it stated "I changed no files, so there is nothing to commit", and its worktree is still
clean at the very commit the receipt records as head-at-start. The identity change the hypothesis
attributes to that agent was committed by an earlier job (jx-508e386306b7, snapshot 0b2f747).
No hub behaviour was changed because of this case; these tests only pin the behaviour that must
not regress.

Known gap, documented here and deliberately NOT changed in this case: the executor collects the
job's git status inside a suppressed exception block, so a FAILING `git status` call leaves the
receipt's status empty and indistinguishable from a clean tree. Measured on this code: with the
status call failing, a job whose agent DID edit src/pedvuzy/moderator_portal.py is filed
state=FAILED / quality=NO_CODE_DELIVERABLE / evidence=NO_CHANGES / git_status_short="" - the very
symptom the hypothesis describes. That path was NOT taken in jx-1f943d756ef7 (its status call
succeeded and its tree was genuinely clean), so the fix for that gap is left to the owner.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
from test_code_deliverable import _ClearSpawnEnv
from test_executor import ExecBase, patch_agent_args

EDIT_UNDER_SRC_BODY = """
from pathlib import Path
p = Path('src/pedvuzy/moderator_portal.py')
text = p.read_text(encoding='utf-8')
p.write_text(text + 'actor = reserve(portal, actor, station_id, "MODERATOR", person_id=selected_id or None)\\n',
             encoding='utf-8')
"""

EDIT_IN_NESTED_WORKTREE_BODY = """
import subprocess
from pathlib import Path
subprocess.run(['git', 'worktree', 'add', '-b', 'base_check', 'base_check', 'HEAD'], check=True)
p = Path('base_check/src/pedvuzy/moderator_portal.py')
text = p.read_text(encoding='utf-8')
p.write_text(text + '# edited inside the nested worktree\\n', encoding='utf-8')
"""

CHANGED_NOTHING_BODY = "print('I changed no files, so there is nothing to commit.')"


class CompletionWitnessTests(_ClearSpawnEnv, ExecBase):
    def init_src_repo(self, name: str = "witness-repo") -> Path:
        repo = self.init_repo(name)
        src = repo / "src" / "pedvuzy"
        src.mkdir(parents=True)
        (src / "moderator_portal.py").write_text("actor = reserve(portal, actor, station_id)\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "src"], check=True, capture_output=True)
        return repo

    def run_code(self, body: str):
        repo = self.init_src_repo()
        jid = ex.submit(self.root, self.spec(mode="code", allow_edits=True, repo=str(repo),
                                             prompt="Implement the bounded change in the repo."))
        with patch_agent_args([sys.executable, "-c", body]):
            ex.execute(self.root, jid)
        folder = ex.job_dir(self.root, jid)
        return jid, ex.json_read(folder / "receipt.json"), (folder / "report.md").read_text(encoding="utf-8")

    def test_uncommitted_edit_under_src_is_seen_and_snapshotted_by_the_hub(self):
        jid, receipt, text = self.run_code(EDIT_UNDER_SRC_BODY)
        self.assertEqual(receipt["state"], "SUCCEEDED")
        self.assertTrue(receipt["code_deliverable"])
        self.assertEqual(receipt["outcome"]["evidence"], "COMMITTED_BY_HUB")
        self.assertIn("src/pedvuzy/moderator_portal.py", receipt["git_status_short"])
        snapshot = receipt["outcome"]["snapshot_by_hub"]
        self.assertTrue(snapshot, "the hub must snapshot the agent's uncommitted work")
        wt = Path(receipt["workspace"])
        shown = ex.git(wt, "show", "--name-only", "--format=", snapshot)
        self.assertIn("src/pedvuzy/moderator_portal.py", shown)
        self.assertIn("person_id=selected_id",
                      ex.git(wt, "show", snapshot, "--", "src/pedvuzy/moderator_portal.py"))
        self.assertIn("src/pedvuzy/moderator_portal.py", text)

    def test_edit_inside_a_nested_git_worktree_is_not_filed_as_no_changes(self):
        jid, receipt, text = self.run_code(EDIT_IN_NESTED_WORKTREE_BODY)
        self.assertNotEqual(receipt["outcome"]["evidence"], "NO_CHANGES")
        self.assertNotEqual(receipt.get("quality"), "NO_CODE_DELIVERABLE")
        self.assertNotEqual(receipt.get("error_class"), "no_code_deliverable")
        # the witness sees the nested worktree as untracked dirt in the job worktree
        self.assertIn("base_check", receipt["git_status_short"])

    def test_a_job_that_really_changed_nothing_is_filed_as_no_changes(self):
        # the situation of jx-1f943d756ef7: a clean tree and no commit - NO_CHANGES is the truth
        jid, receipt, text = self.run_code(CHANGED_NOTHING_BODY)
        self.assertEqual(receipt["outcome"]["evidence"], "NO_CHANGES")
        self.assertEqual(receipt["quality"], "NO_CODE_DELIVERABLE")
        self.assertEqual(receipt["error_class"], "no_code_deliverable")
        self.assertEqual(receipt["git_status_short"], "")
        self.assertEqual(receipt["git_evidence"]["git_head_at_start"],
                         receipt["git_evidence"]["git_head_at_end"])
        self.assertFalse(receipt["code_deliverable"])


if __name__ == "__main__":
    unittest.main()
