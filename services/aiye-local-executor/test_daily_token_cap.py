import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import block
import daily_token_cap as cap


class DailyPaidTokenCapTests(unittest.TestCase):
    def setUp(self):
        _hold=__import__("unittest.mock").mock.patch.object(cap,"HOLD_ENFORCED",True); _hold.start(); self.addCleanup(_hold.stop)  # exercises the hold mechanism; the shipped default is off (owner 2026-12-14)
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "jobs").mkdir()
        (self.root / "jobs-archive").mkdir()
        (self.root / cap.FILE).write_text(json.dumps({
            "enabled": True, "timezone": "Europe/Moscow", "limit_tokens": 300000,
            "clients": ["HESTIA"],
            "paid_agents": ["claude", "codex", "codex2", "cursor", "opencode", "anthropic"],
            "exempt_agents": ["tyumgu", "mai", "openrouter"],
            "reservation_tokens": 150000, "max_parallel_paid": 1,
        }), encoding="utf-8")
        self.now = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)

    def job(self, jid, *, agent="codex", client="HESTIA", ended="2026-10-26T10:00:00+00:00",
            usage=None, tokens=None):
        folder = self.root / "jobs" / jid
        folder.mkdir()
        (folder / "spec.json").write_text(json.dumps({"agent": agent, "client": client}), encoding="utf-8")
        receipt = {"agent": agent, "ended_at": ended}
        if usage is not None:
            receipt["usage_tokens"] = usage
        if tokens is not None:
            receipt["tokens"] = tokens
        (folder / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")

    def test_moscow_day_and_cache_excluded(self):
        self.job("jx-before", ended="2026-10-25T20:59:59+00:00", usage=999999)
        self.job("jx-start", ended="2026-10-25T21:00:00+00:00",
                 tokens={"input": 10000, "output": 20000, "cache": 9999999, "source": "measured"})
        st = cap.status(self.root, self.now)
        self.assertEqual(st["day"], "2026-10-26")
        self.assertEqual(st["spent_tokens"], 30000)
        self.assertEqual(st["window_start"], "2026-10-25T21:00:00+00:00")

    def test_usage_tokens_preferred_and_free_or_other_client_exempt(self):
        self.job("jx-paid", usage=120000,
                 tokens={"input": 1, "output": 2, "cache": 3, "source": "measured"})
        self.job("jx-free", agent="openrouter", usage=900000)
        self.job("jx-qwen", agent="mai", usage=900000)
        self.job("jx-other", client="CHATGPT", usage=900000)
        st = cap.status(self.root, self.now)
        self.assertEqual(st["spent_tokens"], 120000)
        self.assertEqual(st["counted_jobs"], 1)

    def test_unknown_is_fail_closed_and_dynamically_blocks_paid(self):
        self.job("jx-unknown")
        st = cap.status(self.root, self.now)
        self.assertTrue(st["admission_closed"])
        self.assertEqual(st["reason"], "PAID_TOKEN_USAGE_UNKNOWN")
        # A client-scoped HESTIA cap is NOT a global provider block.
        self.assertTrue({"claude", "codex", "codex2"}.isdisjoint(block.agents(self.root)))
        self.assertNotIn("openrouter", cap.capped_agents(self.root))
        # admission() normally asks for the real clock. Freeze its status
        # to the historical test date, without weakening its client filter.
        with patch.object(cap, "status", return_value=st):
            hestia = cap.admission(self.root, {"client": "HESTIA", "agent": "codex"}, [])
            self.assertEqual(hestia["action"], "block")
            self.assertEqual(hestia["reason"], "PAID_TOKEN_USAGE_UNKNOWN")
            self.assertIsNone(cap.admission(
                self.root, {"client": "METAXY", "agent": "codex"}, []))
            self.assertIsNone(cap.admission(
                self.root, {"client": "METAXY", "agent": "claude"}, []))

    def test_reservation_closes_before_limit_and_resets_next_day(self):
        self.job("jx-spent", usage=180000)
        st = cap.status(self.root, self.now)
        self.assertTrue(st["admission_closed"])
        self.assertEqual(st["reason"], "DAILY_PAID_TOKEN_RESERVATION_UNAVAILABLE")
        tomorrow = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
        fresh = cap.status(self.root, tomorrow)
        self.assertFalse(fresh["admission_closed"])
        self.assertEqual(fresh["spent_tokens"], 0)

    def test_admission_waits_for_one_running_paid_job(self):
        spec = {"agent": "codex", "client": "HESTIA"}
        decision = cap.admission(self.root, spec, [{"agent": "opencode", "client": "HESTIA"}])
        self.assertEqual(decision["action"], "wait")
        self.assertEqual(decision["reason"], "DAILY_PAID_TOKEN_MAX_PARALLEL")
        self.assertIsNone(cap.admission(self.root, {"agent": "openrouter", "client": "HESTIA"}, []))


    def archive(self, jid):
        (self.root / "jobs" / jid).rename(self.root / "jobs-archive" / jid)

    def test_archive_retains_spent_and_closed_admission(self):
        self.job("jx-retained", usage=300000)
        self.archive("jx-retained")
        st = cap.status(self.root, self.now)
        self.assertEqual(st["spent_tokens"], 300000)
        self.assertEqual(st["reason"], "DAILY_PAID_TOKEN_CAP_EXHAUSTED")

    def test_identical_duplicate_counts_once(self):
        self.job("jx-dup", usage=120000)
        shutil.copytree(self.root / "jobs" / "jx-dup", self.root / "jobs-archive" / "jx-dup")
        st = cap.status(self.root, self.now)
        self.assertEqual(st["spent_tokens"], 120000)
        self.assertEqual(st["counted_jobs"], 1)

    def test_conflicting_duplicate_refuses(self):
        self.job("jx-dup", usage=120000)
        dst = self.root / "jobs-archive" / "jx-dup"
        shutil.copytree(self.root / "jobs" / "jx-dup", dst)
        rec = json.loads((dst / "receipt.json").read_text())
        rec["usage_tokens"] = 1
        (dst / "receipt.json").write_text(json.dumps(rec))
        st = cap.status(self.root, self.now)
        self.assertTrue(st["admission_closed"])
        self.assertIn("jx-dup", st["unknown_jobs"])

    def test_archive_without_receipt_fails_closed(self):
        self.job("jx-missing", usage=1)
        self.archive("jx-missing")
        (self.root / "jobs-archive" / "jx-missing" / "receipt.json").unlink()
        self.assertEqual(cap.status(self.root, self.now)["reason"], "PAID_TOKEN_HISTORY_INCOMPLETE")

    def test_unknown_usage_zero_not_free(self):
        self.job("jx-zero", usage=0, tokens={"source": "unknown", "input": 0, "output": 0})
        self.assertEqual(cap.status(self.root, self.now)["reason"], "PAID_TOKEN_USAGE_UNKNOWN")

    def test_previous_day_archive_not_counted(self):
        self.job("jx-old", ended="2026-10-25T20:59:59+00:00", usage=900000)
        self.archive("jx-old")
        self.assertEqual(cap.status(self.root, self.now)["spent_tokens"], 0)

    def test_history_bound_fails_closed(self):
        self.job("jx-one", usage=1)
        with patch.object(cap, "MAX_HISTORY_FOLDERS", 0):
            self.assertEqual(cap.status(self.root, self.now)["reason"], "PAID_TOKEN_HISTORY_INCOMPLETE")

    def test_hold_all_agents_clients_even_when_client_cap_disabled(self):
        cfg = json.loads((self.root / cap.FILE).read_text())
        cfg["enabled"] = False
        (self.root / cap.FILE).write_text(json.dumps(cfg))
        for agent in ("local", "opencode", "codex", "openrouter", "tyumgu", "cursor", "auto"):
            for client in ("HESTIA", "CHATGPT", "AIYE", ""):
                got = cap.admission(self.root, {"repo": "darpush", "agent": agent, "client": client}, [])
                self.assertEqual(got["reason"], "PROJECT_OWNER_HOLD:DARPUSH")
        self.assertIsNone(cap.admission(self.root, {"repo": "another-project", "agent": "codex"}, []))

    def test_hold_canonical_path_and_alias(self):
        root = self.root / "canonical-project"
        root.mkdir()
        with patch.object(cap, "HELD_PROJECT_REPOS", {"darpush": str(root)}):
            self.assertEqual(cap.project_hold_refusal(self.root, {"repo": str(root / ".")}),
                             "PROJECT_OWNER_HOLD:DARPUSH")
        self.assertEqual(cap.project_hold_refusal(self.root, {"repo": "Vazuf"}),
                         "PROJECT_OWNER_HOLD:DARPUSH")

    def test_archived_parent_and_retry_keep_hold(self):
        parent = self.root / "jobs-archive" / "jx-111111111111"
        parent.mkdir()
        (parent / "spec.json").write_text(json.dumps({"repo": "darpush"}))
        child = self.root / "jobs" / "jx-222222222222"
        child.mkdir()
        (child / "spec.json").write_text(json.dumps({"repo": "another-project", "parent": parent.name}))
        for link in ("parent", "retry_of", "fix_for", "loop_review_of"):
            got = cap.project_hold_refusal(self.root, {"repo": "another-project", link: child.name})
            self.assertEqual(got, "PROJECT_OWNER_HOLD:DARPUSH")

    def test_unrelated_client_ticket_do_not_define_project(self):
        self.assertIsNone(cap.project_hold_refusal(self.root, {"repo": "another-project", "client": "VAZUF",
                                                               "ticket": "VAZUF-EXAMPLE"}))

    def test_exact_worker_and_execute_refuse_before_any_model_action(self):
        import ast
        from unittest.mock import Mock
        tree = ast.parse(Path(__file__).with_name("executor.py").read_text(encoding="utf-8"))
        selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_run_job", "execute")]
        self.assertEqual(len(selected), 2)
        held = {"repo": "darpush", "agent": "local"}
        status = Mock()
        globals_ = {"Path": Path, "daily_token_cap": cap, "job_dir": lambda root, jid: root / jid,
                    "json_read_safe": lambda *a: held, "json_read": lambda *a: held,
                    "job_status": lambda *a: {"state": "QUEUED"}, "set_status": status}
        exec(compile(ast.Module(body=selected, type_ignores=[]), "executor.py", "exec"), globals_)
        # No provider/model/daemon function is available to the extracted code.
        # A gate running too late would fail instead of returning CANCELLED.
        globals_["_run_job"](self.root, "jx-test")
        globals_["execute"](self.root, "jx-test")
        self.assertEqual(status.call_count, 2)
        for c in status.call_args_list:
            self.assertEqual(c.args[2], "CANCELLED")
            self.assertEqual(c.kwargs["reason"], "PROJECT_OWNER_HOLD:DARPUSH")



if __name__ == "__main__":
    unittest.main()


class HoldDisabledByDefaultTests(unittest.TestCase):
    def test_default_never_blocks(self):
        self.assertFalse(cap.HOLD_ENFORCED)
        self.assertIsNone(cap.project_hold_refusal(Path('.'), {'repo': 'Vazuf'}))
