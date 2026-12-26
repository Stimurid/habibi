"""Owner 2026-12-20: local LLMs through one door. host exec may not start its own llama-server with a stray GGUF or chat with Ollama;
small models only for their own purpose (Proteus claim.bf6c341985b8)."""
from __future__ import annotations

import test_support  # noqa: F401  (hermetic env; test_hermetic_env requires it first)
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_relay_hub_tools as hr  # noqa: E402
import local_backends as lb  # noqa: E402
import local_model_door as door  # noqa: E402

# the command the Chiron chat really sent at 17:13 (hx-6193c136fa), shortened
CHIRON_1713 = ("$d='C:\\projects\\CHIRON\\CHIRON_TMP\\didakt07-lab'; Set-Location $d; "
               "$server='C:\\AI\\llm\\llama-b13171-cuda12.4\\llama-server.exe';"
               "$model='C:\\AI\\llm\\models\\gguf-cand\\qwen3-vl-2b\\Qwen3-VL-2B-Instruct-Q8_0.gguf'; "
               "Start-Process $server -ArgumentList '-m',$model,'--port','18957'")
CHIRON_1712 = ("$m=(Invoke-RestMethod http://127.0.0.1:11434/api/tags).models[0].name; $b=@{model=$m;prompt='Hi';stream=$false}"
               " | ConvertTo-Json; Invoke-RestMethod http://127.0.0.1:11434/api/generate -Method Post -Body $b")


class DoorTest(unittest.TestCase):
    def test_refuses_own_llama_server_with_a_gguf(self):
        v = door.check(CHIRON_1713)
        self.assertEqual(v["rule"], door.RULE)
        self.assertIn("8089", v["error"])
        self.assertIn("qwen4-35b-a3b", v["error"])

    def test_refuses_ollama_generation_and_ollama_run(self):
        self.assertIsNotNone(door.check(CHIRON_1712))
        self.assertIsNotNone(door.check("ollama run phi4-mini:3.8b 'hello'"))
        self.assertIsNotNone(door.check("& C:\\AI\\llm\\ollama\\ollama.exe run qwen3-vl"))
        self.assertIsNotNone(door.check("curl.exe -s http://127.0.0.1:11434/v1/chat/completions -d '{}'"))

    def test_lets_listing_embeddings_and_the_right_door_through(self):
        for ok in ("Get-ChildItem C:\\AI\\llm\\llama-*\\llama-server.exe | Select-Object -ExpandProperty FullName",
                   "Get-ChildItem C:\\AI\\llm\\models -Filter '*.gguf' -Recurse",
                   "Invoke-RestMethod http://127.0.0.1:11434/api/tags",
                   "Invoke-RestMethod http://127.0.0.1:11434/api/embed -Method Post -Body '{\"model\":\"bge-m3\",\"input\":\"x\"}'",
                   "curl.exe -s http://127.0.0.1:8089/v1/chat/completions -d '{\"model\":\"qwen4-35b-a3b\"}'",
                   "python services/aiye-local-executor/local_backends.py --model qwen3-vl-2b --image a.png --prompt read",
                   "git status --short"):
            self.assertIsNone(door.check(ok), ok)

    def test_host_exec_guard_refuses_before_running(self):
        with patch.object(door, "enabled", return_value=True), patch.object(door, "log_refusal"), \
                patch.object(hr, "_audit") as audit, patch.dict(os.environ, {"AIYE_DIR_GUARD": "off"}):
            r = hr.guard_refusal("aorustim", CHIRON_1713, "exec")
        self.assertEqual(r["denied"], door.RULE)
        self.assertIsNone(r["exit"])
        self.assertEqual(audit.call_args.args[0]["denied"], door.RULE)

    def test_kill_switch_and_other_hosts(self):
        with patch.dict(os.environ, {"AIYE_LOCAL_MODEL_DOOR": "off"}):
            self.assertFalse(door.enabled())
        self.assertFalse(door.guarded_host("server1"))


class PurposeTest(unittest.TestCase):
    def test_only_the_resident_qwen_is_a_dialog_model(self):
        self.assertTrue(lb.passport("local/qwen4-35b-a3b")["dialog"])
        self.assertTrue(lb.passport("qwen3.6-uncensored")["dialog"])
        for m in ("qwen3-vl-2b", "internvl3-2b", "qwen25-omni-3b", "granite-40-h-tiny", "phi4-mini", "pythia-2.8b", "bge-m3"):
            self.assertFalse(lb.passport(m)["dialog"], m)

    def test_vision_model_without_image_is_refused_with_the_right_way(self):
        with self.assertRaisesRegex(lb.PurposeRefused, "needs an image.*qwen4-35b-a3b"):
            lb.check_purpose("local/qwen3-vl-2b")
        self.assertEqual(lb.check_purpose("qwen3-vl-2b", image="a.png")["needs"], "image")
        with self.assertRaisesRegex(lb.PurposeRefused, "image or audio"):
            lb.check_purpose("qwen25-omni-3b")
        lb.check_purpose("qwen25-omni-3b", audio="a.wav")

    def test_research_and_control_models_need_a_named_experiment(self):
        for m in ("phi4-mini", "phi4-mini:3.8b", "pythia-2.8b", "olmoe-1b-7b"):
            with self.assertRaisesRegex(lb.PurposeRefused, "experiment"):
                lb.check_purpose(m)
            lb.check_purpose(m, experiment=True)

    def test_embedders_never_generate(self):
        for m in ("bge-m3", "qwen3-embedding:0.6b"):
            with self.assertRaisesRegex(lb.PurposeRefused, "embeddings only"):
                lb.check_purpose(m, experiment=True)

    def test_short_text_extraction_model_passes(self):
        self.assertIsNone(lb.check_purpose("granite-40-h-tiny")["needs"])
        self.assertIsNone(lb.check_purpose("local/qwen4-35b-a3b")["only"])


if __name__ == "__main__":
    unittest.main()
