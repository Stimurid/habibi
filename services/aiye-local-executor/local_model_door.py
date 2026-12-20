"""One door to the local LLMs on AORUS, enforced at executor_host_exec (owner 2026-12-20).

Why: 2026-12-20 17:12-17:24 the ChatGPT branch building Chiron-Didakt, through raw executor_host_exec on aorustim, took the first
Ollama tag (`(Invoke-RestMethod 11434/api/tags).models[0].name`, which is the 17 GB Inkling), then searched C:\\AI\\llm for *.gguf
and started its OWN second llama-server on :18957 with Qwen3-VL-2B (an 8k OCR model for pictures) and tried to hold a dialog with it.
Before that, chats kept dragging phi4-mini and qwen 7b into dialogs. Small models cannot hold a dialog with tens of kilotokens of
prompt: every such run only burns the caller's tokens and time (Proteus claim.bf6c341985b8). Hub jobs had no such calls: the
bypass is raw host exec, so the door stands there.

What it refuses (static scan of the command text, like dir_guard; a tripwire against the observed habit, not a sandbox):
  - starting a llama.cpp binary with a model: llama-server / llama-cli / llama-mtmd-cli / llama-run / llama-simple together with
    a *.gguf path or -m/--model (listing the folders or `Get-ChildItem ...\\llama-server.exe` alone passes);
  - text generation through Ollama: `ollama run` / `ollama.exe run`, or :11434 with /api/generate, /api/chat, /v1/chat/completions,
    /v1/completions (embeddings /api/embed, /api/embeddings and /api/tags pass: they are what Ollama is kept for).
What it does NOT touch: http://127.0.0.1:8089/v1 (the arbiter in front of the resident Qwen4; loads it on demand, queues up to 600 s),
the hub's own one-call scripts local_backends.py / local_mm.py / local_torch.py (they check the model's purpose themselves),
hub jobs (executor_submit) and the hub's own process (local_llm.py starts the resident server inside the hub, not via host exec).

Kill switch: environment AIYE_LOCAL_MODEL_DOOR=off for the supervisor/MCP process, or the file
C:\\AI\\llm\\aiye-executor\\local-model-door.off (owner's bench sessions). Refusals go to local-model-door.log.
Preview: python local_model_door.py check "<command>"
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

RULE = "LOCAL_MODEL_ONE_DOOR"
HOSTS = ("aorustim",)
OFF_FILE = Path(r"C:\AI\llm\aiye-executor\local-model-door.off")
LOG_PATH = Path(r"C:\AI\llm\aiye-executor\local-model-door.log")

_LLAMA_BIN = re.compile(r"llama-(?:server|cli|mtmd-cli|run|simple|gemma3-cli|qwen2vl-cli|llava-cli)(?:\.exe)?", re.I)
_MODEL_ARG = re.compile(r"\.gguf\b|(?<![\w-])(?:-m|--model|-hf|--hf-repo)(?:\s|=)", re.I)
_OLLAMA_RUN = re.compile(r"(?<![\w-])ollama(?:\.exe)?['\"]?\s+run(?![\w-])", re.I)
_OLLAMA_GEN = re.compile(r"(?::11434|ollama_host[^\n;]{0,80})[^\s'\"]*?/(?:api/generate|api/chat|v1/chat/completions|v1/completions)\b", re.I)
_OLLAMA_GEN2 = re.compile(r"11434[\s\S]{0,400}?/(?:api/generate|api/chat|v1/chat/completions|v1/completions)\b"
                          r"|/(?:api/generate|api/chat)\b[\s\S]{0,400}?11434", re.I)

RIGHT_WAY = (
    "Dialog / reasoning / long prompts with a local model: ONLY the resident Qwen4 (qwen4-35b-a3b, 2 slots x 64k). "
    "Call it OpenAI-style at http://127.0.0.1:8089/v1/chat/completions with model \"qwen4-35b-a3b\": the arbiter loads it on demand "
    "(1-3 min) and queues you up to 600 s when both slots are busy; never start a second server. Or submit a hub job: "
    "executor_submit agent=local model=local/qwen4-35b-a3b. Pictures/audio (OCR, speech): "
    "python services/aiye-local-executor/local_backends.py --model qwen3-vl-2b --image <file> --prompt \"<what to read>\" "
    "(one bounded call). Embeddings: Ollama :11434/api/embed with bge-m3 / qwen3-embedding. "
    "The 2-4B models (qwen3-vl-2b, internvl3-2b, qwen25-omni-3b, granite, phi4-mini, torch research LMs) cannot hold a dialog. "
    "Full list with each model's purpose: python services/aiye-local-executor/local_backends.py --list")


def enabled() -> bool:
    if os.environ.get("AIYE_LOCAL_MODEL_DOOR", "on").strip().lower() in ("off", "0", "false", "no"):
        return False
    return not OFF_FILE.exists()


def guarded_host(host: str) -> bool:
    return str(host) in HOSTS


def check(command: str) -> dict[str, Any] | None:
    """Refusal dict for a command that brings up / talks to a local LLM outside the one door, else None."""
    text = command or ""
    why = ""
    if _LLAMA_BIN.search(text) and _MODEL_ARG.search(text):
        why = "starts its own llama.cpp process with a model file"
    elif _OLLAMA_RUN.search(text):
        why = "runs text generation in Ollama (ollama run)"
    elif _OLLAMA_GEN.search(text) or _OLLAMA_GEN2.search(text):
        why = "asks Ollama :11434 for text generation (/api/generate, /api/chat or /v1 completions)"
    if not why:
        return None
    return {"ok": False, "denied": RULE, "rule": RULE, "why": why,
            "error": f"{RULE}: refused, the command {why}. {RIGHT_WAY}",
            "how_to_proceed": RIGHT_WAY}


def log_refusal(host: str, command: str, verdict: dict[str, Any]) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host, "why": verdict.get("why"),
                                "cmd": command[:600]}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) >= 3 and sys.argv[1] == "check":
        v = check(" ".join(sys.argv[2:]))
        print(json.dumps(v or {"ok": True, "rule": RULE, "note": "passes the door"}, ensure_ascii=False, indent=1))
        return
    print(__doc__)


if __name__ == "__main__":
    main()
