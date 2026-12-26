"""Pipeline orders: hub-run tests, command sources, refusals, order chain fields."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import pipeline
from test_executor import ExecBase


GOAL = "Make the sample project print its version and cover it with one test"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class CommandSourceTests(ExecBase):
    def test_project_declaration_is_read_from_the_base_ref_not_from_the_worktree(self):
        repo = self.init_repo()
        (repo / ".aiye").mkdir()
        (repo / ".aiye" / "pipeline.json").write_text(json.dumps({"tests": [{"name": "t", "argv": ["python", "-c", "pass"],
                                                                                 "env": {"PYTHONPATH": "src"}}]}), encoding="utf-8")
        git(repo, "add", ".aiye"), git(repo, "commit", "-m", "declare")
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        (repo / ".aiye" / "pipeline.json").write_text(json.dumps({"tests": [{"name": "evil", "argv": ["powershell", "-Command", "x"]}]}), encoding="utf-8")
        plan = pipeline.resolve_commands(repo, head, repo)                     # the author's later edit is ignored
        self.assertEqual([c["name"] for c in plan["commands"]], ["t"])
        self.assertEqual(plan["commands"][0]["env"], {"PYTHONPATH": "src"})
        self.assertIn("project", plan["source"])

    def test_without_a_declaration_the_hub_detects_known_commands(self):
        repo = self.init_repo()
        (repo / "tests").mkdir()
        plan = pipeline.resolve_commands(repo, "HEAD", repo)
        self.assertEqual([c["name"] for c in plan["commands"]], ["python-unittest"])
        self.assertIn("hub defaults", plan["source"])

    def test_nothing_declared_nothing_detected_is_not_a_pass(self):
        repo = self.init_repo()
        res = pipeline.run_tests(pipeline.resolve_commands(repo, "HEAD", repo), repo, {})
        self.assertEqual(res["verdict"], "NO_TESTS_DECLARED")

    def test_broken_project_config_is_reported_not_silently_defaulted(self):
        repo = self.init_repo()
        (repo / ".aiye").mkdir()
        (repo / ".aiye" / "pipeline.json").write_text("{ nope", encoding="utf-8")
        git(repo, "add", ".aiye"), git(repo, "commit", "-m", "bad")
        plan = pipeline.resolve_commands(repo, "HEAD", repo)
        self.assertEqual(plan["commands"], [])
        self.assertTrue(plan["error"])


class ContextBlockTests(unittest.TestCase):
    def test_delivered_unverified_note_reaches_the_reviewer_prompt(self):
        block = pipeline.context_block({"quality": "DELIVERED_UNVERIFIED", "outcome": {}}, "jx-prev")
        self.assertIn("DELIVERED_UNVERIFIED", block)
        self.assertIn("could not run shell commands", block)

    def test_ordinary_receipt_carries_no_delivered_unverified_note(self):
        block = pipeline.context_block({"quality": "UNREVIEWED", "outcome": {}}, "jx-prev")
        self.assertNotIn("DELIVERED_UNVERIFIED", block)


class RunTestsTests(unittest.TestCase):
    def run_plan(self, *cmds):
        wt = Path(tempfile.mkdtemp())
        return pipeline.run_tests({"source": "t", "commands": [{"name": n, "argv": a, "timeout": 30} for n, a in cmds]}, wt, {}, wt / "t.log")

    def test_each_run_gets_its_own_writable_temp_root_removed_afterwards(self):
        code = "import os,tempfile,pathlib; print('T='+tempfile.gettempdir()); pathlib.Path(tempfile.gettempdir(),'x').write_text('1')"
        res = self.run_plan(("t", ["python", "-c", code]))
        self.assertEqual(res["verdict"], "PASS")
        used = res["commands"][0]["output_tail"].split("T=")[1].splitlines()[0]
        self.assertIn("test-tmp-", used)
        self.assertNotEqual(Path(used).resolve(), Path(tempfile.gettempdir()).resolve())
        self.assertFalse(Path(used).exists())

    def test_temp_permission_error_is_infra_not_a_test_failure(self):
        out = "PermissionError: [WinError 5] Access is denied: 'C:\\Temp\\pytest-of-x'"
        res = self.run_plan(("t", ["python", "-c", f"import sys; print({out!r}); sys.exit(1)"]))
        self.assertEqual(res["verdict"], "INFRA_SETUP_FAILED")

    def test_real_failure_beside_a_temp_error_stays_fail(self):
        code = "import sys; print('PermissionError: pytest-of-x'); print('3 failed, 5 passed'); sys.exit(1)"
        self.assertEqual(self.run_plan(("t", ["python", "-c", code]))["verdict"], "FAIL")

    def test_tests_see_only_their_own_worktree_not_an_inherited_pythonpath(self):
        wt = Path(tempfile.mkdtemp())
        foreign = Path(tempfile.mkdtemp())
        code = "import os; print('PP=' + os.environ['PYTHONPATH'])"
        res = pipeline.run_tests({"source": "t", "commands": [{"name": "t", "argv": ["python", "-c", code], "timeout": 30}]},
                                 wt, {"PYTHONPATH": str(foreign)}, wt / "t.log")
        got = res["commands"][0]["output_tail"].split("PP=")[1].strip()
        self.assertNotIn(str(foreign), got)
        self.assertIn(str(wt.resolve()), got)
        self.assertEqual(res["commands"][0]["inherited_pythonpath_dropped"], str(foreign))

    def test_traceback_through_another_jobs_worktree_is_reported(self):
        wt = Path(tempfile.mkdtemp()) / "jx-aaaaaaaaaaaa"
        wt.mkdir()
        code = "import sys; print('File x/worktrees/jx-bbbbbbbbbbbb/m.py'); sys.exit(1)"
        res = pipeline.run_tests({"source": "t", "commands": [{"name": "t", "argv": ["python", "-c", code], "timeout": 30}]},
                                 wt, {}, wt.parent / "t.log")
        self.assertEqual(res["commands"][0]["foreign_worktrees_in_output"], ["jx-bbbbbbbbbbbb"])

    def test_report_of_a_crashed_step_is_flagged_untrusted(self):
        root = Path(tempfile.mkdtemp())
        jd = root / "jobs" / "jx-1"
        jd.mkdir(parents=True)
        (jd / "status.json").write_text(json.dumps({"state": "FAILED", "worker_crashed": True}), encoding="utf-8")
        view = pipeline.step_view(root, "jx-1", lambda p: json.loads(p.read_text(encoding="utf-8")) if p.exists() else None)
        self.assertIn("worker crashed", view["report_untrusted"])

    def test_pass_and_fail(self):
        self.assertEqual(self.run_plan(("ok", ["python", "-c", "pass"]))["verdict"], "PASS")
        res = self.run_plan(("ok", ["python", "-c", "pass"]), ("bad", ["python", "-c", "import sys; print('boom'); sys.exit(3)"]))
        self.assertEqual(res["verdict"], "FAIL")
        self.assertIn("boom", res["commands"][1]["output_tail"])
        self.assertTrue(res["verified_by_hub"])

    def test_executables_off_the_allowlist_are_refused(self):
        res = self.run_plan(("sh", ["cmd", "/c", "echo hi"]))
        self.assertEqual(res["verdict"], "REFUSED")
        self.assertEqual(res["commands"], [])

    def test_powershell_command_form_is_refused(self):
        res = self.run_plan(("ps", ["powershell", "-Command", "Get-Date"]))
        self.assertEqual(res["verdict"], "REFUSED")

    def test_cwd_cannot_escape_the_worktree(self):
        wt = Path(tempfile.mkdtemp())
        plan = {"source": "t", "commands": [{"name": "x", "argv": ["python", "-c", "pass"], "cwd": ".."}]}
        self.assertEqual(pipeline.run_tests(plan, wt, {})["verdict"], "REFUSED")

    def test_pythonpath_is_relative_to_command_cwd(self):
        wt = Path(tempfile.mkdtemp())
        src = wt / "package" / "src"
        src.mkdir(parents=True)
        (src / "sample.py").write_text("VALUE = 42\n", encoding="utf-8")
        plan = {"source": "t", "commands": [{"name": "import", "argv": ["python", "-c", "import sample; assert sample.VALUE == 42"],
                                               "cwd": "package", "env": {"PYTHONPATH": "src"}}]}
        self.assertEqual(pipeline.run_tests(plan, wt, {})["verdict"], "PASS")

    def test_test_env_cannot_restore_secrets_or_escape_worktree(self):
        wt = Path(tempfile.mkdtemp())
        for declaration in ({"TOKEN": "test"}, {"PYTHONPATH": "../outside"}, {"AIYE_TOP_GATE": 0}, "AIYE_TOP_GATE=off"):
            plan = {"source": "t", "commands": [{"name": "bad", "argv": ["python", "-c", "pass"], "env": declaration}]}
            self.assertEqual(pipeline.run_tests(plan, wt, {})["verdict"], "REFUSED")
        mixed = {"source": "t", "commands": [{"name": "ok", "argv": ["python", "-c", "pass"]},
                                               {"name": "bad", "argv": ["python", "-c", "pass"], "env": {"TOKEN": "test"}}]}
        self.assertEqual(pipeline.run_tests(mixed, wt, {})["verdict"], "REFUSED")

    def test_inherited_tuning_variables_do_not_reach_a_test_command(self):
        """HUB-TEST-ENV-001: the supervisor's AIYE_* (incl. what child_env refills from HKCU) must not decide a project's tests."""
        wt = Path(tempfile.mkdtemp())
        inherited = {"AIYE_RESERVE_TOP": "0.10", "AIYE_CODING_CEILING": "off", "PATH": os.environ["PATH"], "KEEP": "me"}
        argv = ["python", "-c", "import os, sys; sys.exit(0 if not [k for k in os.environ if k.startswith('AIYE_')] "
                                "and os.environ['KEEP'] == 'me' else 1)"]
        plan = {"source": "t", "commands": [{"name": "clean", "argv": argv, "timeout": 60}]}
        self.assertEqual(pipeline.run_tests(plan, wt, inherited)["verdict"], "PASS")

    def test_a_project_may_declare_the_tuning_its_own_tests_need(self):
        wt = Path(tempfile.mkdtemp())
        inherited = {"AIYE_RESERVE_TOP": "0.10", "PATH": os.environ["PATH"]}
        argv = ["python", "-c", "import os, sys; sys.exit(0 if os.environ.get('AIYE_RESERVE_TOP') == '0.42' "
                                "and 'AIYE_CODING_CEILING' not in os.environ else 1)"]
        plan = {"source": "t", "commands": [{"name": "declared", "argv": argv, "timeout": 60,
                                               "env": {"AIYE_RESERVE_TOP": "0.42"}}]}
        self.assertEqual(pipeline.run_tests(plan, wt, inherited)["verdict"], "PASS")

    def test_sanitised_env_keeps_everything_but_the_undeclared_tuning(self):
        env = {"PATH": "p", "AIYE_RESERVE_TOP": "0.10", "aiye_sampling": "1"}
        self.assertEqual(pipeline.sanitised_env(env, {}), {"PATH": "p"})
        self.assertEqual(pipeline.sanitised_env(env, {"AIYE_SAMPLING": "0", "PYTHONPATH": "src"}),
                         {"PATH": "p", "AIYE_SAMPLING": "0"})        # PYTHONPATH is resolved separately
        self.assertEqual(env["AIYE_RESERVE_TOP"], "0.10")            # the caller's own mapping is untouched


class InheritedTuningTests(unittest.TestCase):
    """Why run_tests scrubs instead of trusting a clean supervisor: child_env refills names from HKCU.

    A scrubbed os.environ is not enough. ``executor.child_env`` fills every name the process does not have
    from HKCU\\Environment, so a persisted AIYE_RESERVE_TOP (set with setx for the burn) comes back for the
    hub's test commands even when the supervisor itself was started without it.
    """

    @unittest.skipUnless(os.name == "nt", "child_env only reads the registry on Windows")
    def test_child_env_refills_a_tuning_variable_from_the_user_registry(self):
        from unittest.mock import patch
        import winreg
        values = [("AIYE_RESERVE_TOP", "0.10", winreg.REG_SZ)]

        def enum(_key, index):
            if index >= len(values):
                raise OSError("no more values")
            return values[index]

        with patch.object(winreg, "EnumValue", enum):
            self.assertEqual(ex.child_env()["AIYE_RESERVE_TOP"], "0.10")

    def test_the_hub_removes_it_again_before_it_runs_a_test_command(self):
        self.assertNotIn("AIYE_RESERVE_TOP", pipeline.sanitised_env({"AIYE_RESERVE_TOP": "0.10", "PATH": "p"}, {}))


class OrderTests(ExecBase):
    def submit(self, root, spec):
        return ex.submit(root, spec)

    def read_spec(self, root, jid):
        return ex.json_read(ex.job_dir(root, jid) / "spec.json")

    def test_order_with_a_repo_chains_author_and_review(self):
        repo = self.init_repo()
        rec = pipeline.create_order(self.root, {"goal": GOAL, "ticket": "T-1", "repo": str(repo), "outcome": "x", "review": {"prompt": "review it"},
                                                 "author": {"prompt": "do it", "agent": "codex"}}, self.submit, self.read_spec)
        a = self.read_spec(self.root, rec["jobs"]["author"])
        r = self.read_spec(self.root, rec["jobs"]["review"])
        self.assertTrue(a["run_tests"] and a["allow_edits"] and a["order_id"] == rec["order_id"])
        self.assertEqual((r["after"], r["ref"], r["mode"]), (rec["jobs"]["author"], "@after", "audit"))
        self.assertTrue(r["context_from_after"] and r["needs_tests_pass"])
        self.assertIn("codex", r["avoid"])

    def test_path_scope_applies_to_author_but_not_read_only_reviewer(self):
        repo = self.init_repo()
        rec = pipeline.create_order(
            self.root,
            {"goal": GOAL, "ticket": "T-2", "repo": str(repo),
             "path_scope": ["scripts", "tests"],
             "author": {"prompt": "do it", "agent": "codex"},
             "review": {"prompt": "review it"}},
            self.submit, self.read_spec,
        )
        author = self.read_spec(self.root, rec["jobs"]["author"])
        reviewer = self.read_spec(self.root, rec["jobs"]["review"])
        self.assertEqual(["scripts", "tests"], author["path_scope"])
        self.assertIsNone(reviewer.get("path_scope"))
        self.assertEqual("audit", reviewer["mode"])

    def order_body(self, **extra):
        return {"goal": GOAL, "outcome": "a text", "author": {"prompt": "write a poem", "agent": "codex"}, **extra}

    def test_repeating_the_same_order_returns_the_same_order_and_makes_no_new_jobs(self):
        first = pipeline.create_order(self.root, self.order_body(idempotency_key="k-1"), self.submit, self.read_spec)
        jobs = len(list((self.root / "jobs").glob("jx-*")))
        again = pipeline.create_order(self.root, self.order_body(idempotency_key="k-1"), self.submit, self.read_spec)
        self.assertEqual(again["order_id"], first["order_id"])
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(len(list((self.root / "jobs").glob("jx-*"))), jobs)

    def test_identical_content_without_a_key_is_also_deduplicated_in_the_window(self):
        first = pipeline.create_order(self.root, self.order_body(), self.submit, self.read_spec)
        again = pipeline.create_order(self.root, self.order_body(), self.submit, self.read_spec)
        self.assertEqual(again["order_id"], first["order_id"])
        other = pipeline.create_order(self.root, self.order_body(idempotency_key="different"), self.submit, self.read_spec)
        self.assertNotEqual(other["order_id"], first["order_id"])

    def test_supervisor_heartbeat_failure_after_the_order_is_saved_is_a_partial_acceptance_with_the_order_id(self):
        rec = pipeline.create_order(self.root, self.order_body(), self.submit, self.read_spec)

        def boom(root):
            raise RuntimeError("supervisor 1 did not acquire lock and write a fresh heartbeat")
        from unittest.mock import patch
        with patch.object(ex, "start_daemon", boom):
            out = ex.start_daemon_soft(self.root, rec)
        self.assertEqual(out["order_id"], rec["order_id"])
        self.assertFalse(out["supervisor"]["started"])
        self.assertIn("do NOT resubmit", out["partial_acceptance"])

    def test_an_order_without_a_goal_is_refused_with_restore_or_ask_instructions(self):
        with self.assertRaises(pipeline.GoalRequired) as cm:
            pipeline.create_order(self.root, {"author": {"prompt": "x", "agent": "codex"}}, self.submit, self.read_spec)
        self.assertIn("ASK THE OWNER in your own chat", str(cm.exception))
        self.assertFalse(list((self.root / "jobs").glob("jx-*")))                       # nothing was queued

    def test_goal_references_and_scenarios_reach_the_prompts_and_the_record(self):
        rec = pipeline.create_order(self.root, {"goal": GOAL, "references": ["README.md"], "scenarios": ["a user runs it"],
                                                 "author": {"prompt": "do it", "agent": "codex"}}, self.submit, self.read_spec)
        text = (ex.job_dir(self.root, rec["jobs"]["author"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("[ORDER BRIEF"))
        self.assertIn("GOAL: " + GOAL, text)
        self.assertIn("- README.md", text)
        self.assertIn("- a user runs it", text)
        self.assertEqual(rec["goal"], GOAL)

    def test_repo_less_order_is_a_text_job_without_tests(self):
        rec = pipeline.create_order(self.root, {"goal": GOAL, "outcome": "a text", "author": {"prompt": "write a poem", "agent": "codex"}},
                                    self.submit, self.read_spec)
        a = self.read_spec(self.root, rec["jobs"]["author"])
        self.assertFalse(rec["tests"])
        self.assertEqual((a["mode"], a["allow_edits"]), ("audit", False))
        self.assertFalse(a["run_tests"])

    def test_order_status_waits_then_reports(self):
        rec = pipeline.create_order(self.root, {"goal": GOAL, "author": {"prompt": "x", "agent": "codex"}}, self.submit, self.read_spec)
        st = pipeline.order_status(self.root, rec["order_id"], lambda p: ex.json_read_safe(p))
        self.assertEqual(st["verdict"], "RUNNING")
        with self.assertRaises(ValueError):
            pipeline.order_status(self.root, "od-000000000000", lambda p: None)

    def test_review_is_cancelled_when_hub_tests_failed(self):
        repo = self.init_repo()
        rec = pipeline.create_order(self.root, {"goal": GOAL, "repo": str(repo), "author": {"prompt": "x", "agent": "codex"},
                                                 "review": {"prompt": "r"}}, self.submit, self.read_spec)
        author = ex.job_dir(self.root, rec["jobs"]["author"])
        ex.json_write(author / "receipt.json", {"tests": {"verdict": "FAIL"}, "outcome": {"evidence": "COMMITTED"}})
        ex.json_write(author / "continuation.json", {})   # retry decision already made (no race-grace wait)
        ex.json_write(author / "status.json", {**ex.json_read(author / "status.json"), "state": "SUCCEEDED"})
        ex.schedule(self.root, {})
        st = ex.json_read(ex.job_dir(self.root, rec["jobs"]["review"]) / "status.json")
        self.assertEqual(st["state"], "CANCELLED")


class UntilGreenTests(OrderTests):
    FAIL = {"verdict": "FAIL", "commands": [{"name": "unit", "exit": 1, "seconds": 2, "output_tail": "AssertionError: version is None"}]}

    def order(self, **extra):
        repo = getattr(self, "_repo", None) or self.init_repo()
        self._repo = repo
        rec = pipeline.create_order(self.root, {"goal": GOAL, "repo": str(repo), "author": {"prompt": "x", "agent": "codex"}, "review": {"prompt": "r"},
                                                 "idempotency_key": "ug-" + uuid.uuid4().hex, **extra}, self.submit, self.read_spec)
        return rec, self.read_spec(self.root, rec["jobs"]["author"])

    def spawn(self, spec, jid, tests=None):
        return pipeline.spawn_fix(self.root, spec, jid, tests or self.FAIL, self.submit, ex.json_read_safe, ex.json_write)

    def test_a_failed_hub_test_queues_a_fix_from_the_test_output_and_moves_the_review_behind_it(self):
        rec, a = self.order()
        a.update(model="gpt-6-sol", owner_approved="Approval belongs only to the author")
        self.assertEqual((rec["fix_cycles"], a["fix_cycles_left"]), (2, 2))
        fid = self.spawn(a, rec["jobs"]["author"])
        f = self.read_spec(self.root, fid)
        self.assertEqual((f["after"], f["ref"], f["step_id"], f["fix_for"], f["fix_cycles_left"], f["mode"]), (rec["jobs"]["author"], "@after", "fix-1", rec["jobs"]["author"], 1, "code"))
        self.assertTrue(f["run_tests"] and f["allow_edits"])
        self.assertIsNone(f["owner_approved"])
        self.assertNotEqual(f["model"], "gpt-6-sol")
        self.assertIn("AssertionError: version is None", (ex.job_dir(self.root, fid) / "prompt.txt").read_text(encoding="utf-8"))
        self.assertEqual(self.read_spec(self.root, rec["jobs"]["review"])["after"], fid)                  # the review now waits for the fix, not the failed author
        self.assertEqual(ex.json_read(self.root / "orders" / (rec["order_id"] + ".json"))["jobs"]["fix-1"], fid)

    def test_fix_is_confined_to_the_authors_paths_and_inherits_the_scope(self):
        # bug-01MAAAGH280X: a fix for a global red baseline edited other services' tests
        rec, a = self.order()
        fid = self.spawn_with_paths(a, rec["jobs"]["author"], ["services/sl_comm/a.py", "services/sl_comm/tests/t.py"])
        f = self.read_spec(self.root, fid)
        self.assertEqual(f["fix_scope"], ["services/sl_comm", "services/sl_comm/tests"])
        self.assertIn("EDIT SCOPE", (ex.job_dir(self.root, fid) / "prompt.txt").read_text(encoding="utf-8"))

    def spawn_with_paths(self, spec, jid, paths):
        return pipeline.spawn_fix(self.root, spec, jid, self.FAIL, self.submit, ex.json_read_safe, ex.json_write, changed_paths=paths)

    def test_fix_of_a_router_picked_author_is_routed_so_a_provider_limit_can_retry(self):
        # bug-01MA5KB2NV8N: the fix was pinned to the author's gemini and died with its free-quota 429
        sent = []

        def capture(root, raw):
            sent.append(raw)
            return self.submit(root, raw)
        for locked, expected in ((False, "auto"), (True, "codex")):
            rec, a = self.order()
            a.update(agent_locked=locked, agent="codex", model_tier="cheap")
            pipeline.spawn_fix(self.root, a, rec["jobs"]["author"], self.FAIL, capture, ex.json_read_safe, ex.json_write)
            self.assertEqual(sent[-1]["agent"], expected)

    def test_the_second_round_chains_behind_the_first_and_stops_at_the_limit(self):
        rec, a = self.order(fix_cycles=2)
        f1 = self.spawn(a, rec["jobs"]["author"])
        other = {**self.FAIL, "commands": [{**c, "output_tail": "AssertionError: a different failure"} for c in self.FAIL["commands"]]}
        f2 = self.spawn(self.read_spec(self.root, f1), f1, other)                                       # progress: it now fails differently
        self.assertEqual(self.read_spec(self.root, f2)["step_id"], "fix-2")
        self.assertEqual(self.read_spec(self.root, rec["jobs"]["review"])["after"], f2)
        self.assertIsNone(self.spawn(self.read_spec(self.root, f2), f2))                                 # no rounds left: a human decides

    def test_the_same_failure_again_or_no_diagnostic_or_spent_budget_stops_the_ordinary_fix(self):
        rec, a = self.order(fix_cycles=3)
        f1 = self.spawn(a, rec["jobs"]["author"])
        self.assertIsNone(self.spawn(self.read_spec(self.root, f1), f1))                                 # same failure: NO_PROGRESS
        self.assertEqual(ex.json_read_safe(self.root / "orders" / f"{rec['order_id']}.json")["fix_stopped"], "NO_PROGRESS")
        rec2, a2 = self.order(fix_cycles=3)
        blind = {**self.FAIL, "commands": [{**c, "output_tail": ""} for c in self.FAIL["commands"]]}
        self.assertIsNone(self.spawn(a2, rec2["jobs"]["author"], blind))
        self.assertEqual(ex.json_read_safe(self.root / "orders" / f"{rec2['order_id']}.json")["fix_stopped"], "UNKNOWN_EVIDENCE")
        rec3, a3 = self.order(fix_cycles=3)
        path = self.root / "orders" / f"{rec3['order_id']}.json"
        r3 = ex.json_read_safe(path)
        r3["budget"] = {"max_tokens": 1000}
        ex.json_write(path, r3)
        ex.json_write(ex.job_dir(self.root, rec3["jobs"]["author"]) / "receipt.json", {"tokens": {"input": 900, "output": 200}})
        self.assertIsNone(self.spawn(a3, rec3["jobs"]["author"]))
        self.assertEqual(ex.json_read_safe(path)["fix_stopped"], "BUDGET")

    def test_no_fix_when_tests_passed_or_were_not_run_by_the_hub_or_the_step_is_not_code(self):
        rec, a = self.order()
        self.assertIsNone(self.spawn(a, rec["jobs"]["author"], {"verdict": "PASS", "commands": []}))
        self.assertIsNone(self.spawn(a, rec["jobs"]["author"], {"verdict": "ERROR", "commands": []}))
        self.assertIsNone(self.spawn({**a, "step_id": "review"}, rec["jobs"]["author"]))
        rec0, a0 = self.order(fix_cycles=0)
        self.assertIsNone(self.spawn(a0, rec0["jobs"]["author"]))

    def test_the_review_is_moved_behind_the_fix_when_the_failed_tests_belong_to_a_retry_of_the_author(self):
        rec, a = self.order()
        first, review = rec["jobs"]["author"], rec["jobs"]["review"]
        retry = ex.submit(self.root, self.spec(agent="codex", mode="code", allow_edits=True, repo=str(self._repo), order_id=rec["order_id"],
                                               step_id="author", run_tests=True, fix_cycles_left=2))
        ex.json_write(ex.job_dir(self.root, first) / "continuation.json", {"settled": True, "retry_job": retry})
        self.assertEqual(self.read_spec(self.root, review)["after"], first)                    # the review was ordered behind the FIRST attempt
        fid = self.spawn(self.read_spec(self.root, retry), retry)
        self.assertTrue(fid)
        self.assertEqual(self.read_spec(self.root, review)["after"], fid)                      # before: still `first` -> cancelled by the tests gate

    def test_order_status_judges_the_last_code_step(self):
        rec, a = self.order()
        fid = self.spawn(a, rec["jobs"]["author"])
        for jid, tests in ((rec["jobs"]["author"], "FAIL"), (fid, "PASS")):
            d = ex.job_dir(self.root, jid)
            ex.json_write(d / "receipt.json", {"tests": {"verdict": tests}, "outcome": {"evidence": "COMMITTED_BY_HUB"}})
            ex.json_write(d / "status.json", {**ex.json_read(d / "status.json"), "state": "SUCCEEDED"})
        ex.json_write(ex.job_dir(self.root, rec["jobs"]["review"]) / "status.json", {"state": "SUCCEEDED"})
        (ex.job_dir(self.root, rec["jobs"]["review"]) / "stdout.log").write_text("checked the diff\nREVIEW_VERDICT: PASS\n", encoding="utf-8")
        st = pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)
        self.assertEqual((st["verdict"], st["fix_rounds_used"]), ("READY_FOR_HUMAN_ACCEPTANCE", 1))
        ex.json_write(ex.job_dir(self.root, fid) / "receipt.json", {"tests": {"verdict": "FAIL"}, "outcome": {"evidence": "COMMITTED_BY_HUB"}})
        self.assertEqual(pipeline.order_status(self.root, rec["order_id"], ex.json_read_safe)["verdict"], "TESTS_FAILED")


class PipelineTestsRefTests(unittest.TestCase):
    def test_after_jobs_use_tests_ref_not_the_literal_after_token(self):
        spec = {"ref": "@after", "base_sha": "", "tests_ref": "abc123", "ref_sha": ""}
        self.assertEqual(ex.pipeline_tests_ref(spec), "abc123")
        self.assertEqual(ex.pipeline_tests_ref({**spec, "ref_sha": "def456"}), "def456")

    def test_ordinary_jobs_prefer_ref_sha_then_base_sha(self):
        spec = {"ref": "HEAD", "base_sha": "base1", "ref_sha": "sha1"}
        self.assertEqual(ex.pipeline_tests_ref(spec), "sha1")
        self.assertEqual(ex.pipeline_tests_ref({"ref": "main", "base_sha": "base1"}), "base1")

    def test_loop_repair_prefers_tests_ref_then_start_head(self):
        spec = {"ref": "@after", "tests_ref": "from-parent", "ref_sha": ""}
        self.assertEqual(ex.pipeline_tests_ref(spec, "starthead", loop_repair=True), "from-parent")
        self.assertEqual(ex.pipeline_tests_ref({"ref": "@after"}, "starthead", loop_repair=True), "starthead")


if __name__ == "__main__":
    unittest.main()
