"""HUB-MODEL-GONE-001: a model named in models.json/routing_rules.json that the opencode CLI no longer offers
must be caught cheaply (no subprocess on the submit path) and must not silently kill jobs."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import executor as ex
import models_check as mc
from test_executor import ExecBase

FAKE_OPENCODE_MODELS = """\
minimax/MiniMax-M3
minimax/MiniMax-M3.1-Flash
minimax/MiniMax-M3.1-Flash-coding-plan
minimax/MiniMax-M3.1-Flash-cn
openrouter/cohere/north-mini-code:free
openrouter/nvidia/nemotron-3-super-120b-a12b:free
openrouter/nvidia/nemotron-3-ultra-550b-a55b:free
anthropic/claude-sonnet-5-5
local/qwen4-35b-a3b
opencode/subq-savant-1.4-free
"""


class ParseAndListTests(unittest.TestCase):
    def test_parse_skips_blanks_and_keeps_provider_slash_model_ids(self):
        ids = mc._parse(FAKE_OPENCODE_MODELS)
        self.assertIn("minimax/MiniMax-M3.1-Flash", ids)
        self.assertIn("anthropic/claude-sonnet-5-5", ids)
        self.assertNotIn("", ids)

    def test_parse_drops_banners_and_separators_with_no_slash(self):
        ids = mc._parse("Available models:\n---\n\nminimax/MiniMax-M3\n\n")
        self.assertEqual(ids, ["minimax/MiniMax-M3"])

    def test_the_catalogue_is_read_with_the_broker_keys_the_executor_gives_a_real_job(self):
        """Regression 2026-11-23: a bare `opencode models` has no keys, so anthropic/* and openrouter/* looked gone."""
        import types
        fake = types.SimpleNamespace(resolve=lambda uri: "k-for-" + uri.rsplit("/", 2)[-2])
        with patch.dict("os.environ", {}, clear=False), patch.dict(sys.modules, {"aorus_llm": types.SimpleNamespace(secrets=fake),
                                                                              "aorus_llm.secrets": fake}):
            for name in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
                import os
                os.environ.pop(name, None)
            env = mc._catalogue_env()
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k-for-anthropic")
        self.assertEqual(env["OPENROUTER_API_KEY"], "k-for-openrouter")

    def test_an_unresolvable_key_is_left_out_not_fatal(self):
        import types
        def boom(uri):
            raise RuntimeError("no such secret")
        fake = types.SimpleNamespace(resolve=boom)
        with patch.dict(sys.modules, {"aorus_llm": types.SimpleNamespace(secrets=fake), "aorus_llm.secrets": fake}):
            env = mc._catalogue_env()
        self.assertIsInstance(env, dict)

    def test_list_models_is_none_when_the_cli_is_not_on_path(self):
        with patch.object(mc, "_tool_path", return_value=None):
            self.assertIsNone(mc.list_models())

    def test_list_models_is_none_on_timeout_and_never_raises(self):
        with patch.object(mc, "_tool_path", return_value="opencode"), \
             patch.object(mc.subprocess, "run", side_effect=subprocess.TimeoutExpired("opencode", 20)):
            self.assertIsNone(mc.list_models())

    def test_list_models_is_none_on_nonzero_exit(self):
        fake = subprocess.CompletedProcess(["opencode", "models"], returncode=1, stdout="", stderr="boom")
        with patch.object(mc, "_tool_path", return_value="opencode"), \
             patch.object(mc.subprocess, "run", return_value=fake):
            self.assertIsNone(mc.list_models())

    def test_list_models_parses_a_real_exit_zero_run(self):
        fake = subprocess.CompletedProcess(["opencode", "models"], returncode=0, stdout=FAKE_OPENCODE_MODELS, stderr="")
        with patch.object(mc, "_tool_path", return_value="opencode"), \
             patch.object(mc.subprocess, "run", return_value=fake):
            ids = mc.list_models()
        self.assertIn("minimax/MiniMax-M3", ids)


class CachedModelsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_fresh_cache_is_reused_without_calling_the_cli_again(self):
        def boom():
            raise AssertionError("lister must not run while the cache is fresh")
        mc.cached_models(self.root, now=1000.0, lister=lambda: ["a/b"])
        got = mc.cached_models(self.root, now=1000.0 + mc.CACHE_SECONDS - 1, lister=boom)
        self.assertEqual(got, ["a/b"])

    def test_stale_cache_triggers_a_fresh_list(self):
        mc.cached_models(self.root, now=1000.0, lister=lambda: ["a/b"])
        got = mc.cached_models(self.root, now=1000.0 + mc.CACHE_SECONDS + 1, lister=lambda: ["c/d"])
        self.assertEqual(got, ["c/d"])

    def test_a_failed_refresh_falls_back_to_the_stale_list_rather_than_nothing(self):
        mc.cached_models(self.root, now=1000.0, lister=lambda: ["a/b"])
        got = mc.cached_models(self.root, now=1000.0 + mc.CACHE_SECONDS + 1, lister=lambda: None)
        self.assertEqual(got, ["a/b"])

    def test_no_cache_and_a_failed_list_is_none(self):
        self.assertIsNone(mc.cached_models(self.root, now=1000.0, lister=lambda: None))


class ConfiguredIdsTests(unittest.TestCase):
    def test_collects_only_the_three_opencode_cli_agents_and_records_where(self):
        models_cfg = {
            "tiers": {
                "opencode": {"cheap": "minimax/MiniMax-M3.1-Flash", "standard": "minimax/MiniMax-M3"},
                "claude": {"cheap": "haiku"},
            },
            "coding_ceiling": {"opencode": {"models": ["minimax/MiniMax-M3.1-Flash", "minimax/MiniMax-M3"]}},
            "top_models": {"claude": {"models": ["opus"]}},
        }
        routing_cfg = {
            "rules": [{"name": "code_default", "pick": [{"agent": "opencode", "model": "minimax/MiniMax-M3"},
                                                        {"agent": "claude", "model": ""}]}],
            "default": [{"agent": "anthropic", "model": "anthropic/claude-sonnet-5-5"}],
        }
        found = mc.configured_ids(models_cfg, routing_cfg)
        self.assertIn("minimax/MiniMax-M3.1-Flash", found)
        self.assertIn("tiers.opencode.cheap", found["minimax/MiniMax-M3.1-Flash"])
        self.assertIn("coding_ceiling.opencode", found["minimax/MiniMax-M3.1-Flash"])
        self.assertIn("minimax/MiniMax-M3", found)
        self.assertIn("routing_rules.rule.code_default", found["minimax/MiniMax-M3"])
        self.assertIn("anthropic/claude-sonnet-5-5", found)
        # claude is not one of CHECKED_AGENTS (it does not run through the opencode CLI): never collected.
        self.assertNotIn("haiku", found)
        self.assertNotIn("opus", found)
        # an empty model="" (the CLI's own default, used by several picks) is not a real id.
        self.assertNotIn("", found)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.models_path = self.root / "models.json"
        self.routing_path = self.root / "routing_rules.json"
        self.models_path.write_text(json.dumps({
            "tiers": {"opencode": {"cheap": "minimax/MiniMax-M2.7", "standard": "minimax/MiniMax-M3"}},
        }), encoding="utf-8")
        self.routing_path.write_text(json.dumps({"rules": [], "default": []}), encoding="utf-8")

    def test_missing_model_is_reported_with_where_and_result_is_cached_to_disk(self):
        result = mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                          lister=lambda: ["minimax/MiniMax-M3"], now=1000.0)
        self.assertFalse(result["unknown"])
        self.assertEqual([m["model"] for m in result["missing"]], ["minimax/MiniMax-M2.7"])
        self.assertEqual(result["missing"][0]["where"], ["tiers.opencode.cheap"])
        on_disk = json.loads((self.root / mc.PROBLEMS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["missing"], result["missing"])

    def test_nothing_missing_when_the_catalogue_has_everything_configured(self):
        result = mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                          lister=lambda: ["minimax/MiniMax-M2.7", "minimax/MiniMax-M3"], now=1000.0)
        self.assertEqual(result["missing"], [])
        self.assertFalse(result["unknown"])

    def test_cli_unavailable_is_unknown_not_a_false_positive(self):
        result = mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                          lister=lambda: None, now=1000.0)
        self.assertTrue(result["unknown"])
        self.assertEqual(result["missing"], [])

    def test_check_never_raises_even_when_configured_ids_blows_up(self):
        with patch.object(mc, "configured_ids", side_effect=RuntimeError("boom")):
            result = mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                              lister=lambda: ["minimax/MiniMax-M3"], now=1000.0)
        self.assertTrue(result["unknown"])
        self.assertEqual(result["missing"], [])

    def test_a_failed_check_does_not_erase_the_last_good_missing_list(self):
        mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                 lister=lambda: ["minimax/MiniMax-M3"], now=1000.0)
        self.assertEqual(mc.missing_ids(self.root), {"minimax/MiniMax-M2.7"})
        with patch.object(mc, "configured_ids", side_effect=RuntimeError("boom")):
            result = mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                              lister=lambda: ["minimax/MiniMax-M3"], now=2000.0)
        self.assertTrue(result["unknown"])
        self.assertEqual(mc.missing_ids(self.root), {"minimax/MiniMax-M2.7"})

    def test_read_problems_and_missing_ids_read_without_a_fresh_check(self):
        mc.check(self.root, models_path=self.models_path, routing_path=self.routing_path,
                 lister=lambda: ["minimax/MiniMax-M3"], now=1000.0)
        self.assertEqual(mc.missing_ids(self.root), {"minimax/MiniMax-M2.7"})
        self.assertEqual(mc.read_problems(self.root)["missing"][0]["model"], "minimax/MiniMax-M2.7")

    def test_missing_ids_is_empty_set_for_an_unchecked_root(self):
        empty_root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(empty_root, ignore_errors=True))
        self.assertEqual(mc.missing_ids(empty_root), set())
        self.assertEqual(mc.missing_ids(None), set())


class RealConfigConsistencyTests(unittest.TestCase):
    """Regression guard for the actual repo models.json/routing_rules.json: running check() against today's
    real opencode/openrouter/anthropic catalogue (faked here) must not flag a model the owner just fixed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_current_cheap_tier_is_not_minimax_m2_7(self):
        cfg = ex.json_read(mc.HERE / "models.json")
        self.assertNotEqual(cfg["tiers"]["opencode"]["cheap"], "minimax/MiniMax-M2.7")
        self.assertNotIn("minimax/MiniMax-M2.7", cfg["coding_ceiling"]["opencode"]["models"])

    def test_check_against_todays_real_config_finds_nothing_missing_when_m3_1_flash_exists(self):
        # Exercises the REAL models.json/routing_rules.json (mc.HERE's defaults): a fake catalogue standing
        # in for `opencode models` that already contains every id the owner's fix introduced.
        # The openrouter :free ids rotate (openrouter_free_refresh.py rewrites them Mon/Thu from the live catalogue, which
        # only picks ids the CLI offers), so the fake catalogue carries whatever openrouter ids the real config names today.
        configured = mc.configured_ids(ex.json_read(mc.HERE / "models.json"), ex.json_read(mc.HERE / "routing_rules.json"))
        rotating = [m for m in configured if m.startswith("openrouter/") and m.endswith(":free")]
        result = mc.check(self.root, lister=lambda: mc._parse(FAKE_OPENCODE_MODELS) + rotating)
        self.assertEqual(result["missing"], [])


class RoutingAndAdviceIntegrationTests(ExecBase):
    """route() must skip a candidate whose resolved model is configured but gone, and validate()'s advice
    must warn when an explicit/resolved job still names one (HUB-MODEL-GONE-001)."""

    def write_problems(self, *models: str) -> None:
        ex.json_write(self.root / mc.PROBLEMS_FILE, {
            "schema": "AIYE_MODEL_PROBLEMS_v0.1", "checked_at": "2026-10-21T00:00:00+00:00",
            "unknown": False, "missing": [{"model": m, "where": ["tiers.opencode.cheap"]} for m in models],
        })

    def test_auto_routing_prefers_cursor_by_default_then_opencode(self):
        # cursor composer-2.5 leads the code rules since 2026-10-26; opencode is the next provider.
        self.assertEqual(ex.route({"kind": "code"}, self.root)["agent"], "cursor")
        self.assertEqual(ex.route({"kind": "code", "avoid": ["cursor"]}, self.root)["agent"], "opencode")

    def test_auto_routing_skips_opencode_when_its_rule_model_is_missing(self):
        self.write_problems("minimax/MiniMax-M3")
        routed = ex.route({"kind": "code", "avoid": ["cursor"]}, self.root)     # cursor out of the way: opencode would be next
        self.assertNotEqual(routed["agent"], "opencode")

    def test_validate_warns_when_the_resolved_model_is_configured_but_gone(self):
        self.write_problems("minimax/MiniMax-M3")
        clean = ex.validate(self.spec(agent="opencode", model="minimax/MiniMax-M3", role="implement"), self.root)
        self.assertIn("configured_model_missing", [a["code"] for a in clean["advice"]])

    def test_validate_is_quiet_when_nothing_is_missing(self):
        clean = ex.validate(self.spec(agent="opencode", model="minimax/MiniMax-M3", role="implement"), self.root)
        self.assertNotIn("configured_model_missing", [a["code"] for a in clean["advice"]])


if __name__ == "__main__":
    unittest.main()
