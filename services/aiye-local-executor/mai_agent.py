"""Hub-native compact tool-loop runner for Qwen MAI small code units — what tyumgu_agent.py is for TyumGU.

Owner 2026-10-26 (HUB-MAI-EXPAND-001): after answer-only classify/analyze/review, MAI may carry a SMALL,
well-specified coding unit through this loop instead of being refused with MAI_DIRECT_ONLY. Eligibility
lives in routing_rules.json under `mai_miniagent` (prompt length and named-file count). A unit over those
limits, or AIYE_MAI_MINIAGENT=off, stays MAI_DIRECT_ONLY: MAI never falls through to opencode.

The institute key is resolved from `secret://llm/mai/api-key` inside this process (same as direct_run.py)
and is never written to env, argv, workspace files, prompt, stdout or stderr.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
_LLM_SHELL = HERE.parents[1] / "packages" / "llm_shell" / "src"
if str(_LLM_SHELL) not in sys.path:
    sys.path.insert(0, str(_LLM_SHELL))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import tyumgu_agent as ta  # noqa: E402

ROUTING_RULES = HERE / "routing_rules.json"
_DEFAULT_LIMITS = {"max_prompt_chars": 6000, "max_files": 5}
MAI_KEY_URI = "secret://llm/mai/api-key"
import mai_endpoint  # noqa: E402
MAI_BASE_URL = mai_endpoint.base_url()
MAI_TIMEOUT = int(os.environ.get("AIYE_MAI_TIMEOUT") or ta.HTTP_TIMEOUT)
ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
_SK_TOKEN = re.compile(r"sk-[A-Za-z0-9._~-]{8,}")
_BEARER = re.compile(r"Bearer\s+\S+", re.IGNORECASE)


def _redact(text: str) -> str:
    return _BEARER.sub("***", _SK_TOKEN.sub("***", text or ""))


def _ssl_context(url: str):
    if not url.lower().startswith("https://") or "mai.ru" not in url.lower():
        return None
    from aorus_llm.profiles import RUSSIAN_TRUSTED_CA_BUNDLE
    return ssl.create_default_context(cafile=RUSSIAN_TRUSTED_CA_BUNDLE)


def _limits() -> dict[str, int]:
    try:
        cfg = json.loads(ROUTING_RULES.read_text(encoding="utf-8")).get("mai_miniagent") or {}
        return {"max_prompt_chars": int(cfg.get("max_prompt_chars", _DEFAULT_LIMITS["max_prompt_chars"])),
                "max_files": int(cfg.get("max_files", _DEFAULT_LIMITS["max_files"]))}
    except (OSError, ValueError, TypeError):
        return dict(_DEFAULT_LIMITS)


named_files = ta.named_files
PathEscape = ta.PathEscape


def eligible(spec: dict[str, Any] | None, prompt_text: str) -> bool:
    """Data-driven unit-size rule (routing_rules.json: mai_miniagent). Same exclusions as tyumgu_agent."""
    spec = spec or {}
    if spec.get("project_target") or spec.get("actor_mount") or spec.get("goal_doc"):
        return False
    if spec.get("sensitive") or spec.get("structured"):
        return False
    limits = _limits()
    if len(prompt_text or "") > limits["max_prompt_chars"]:
        return False
    return len(named_files(prompt_text)) <= limits["max_files"]


def argv(model: str, workspace: Path, spec: dict[str, Any] | None = None) -> list[str]:
    spec = spec or {}
    model_id = model.split("/", 1)[1] if "/" in model else model
    args = [sys.executable, str(HERE / "mai_agent.py"), "--workspace", str(workspace), "--model", model_id]
    override = mai_endpoint.base_url()
    if override != mai_endpoint.DIRECT:
        args += ["--base-url", override]
    repo, base_ref = spec.get("repo"), spec.get("base_sha") or spec.get("ref")
    if repo and base_ref:
        args += ["--repo", str(repo), "--base-ref", str(base_ref)]
    return args


def post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: int = MAI_TIMEOUT) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, json.dumps(body).encode("utf-8"),
                                 {"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(url)) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = _redact(e.read().decode("utf-8", "replace"))[:600]
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": {"message": raw}}
    except TimeoutError as e:
        return 0, {"error": {"message": _redact(f"timeout: {type(e).__name__}: {e}")}}
    except urllib.error.URLError as e:
        return 0, {"error": {"message": _redact(f"unreachable: {type(e).__name__}: {e}")}}


def _usage_of(data: dict[str, Any]) -> dict[str, int]:
    u = data.get("usage") or {}
    return {"input": int(u.get("prompt_tokens") or u.get("input_tokens") or 0),
            "output": int(u.get("completion_tokens") or u.get("output_tokens") or 0),
            "cache_read": int(u.get("cache_read") or 0),
            "cache_write": int(u.get("cache_write") or 0)}


class MaiAgent(ta.TyumguAgent):
    """Same tool loop as TyumGU; the key stays in this process and is never logged."""

    def __init__(self, workspace: Path, model: str, base_url: str, key: str,
                 allowlist: dict[str, Any] | None = None, max_turns: int = ta.MAX_TURNS_DEFAULT,
                 post: Callable[..., tuple[int, dict[str, Any]]] = post_json):
        super().__init__(workspace, model, base_url, allowlist, max_turns=max_turns, post=post)
        self._key = key
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self._key}

    def run(self, task: str) -> dict[str, Any]:
        inner = self.post

        def counting(url: str, headers: dict[str, str], body: dict[str, Any], timeout: int = MAI_TIMEOUT) -> tuple[int, dict[str, Any]]:
            status, data = inner(url, headers, body, timeout)
            if isinstance(data, dict) and status and status < 400:
                got = _usage_of(data)
                for k in self.usage:
                    self.usage[k] += got.get(k, 0)
            return status, data

        self.post = counting
        try:
            result = super().run(task)
        finally:
            self.post = inner
        result["usage"] = dict(self.usage)
        return result


def _resolve_key() -> str:
    from aorus_llm import secrets as llm_secrets
    key = llm_secrets.resolve(MAI_KEY_URI)
    if not key:
        raise SystemExit("MAI SecretRef unavailable: " + MAI_KEY_URI)
    return key


def _record_usage(model: str, usage: dict[str, int], seconds: float) -> None:
    rec = {"at_ms": int(time.time() * 1000), "agent": "mai", "model": model,
           "job": os.environ.get("AIYE_EXEC_JOB_ID"), "seconds": round(seconds, 1),
           "cost_usd": 0.0, **usage}
    try:
        with (ROOT / "direct_usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--base-url", default=MAI_BASE_URL)
    ap.add_argument("--repo")
    ap.add_argument("--base-ref")
    ap.add_argument("--max-turns", type=int, default=ta.MAX_TURNS_DEFAULT)
    a = ap.parse_args()
    from aorus_llm import gates
    if not gates.is_open("mai"):
        print("MAI_DIRECT_ONLY: owner gate mai is closed", file=sys.stderr)
        return 1
    task = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    workspace = Path(a.workspace)
    allowlist = ta.resolve_allowlist(a.repo, a.base_ref, workspace)
    key = _resolve_key()
    t0 = time.time()
    try:
        agent = MaiAgent(workspace, a.model, a.base_url, key, allowlist, max_turns=a.max_turns)
        result = agent.run(task)
    finally:
        key = None
    _record_usage(a.model if "/" in a.model else f"mai/{a.model}", result.get("usage") or {}, time.time() - t0)
    print(result["answer"])
    print(_redact(f"mai mini-agent: {result['turns']} turns, {result['tool_calls']} tool calls, "
                  f"protocol={result['protocol']}, stop={result['stop_reason']}"), file=sys.stderr)
    return 0 if result["stop_reason"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
