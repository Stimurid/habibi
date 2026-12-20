"""The continuation reads GitHub evidence and never publishes or contacts a provider in tests."""
import test_support  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import executor as ex
import pipeline
import pr_continuation as pc


PULL_HEAD, MERGE, TIP = "a" * 40, "b" * 40, "c" * 40


class PrContinuationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = {"name": "projecta", "aliases": [], "slug": "OWNER/projecta",
                        "path": str(self.root / "projecta"), "default_ref": "master",
                        "origin_default": True, "work_ticket_prefix": "PROJECTA",
                        "pr_required_checks": ["branch and PR policy", "unit"]}
        self.row_patch = patch.object(pc.project_registry, "load", return_value={
            "projects": [self.project], "duplicates": []})
        self.row_patch.start()
        self.addCleanup(self.row_patch.stop)
        self.order = {"goal": "Verify continuation of the semantic structure", "repo": "Projecta",
                      "ticket": "PROJECTA-024", "author": {"prompt": "Implement and test"},
                      "after_pr": {"number": 23, "ticket": "PROJECTA-023"}}
        self.evidence = {
            "number": 23, "state": "open", "merged": False, "merged_at": None, "merge_commit_sha": MERGE,
            "base": {"ref": "master", "repo": {"full_name": self.project["slug"]}},
            "head": {"ref": "work/PROJECTA-023-hub-deadbeef", "sha": PULL_HEAD,
                     "repo": {"full_name": self.project["slug"]}},
        }
        self.discovered = []
        self.checks = [{"id": i, "name": name, "head_sha": PULL_HEAD, "app": {"slug": "github-actions"},
                        "status": "completed", "conclusion": "success"}
                       for i, name in enumerate(self.project["pr_required_checks"], 1)]
        self.times = 1000
        self.queued = []
        self.local_tip = TIP
        self.git_calls = []
        self.tracking_ancestor = True
        self.fake_origin = "git@github.com:OWNER/projecta.git"
        self.ancestor = True
        self.saved = None
        self.confirmed_previous = None

    def get(self, path):
        if path.startswith(f"/repos/OWNER/projecta/commits/{PULL_HEAD}/check-runs?"):
            return {"total_count": len(self.checks), "check_runs": self.checks}
        if path.startswith("/repos/OWNER/projecta/pulls?"):
            self.assertIn("state=all&base=master", path)
            return self.discovered
        if path == "/repos/OWNER/projecta/pulls/23":
            return self.evidence
        self.assertEqual("/repos/OWNER/projecta/git/ref/heads/master", path)
        return {"ref": "refs/heads/master", "object": {"sha": TIP}}

    def merge(self):
        self.evidence.update(merged=True, merged_at="2026-12-16T12:30:00Z", state="closed")

    def register(self):
        self.saved = pc.register(self.root, self.order, ex.json_write, get=self.get)
        return self.saved

    def queue(self, root, order):
        self.queued.append(order)
        return {"order_id": "od-" + "1" * 12}

    def git(self, repo, *args, **kw):
        self.git_calls.append(args)
        if args[0] == "remote":
            return self.fake_origin
        if args[0] == "fetch":
            self.assertEqual(("origin", "refs/heads/master"), args[-2:])
            self.assertIn("--refmap=", args)
            self.assertIn("--no-write-fetch-head", args)
            self.assertEqual("0", kw["env"]["GIT_TERMINAL_PROMPT"])
            return ""
        if args[0] == "update-ref":
            self.assertEqual(("refs/remotes/origin/master", TIP, self.local_tip), args[1:])
            self.local_tip = TIP
            return ""
        self.assertEqual("rev-parse", args[0])
        return self.local_tip

    def tick(self, queue=None):
        self.times += 130
        self.result = pc.tick(self.root, write=ex.json_write, queue=queue or self.queue,
                              lookup=lambda *_: self.confirmed_previous,
                              git=self.git,
                              is_ancestor=lambda _, old, tip: self.ancestor if old == MERGE else self.tracking_ancestor,
                              get=self.get, now=lambda: self.times)
        return self.result

    def test_normal_order_wait_then_verified_merge_releases_exact_current_base_once(self):
        with patch.object(pc, "register", side_effect=lambda root, order, write:
                          self.saved or pc_register(root, order, write, get=self.get)):
            pending = pipeline.create_order(self.root, self.order, self.queue, lambda *_: {})
        self.assertEqual("WAITING_FOR_MERGE", pending["verdict"])
        self.assertEqual("WAITING_FOR_MERGE", pipeline.order_status(
            self.root, pending["order_id"], lambda *_: {})["verdict"])
        self.evidence["check_runs"] = [{"conclusion": "success"}]
        self.assertEqual("WAITING_FOR_MERGE", self.tick()["verdict"])
        self.assertEqual([], self.queued)
        self.merge()
        self.local_tip = "d" * 40
        self.tracking_ancestor = False
        self.assertEqual("WAITING_FOR_CURRENT_BASE", self.tick()["verdict"])
        self.assertFalse(any(args[0] == "update-ref" for args in self.git_calls))
        self.tracking_ancestor = True
        self.ancestor = False
        self.assertEqual("WAITING_FOR_CURRENT_BASE", self.tick()["verdict"])
        self.ancestor = True
        self.assertEqual("RELEASED", self.tick()["verdict"])
        self.assertIn(("update-ref", "refs/remotes/origin/master", TIP, "d" * 40), self.git_calls)
        self.assertEqual("refs/remotes/origin/master", self.queued[0]["ref"])
        self.assertEqual(TIP, self.queued[0]["author"]["ref_sha"])
        self.assertNotIn("after_pr", self.queued[0])
        self.assertIsNone(self.tick())
        self.assertTrue(self.register()["idempotent_replay"])
        self.assertEqual(1, len(self.queued))

    def test_pr_number_alone_gets_predecessor_ticket_from_authenticated_head(self):
        self.order["after_pr"] = 23
        self.assertEqual("PROJECTA-023", self.register()["predecessor_ticket"])
        self.order["after_pr"] = {"number": 23, "ticket": "PROJECTA-023"}
        self.assertTrue(self.register()["idempotent_replay"])

    def _ticket_wait(self):
        self.order["after_ticket"] = "PROJECTA-023"
        self.order.pop("after_pr", None)
        with patch.object(pc, "register", side_effect=lambda root, order, write:
                          pc_register(root, order, write, get=self.get)):
            return pipeline.create_order(self.root, self.order, self.queue, lambda *_: {})

    def test_after_ticket_waits_without_pr_then_pins_unique_and_releases_once(self):
        pending = self._ticket_wait()
        self.assertEqual("WAITING_FOR_PREDECESSOR_PR", pending["verdict"])
        self.assertEqual("WAITING_FOR_PREDECESSOR_PR", self.tick()["verdict"])
        self.assertFalse(self.queued)
        fork = {**self.evidence, "number": 24, "head": {
            **self.evidence["head"], "repo": {"full_name": "someone/projecta"},
        }}
        self.discovered = [fork, self.evidence]
        self.assertEqual("WAITING_FOR_MERGE", self.tick()["verdict"])
        saved = pc.status(self.root, pending["order_id"])
        self.assertEqual(PULL_HEAD, saved["head_sha"])
        self.assertEqual(23, saved["pr"])
        self.assertFalse(self.queued)
        self.merge()
        self.assertEqual("RELEASED", self.tick()["verdict"])
        self.assertNotIn("after_ticket", self.queued[0])
        self.assertIsNone(self.tick())

    def test_after_ticket_holds_abandoned_and_current_as_ambiguity_and_numeric_cannot_bypass(self):
        self._ticket_wait()
        self.discovered = [self.evidence, {**self.evidence, "number": 44, "state": "closed"}]
        answer = self.tick()
        self.assertEqual("AMBIGUOUS_PREDECESSOR_PR", answer["verdict"])
        self.assertEqual([23, 44], answer["candidate_prs"])
        explicit = {k: v for k, v in self.order.items() if k != "after_ticket"}
        with self.assertRaisesRegex(ValueError, "AFTER_PR_CONFLICT"):
            pc.register(self.root, {**explicit, "after_pr": 23}, ex.json_write, get=self.get)
        self.assertFalse(self.queued)

    def test_after_ticket_partial_listing_and_list_detail_head_race_do_not_release(self):
        self._ticket_wait()
        self.discovered = [self.evidence]
        with patch.object(pc, "DISCOVERY_PAGES", 1), patch.object(pc, "DISCOVERY_PAGE_SIZE", 1):
            self.assertEqual("WAITING_FOR_COMPLETE_PR_LIST", self.tick()["verdict"])
        old = {**self.evidence, "head": dict(self.evidence["head"])}
        self.discovered = [old]
        self.evidence["head"]["sha"] = "d" * 40
        self.assertEqual("BLOCKED", self.tick()["verdict"])
        self.assertFalse(self.queued)

    def test_after_ticket_concurrent_replay_is_single_record(self):
        self.order.pop("after_pr")
        self.order["after_ticket"] = "PROJECTA-023"
        with ThreadPoolExecutor(max_workers=2) as executor:
            one, two = executor.map(lambda _: self.register(), (1, 2))
        self.assertEqual(one["order_id"], two["order_id"])
        self.assertEqual(1, sum(bool(row.get("idempotent_replay")) for row in (one, two)))
        self.assertEqual(1, len(list(pc._folder(self.root).glob("pc-*.json"))))

    def test_rejects_legacy_or_other_repo_head_at_registration(self):
        self.evidence["head"]["ref"] = "fix/projecta-023-corrupt-current"
        with self.assertRaisesRegex(ValueError, "PROJECT_PR_IDENTITY_MISMATCH"):
            self.register()
        self.evidence["head"]["ref"] = "work/PROJECTA-023-hub-deadbeef"
        self.evidence["head"]["repo"]["full_name"] = "Other/Projecta"
        with self.assertRaisesRegex(ValueError, "PROJECT_PR_IDENTITY_MISMATCH"):
            self.register()
        self.assertEqual([], self.queued)

    def test_merged_pr_with_missing_red_foreign_or_wrong_head_checks_cannot_release(self):
        self.register()
        self.merge()
        checks = self.checks[:]
        self.checks = checks[:1]
        self.assertEqual(["unit"], self.tick()["missing_checks"])
        for update in ({"conclusion": "failure"}, {"head_sha": TIP}, {"app": {"slug": "other-app"}}):
            self.checks = [checks[0], {**checks[1], **update}]
            result = self.tick()
            self.assertEqual("WAITING_FOR_CHECKS", result["verdict"])
            self.assertEqual(["unit"], result["non_green_checks"])
            self.assertEqual([], self.queued)
        self.checks = checks + [{**checks[1], "id": 900, "conclusion": "failure"}]
        self.assertEqual(["unit"], self.tick()["non_green_checks"])
        self.checks = checks
        self.assertEqual("RELEASED", self.tick()["verdict"])

    def test_missing_ci_policy_is_fail_closed(self):
        self.register()
        self.merge()
        del self.project["pr_required_checks"]
        self.assertEqual("WAITING_FOR_CHECKS", self.tick()["verdict"])
        self.assertEqual([], self.queued)

    def test_wrong_configured_origin_cannot_fetch_or_queue(self):
        self.register()
        self.merge()
        self.local_tip = "d" * 40
        self.fake_origin = "git@github.com:Unrelated/projecta.git"
        self.assertEqual("BLOCKED", self.tick()["verdict"])
        self.assertFalse(any(args[0] in {"fetch", "update-ref"} for args in self.git_calls))
        self.assertEqual([], self.queued)

    def test_rejects_moved_head_and_closed_unmerged(self):
        self.register()
        self.evidence["head"]["sha"] = "d" * 40
        self.merge()
        self.assertEqual("BLOCKED", self.tick()["verdict"])
        self.assertEqual([], self.queued)

    def test_closed_without_merge_never_releases(self):
        self.register()
        self.evidence["state"] = "closed"
        self.assertEqual("CLOSED_UNMERGED", self.tick()["verdict"])
        self.assertEqual([], self.queued)

    def test_interrupted_publication_reconciles_or_never_releases_twice(self):
        self.register()
        self.merge()
        def crash(*_):
            raise RuntimeError("crash")
        self.assertEqual("STARTING", self.tick(queue=crash)["verdict"])
        self.assertEqual("RECONCILE_REQUIRED", self.tick()["verdict"])
        self.assertIsNone(self.tick())
        self.assertEqual([], self.queued)

    def test_user_supplied_witness_and_conflicting_replay_are_refused(self):
        self.order["after_pr"]["merged"] = True
        with self.assertRaisesRegex(ValueError, "AFTER_PR_INPUT"):
            self.register()
        del self.order["after_pr"]["merged"]
        self.register()
        self.order["goal"] += " and race another release"
        with self.assertRaisesRegex(ValueError, "AFTER_PR_CONFLICT"):
            self.register()


pc_register = pc.register
