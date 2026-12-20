import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import protected_pr_prep as prep


class TestProtectedPrPrep(unittest.TestCase):
    def test_plan_and_refusals(self):
        order = "od-" + "a" * 12
        job, review = "jx-" + "b" * 12, "jx-" + "c" * 12
        sha, base = "d" * 40, "e" * 40
        ticket, slug = "PROJECTA-023", "OWNER/projecta"
        head = f"work/{ticket}-hub-{job[3:]}"
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, wt = root / "repo", root / "worktrees" / job
            docs = {
                f"orders/{order}.json": {"jobs": {"author": job, "review": review}, "ticket": ticket},
                f"jobs/{job}/spec.json": {"agent": "one", "repo": str(repo), "base_sha": base,
                                           "mode": "code", "project_pr_base": "master", "ticket": ticket},
                f"jobs/{job}/receipt.json": {"state": "SUCCEEDED", "workspace": str(wt), "git_branch": head,
                                              "tests": {"verdict": "PASS", "tested_head": sha, "tested_dirty": False}, "outcome": {"evidence": "COMMITTED", "head_end": sha}},
                f"jobs/{review}/spec.json": {"agent": "two", "after": job},
                f"jobs/{review}/receipt.json": {"state": "SUCCEEDED", "git_head": sha},
            }
            for name, data in docs.items():
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(json.dumps(data), encoding="utf-8")
            state = {"verdict": "READY_FOR_HUMAN_ACCEPTANCE", "steps": {
                "author": {"job_id": job, "tests": "PASS", "state": "SUCCEEDED"},
                "review": {"job_id": review, "state": "SUCCEEDED", "verdict": "PASS"}}}
            project = {"work_ticket_prefix": "PROJECTA", "slug": slug, "default_ref": "master"}
            policy = {"allowed_base_branches": ["master"], "head_branch_pattern": r"work/PROJECTA-023-hub-[a-f0-9]+",
                      "required_pr_sections": ["Tests"], "forbidden_path_patterns": [{"pattern": "secret"}]}
            answers = {
                ("remote", "get-url", "origin"): f"https://github.com/{slug}.git",
                ("rev-parse", "--path-format=absolute", "--git-common-dir"): str(repo / ".git"),
                ("branch", "--show-current"): head,
                ("rev-parse", "HEAD"): sha,
                ("--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"): "",
                ("rev-parse", "--verify", "refs/remotes/origin/master^{commit}"): base,
                ("merge-base", "--is-ancestor", base, sha): "",
                ("show", f"{base}:.github/branch_policy.json"): json.dumps(policy),
                ("diff", "--name-only", "--no-renames", f"{base}...{sha}", "--"): "tests/test_issue.py",
            }
            with (patch.object(prep.project_registry, "checkout_identity", return_value=project),
                  patch.object(prep, "_git", side_effect=lambda p, *a: answers[a])):
                def call(**kw):
                    return prep.prepare(root, order, title=ticket, body=f"{ticket}\n## Tests\nPassed",
                                        order_status=lambda *_: state, **kw)
                self.assertEqual(call()["head_sha"], sha)
                self.assertFalse(call()["writes_performed"])
                with self.assertRaisesRegex(prep.DeliveryError, "PR_WRONG_BASE"):
                    call(target_ref="main")
                for key, failure, expected in (
                    (("remote", "get-url", "origin"), "https://github.com/someone/other", "PR_WRONG_REPOSITORY"),
                    (("branch", "--show-current"), "wrong", "PR_HEAD_DRIFT"),
                    (("rev-parse", "HEAD"), base, "PR_HEAD_DRIFT"),
                    (("--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"), "?? extra", "PR_DIRTY_WORKTREE"),
                    (("rev-parse", "--verify", "refs/remotes/origin/master^{commit}"), sha, "PR_BASE_DRIFT"),
                ):
                    with patch.dict(answers, {key: failure}), self.assertRaisesRegex(prep.DeliveryError, expected):
                        call()
                state["steps"]["review"]["verdict"] = "FAIL"
                with self.assertRaisesRegex(prep.DeliveryError, "PR_REVIEW_REQUIRED"):
                    call()


    def test_hub_wrapper_and_registration(self):
        import mcp_server as ms
        tools = {t.name: t for t in ms.mcp._tool_manager.list_tools()}
        self.assertTrue(tools["executor_order_prepare_pr"].annotations.read_only_hint)
        with patch.object(prep, "prepare", return_value={"draft": True}) as wrapped:
            self.assertEqual(ms.executor_order_prepare_pr("od-fixture", "title", "body"),
                             {"ok": True, "draft": True})
            self.assertIsNone(wrapped.call_args.kwargs["target_ref"])
        with patch.object(prep, "prepare", side_effect=prep.DeliveryError("PR_HEAD_DRIFT", "fixture")):
            self.assertEqual(ms.executor_order_prepare_pr("od-fixture", "title", "body"),
                             {"ok": False, "error": "PR_HEAD_DRIFT", "detail": "fixture"})
