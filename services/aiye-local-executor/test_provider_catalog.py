"""provider_catalog: daily model catalog of MAI/TyumGU, fallback inside one provider, adaptation of the hub. The network is faked; no key is read."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diagnose
import direct
import provider_catalog as pc
from test_executor import ExecBase
import executor as ex

MODELS = {"data": [{"id": i} for i in ("qwen3.8-27b", "qwen3.8-flash-next", "DeepSeek-V4-Flash", "deepseek-v4.1-flash", "bge-m3", "whisper-large-v3", "hunyuan-ocr")]}
INFO = {"data": [
    {"model_name": "qwen3.8-27b", "model_info": {"mode": "chat", "max_input_tokens": 262144, "max_output_tokens": 65536}},
    {"model_name": "qwen3.8-flash-next", "model_info": {"mode": "chat", "max_input_tokens": 262144, "max_output_tokens": 32768}},
    {"model_name": "DeepSeek-V4-Flash", "model_info": {"mode": None, "max_input_tokens": 1048576, "max_output_tokens": 393216}},
    {"model_name": "deepseek-v4.1-flash", "model_info": {"max_input_tokens": 1048576}},
    {"model_name": "bge-m3", "model_info": {"mode": "embedding", "max_input_tokens": 8192}},
]}
FALLBACKS = {"premium": ["mai/qwen3.8-27b", "mai/DeepSeek-V4-Flash"], "cheap": ["mai/qwen3.8-flash-next"]}


def row(context=None):
    return {"chat": True, "context": context, "output": None, "mode": "chat", "reasoning": None, "tools": None}


def catalog(**extra):
    base = pc.parse_catalog(MODELS, INFO)
    base.update(extra)
    return base


class CatalogBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)


class ParseAndCompare(CatalogBase):
    def test_parse_marks_chat_models_and_reads_limits(self):
        c = catalog()
        self.assertEqual({m for m, v in c.items() if v["chat"]}, {"qwen3.8-27b", "qwen3.8-flash-next", "DeepSeek-V4-Flash", "deepseek-v4.1-flash"})
        self.assertEqual((c["qwen3.8-27b"]["context"], c["qwen3.8-27b"]["output"]), (262144, 65536))
        self.assertFalse(c["bge-m3"]["chat"])
        self.assertFalse(c["whisper-large-v3"]["chat"])          # no /model/info row: the id decides

    def test_no_info_endpoint_still_gives_a_catalog_with_unknown_limits(self):
        c = pc.parse_catalog(MODELS, None)
        self.assertIsNone(c["qwen3.8-27b"]["context"])
        self.assertTrue(c["qwen3.8-27b"]["chat"])

    def test_snapshot_compare_added_removed_changed(self):
        old, _ = pc.save(self.root, "mai", catalog(**{"Qwen3.5-122B-A10B": row(262144)}))
        new_models = catalog()
        new_models["qwen4-9b"] = row(1000)
        new_models["qwen3.8-flash-next"] = {**new_models["qwen3.8-flash-next"], "context": 131072}
        snap, diff = pc.save(self.root, "mai", new_models)
        self.assertEqual(diff["removed"], ["Qwen3.5-122B-A10B"])
        self.assertEqual(diff["removed_chat"], ["Qwen3.5-122B-A10B"])
        self.assertEqual(diff["added"], ["qwen4-9b"])
        self.assertEqual(list(diff["changed"]), ["qwen3.8-flash-next"])
        self.assertNotEqual(old["hash"], snap["hash"])
        self.assertTrue((pc.state_dir(self.root) / "mai.prev.json").exists())      # the previous snapshot is kept

    def test_identical_table_has_the_same_hash_and_no_diff(self):
        a, _ = pc.save(self.root, "mai", catalog(), now=1000.0)
        b, diff = pc.save(self.root, "mai", catalog(), now=2000.0)
        self.assertEqual(a["hash"], b["hash"])
        self.assertEqual((diff["added"], diff["removed"], diff["changed"]), ([], [], {}))


class RefreshAndSweep(CatalogBase):
    def test_refresh_failure_is_a_record_not_an_exception_and_leaves_the_snapshot(self):
        pc.save(self.root, "mai", catalog())

        def boom(_p):
            raise RuntimeError("HTTP 503 Bearer sk-abcdef123456")
        rec = pc.refresh(self.root, "mai", boom)
        self.assertFalse(rec["ok"])
        self.assertNotIn("sk-abcdef123456", rec["error"])
        self.assertEqual(len(pc.load(self.root, "mai")["models"]), 7)

    def test_empty_answer_does_not_wipe_the_snapshot(self):
        pc.save(self.root, "mai", catalog())
        rec = pc.refresh(self.root, "mai", lambda _p: {})
        self.assertFalse(rec["ok"])
        self.assertEqual(len(pc.load(self.root, "mai")["models"]), 7)

    def test_tick_runs_daily_skips_closed_gate_and_respects_switch(self):
        calls = []

        def fetch(p):
            calls.append(p)
            return catalog()
        t0 = 1_800_000_000.0
        self.assertEqual({r["provider"] for r in pc.tick(self.root, t0, fetch=fetch, is_open=lambda p: p == "mai")}, {"mai"})   # tyumgu gate closed
        self.assertEqual(calls, ["mai"])
        self.assertEqual(pc.tick(self.root, t0 + 3600, fetch=fetch, is_open=lambda p: True)[0]["provider"], "tyumgu")        # mai is fresh
        self.assertEqual(pc.tick(self.root, t0 + 2 * 3600, fetch=fetch, is_open=lambda p: True), [])
        self.assertEqual(len(pc.tick(self.root, t0 + 25 * 3600, fetch=fetch, is_open=lambda p: True)), 2)                    # a day later
        pc.set_config(self.root, "enabled", False)
        self.assertEqual(pc.tick(self.root, t0 + 99 * 3600, fetch=fetch, is_open=lambda p: True), [])
        self.assertEqual(len(pc.tick(self.root, t0 + 99 * 3600, force=True, fetch=fetch, is_open=lambda p: True)), 2)
        self.assertTrue(list(pc.state_dir(self.root).glob("journal-*.jsonl")))

    def test_failed_sweep_is_not_retried_every_tick(self):
        n = []

        def boom(p):
            n.append(p)
            raise RuntimeError("down")
        t0 = 1_800_000_000.0
        pc.tick(self.root, t0, fetch=boom, is_open=lambda p: p == "mai")
        pc.tick(self.root, t0 + 600, fetch=boom, is_open=lambda p: p == "mai")
        self.assertEqual(n, ["mai"])


class Fallback(CatalogBase):
    def setUp(self):
        super().setUp()
        pc.save(self.root, "mai", catalog())

    def test_dead_model_is_one_absent_from_snapshot_or_rejected(self):
        self.assertTrue(pc.is_dead(self.root, "mai", "mai/Qwen3.5-122B-A10B"))
        self.assertFalse(pc.is_dead(self.root, "mai", "mai/qwen3.8-27b"))
        self.assertTrue(pc.is_dead(self.root, "mai", "mai/bge-m3"))                 # listed but not a chat model
        pc.record_rejected(self.root, "mai", "mai/qwen3.8-27b")
        self.assertTrue(pc.is_dead(self.root, "mai", "mai/qwen3.8-27b"))
        self.assertFalse(pc.is_dead(Path(tempfile.mkdtemp()), "mai", "mai/anything"))   # no snapshot, no rejection: alive

    def test_rejection_expires(self):
        pc.record_rejected(self.root, "mai", "qwen3.8-27b", now=time.time() - pc.REJECTED_TTL_S - 5)
        self.assertFalse(pc.is_dead(self.root, "mai", "mai/qwen3.8-27b"))

    def test_substitute_prefers_the_owner_list_within_the_same_provider(self):
        self.assertEqual(pc.substitute(self.root, "mai", "mai/Qwen3.5-122B-A10B", "premium", FALLBACKS), "mai/qwen3.8-27b")
        pc.record_rejected(self.root, "mai", "mai/qwen3.8-27b")
        self.assertEqual(pc.substitute(self.root, "mai", "mai/Qwen3.5-122B-A10B", "premium", FALLBACKS), "mai/DeepSeek-V4-Flash")

    def test_the_same_dead_model_is_never_returned(self):
        for _ in range(4):
            sub = pc.substitute(self.root, "mai", "mai/Qwen3.5-122B-A10B", "premium", FALLBACKS)
            self.assertIsNotNone(sub)
            self.assertFalse(pc.is_dead(self.root, "mai", sub))
            pc.record_rejected(self.root, "mai", sub)
        self.assertIsNone(pc.substitute(self.root, "mai", "mai/Qwen3.5-122B-A10B", "premium", FALLBACKS))   # provider exhausted: caller moves on

    def test_unlisted_new_model_becomes_a_candidate_by_size_but_not_a_rung(self):
        pc.save(self.root, "mai", catalog(**{"qwen4-70b": row(100000)}))
        self.assertEqual(pc.substitute(self.root, "mai", "mai/gone", "premium", {}), "mai/qwen4-70b")          # strongest by size when the owner list is silent
        self.assertEqual(pc.substitute(self.root, "mai", "mai/gone", "cheap", {}), "mai/qwen3.8-flash-next")   # smallest for the cheap rung
        tiers = json.loads((Path(ex.__file__).parent / "models.json").read_text(encoding="utf-8"))["tiers"]["mai"]
        self.assertNotIn("qwen4-70b", json.dumps(tiers))

    def test_uncensored_models_are_never_auto_picked(self):
        pc.save(self.root, "tyumgu", {"qwen3.8-27b-w4a16-awq": row(), "qwen3.6-27b-uncensored-aggressive-w4a16-awq": row()})
        self.assertEqual(pc.substitute(self.root, "tyumgu", "tyumgu/gone", "premium", {}), "tyumgu/qwen3.8-27b-w4a16-awq")

    def test_limits_come_from_the_snapshot(self):
        self.assertEqual(pc.model_limits(self.root, "mai", "mai/qwen3.8-flash-next"), {"context": 262144, "output": 32768})
        self.assertIsNone(pc.model_limits(self.root, "mai", "mai/nope"))
        self.assertEqual(direct.prompt_cap(None), direct.MAX_PROMPT_CHARS)
        self.assertEqual(direct.prompt_cap(8192), (8192 - 4000) * 2)               # a shrunken window lowers the cap
        self.assertEqual(direct.prompt_cap(10_000_000), direct.MAX_PROMPT_CHARS)   # and a bigger one never raises it

    def test_real_models_json_ladder_and_fallbacks_are_consistent(self):
        data = json.loads((Path(ex.__file__).parent / "models.json").read_text(encoding="utf-8"))
        self.assertNotIn("Qwen3.5-122B-A10B", json.dumps(data["tiers"]))
        for provider in pc.PROVIDERS:
            for rung, model in data["tiers"][provider].items():
                self.assertIn(model, data["catalog_fallbacks"][provider][rung])


class Diagnosis(unittest.TestCase):
    ERR = ('HTTP 400 from https://api-ai.mai.ru: {"error":{"message":"/chat/completions: Invalid model name passed in model=Qwen3.5-122B-A10B. '
           'Call `/v1/models` to view available models for your key.","type":"invalid_request_error","code":"400"}}')

    def test_invalid_model_is_its_own_class_and_retries_the_same_provider_first(self):
        d = diagnose.classify({"agent": "mai", "model": "mai/Qwen3.5-122B-A10B"}, "FAILED", 1, "", self.ERR, 1.0, 500)
        self.assertEqual((d["class"], d["autorepair"], d["outcome"]), ("model_unavailable", "retry_same", "recoverable_availability"))

    def test_other_agents_keep_the_old_behaviour(self):
        d = diagnose.classify({"agent": "codex", "model": "x"}, "FAILED", 1, "", self.ERR, 1.0, 500)
        self.assertNotEqual(d["class"], "model_unavailable")


class AutorepairFallback(ExecBase):
    def make_failed_job(self, model, tier="premium"):
        with mock.patch.object(ex.block, "agents", return_value=set()):
            jid = ex.submit(self.root, self.spec(agent="mai", kind="reasoning", model=model, prompt="Explain briefly why the sky is blue."))
        folder = ex.job_dir(self.root, jid)
        sp = ex.json_read(folder / "spec.json")
        sp["model_tier"] = tier
        return jid, folder, sp

    def test_dead_model_retries_on_another_model_of_the_same_provider_and_never_repeats(self):
        pc.save(self.root, "mai", catalog())
        jid, folder, sp = self.make_failed_job("mai/Qwen3.5-122B-A10B")
        diag = {"class": "model_unavailable", "autorepair": "retry_same", "evidence": "Invalid model name"}
        with mock.patch.object(ex.block, "agents", return_value=set()):
            new = ex.autorepair(self.root, jid, folder, sp, diag)
        retry = ex.json_read(ex.job_dir(self.root, new) / "spec.json")
        self.assertEqual(retry["agent"], "mai")
        self.assertNotEqual(retry["model"], "mai/Qwen3.5-122B-A10B")
        self.assertFalse(pc.is_dead(self.root, "mai", retry["model"]))
        self.assertTrue(pc.is_dead(self.root, "mai", "mai/Qwen3.5-122B-A10B"))

    def test_provider_with_nothing_left_hands_over_to_another_provider(self):
        pc.save(self.root, "mai", {"only-embedding": {**row(), "chat": False, "mode": "embedding"}})
        jid, folder, sp = self.make_failed_job("mai/Qwen3.5-122B-A10B")
        diag = {"class": "model_unavailable", "autorepair": "retry_same", "evidence": "Invalid model name"}
        with mock.patch.object(ex.block, "agents", return_value=set()):
            new = ex.autorepair(self.root, jid, folder, sp, diag)
        if new:
            self.assertNotEqual(ex.json_read(ex.job_dir(self.root, new) / "spec.json")["agent"], "mai")

    def test_tier_resolution_skips_a_dead_model_at_submit(self):
        pc.save(self.root, "mai", catalog())
        model, sub = ex.catalog_live_model(self.root, "mai", "mai/Qwen3.5-122B-A10B", "premium", "explicit_tier")
        self.assertEqual((model, sub["from"]), ("mai/qwen3.8-27b", "mai/Qwen3.5-122B-A10B"))
        same, none = ex.catalog_live_model(self.root, "mai", "mai/Qwen3.5-122B-A10B", "premium", "explicit_model")
        self.assertEqual((same, none), ("mai/Qwen3.5-122B-A10B", None))             # the caller's explicit model is not rewritten
        self.assertEqual(ex.catalog_live_model(self.root, "codex", "gpt-6-sol", "premium", "explicit_tier"), ("gpt-6-sol", None))


class SelfCheckSummary(CatalogBase):
    def test_change_is_information_not_an_anomaly(self):
        import watch
        pc.save(self.root, "mai", catalog(**{"Qwen3.5-122B-A10B": row(1)}))
        rec = pc.refresh(self.root, "mai", lambda _p: catalog())
        pc.journal(self.root, rec)
        s = pc.summary(self.root)
        self.assertEqual(s["mai"]["last_change"]["removed"], ["Qwen3.5-122B-A10B"])
        snap = watch.collect(self.root, limits=True, pid_alive=lambda _p: True, port_open=lambda _p: True, branch_repo=None)
        self.assertIn("provider_catalog", snap)
        self.assertFalse([a for a in snap["anomalies"] if "Qwen3.5" in a["text"]])
        self.assertIn("набор моделей провайдеров изменился", snap["line"])


if __name__ == "__main__":
    unittest.main()
