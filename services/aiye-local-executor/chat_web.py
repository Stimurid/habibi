"""deepseek_web / qwen_web / zai_web: hub agents that ask the DeepSeek, Qwen and Z.ai WEB chats (chat.deepseek.com, chat.qwen.ai, chat.z.ai) through the
local chat-dom endpoints. Same contract as gemini_web.py (which stays as it is); one table instead of a copy per provider.

Owner 2026-12-22 (zai_web 2026-12-23; Z.ai sometimes answers an automated send with a slider captcha that only a person may solve, signed in too). Endpoints: tools/chat_dom of the HYDRA repo (D:\\projects\\projecth), one server per provider, ports 47311 (deepseek) / 47312 (qwen) / 47314 (zai), each with its
own Chrome profile (deepseek-chrome / qwen-chrome / zai-chrome, logged in by the owner by hand), its own governor and tripwires. One job = one request = one NEW chat.

Rules: free web chat only, no paid fallback; a usage limit, captcha, tripwire, kill switch, missing login or dead endpoint ends the job with a `HUMAN:` line, nothing
retries or bypasses; the hub never touches passwords or profiles; no prompt or answer text is logged (receipt: lengths, timings, SHA-256 of the answer).
Explicit `--agent` only: these agents are in no routing rule.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

AGENTS = {
    "deepseek_web": {"provider": "deepseek", "label": "DeepSeek", "model": "deepseek-web/deepseek", "port": 47311, "profile": "deepseek-chrome",
                     "site": "https://chat.deepseek.com/"},
    "qwen_web": {"provider": "qwen", "label": "Qwen", "model": "qwen-web/qwen", "port": 47312, "profile": "qwen-chrome", "site": "https://chat.qwen.ai/"},
    "zai_web": {"provider": "zai", "label": "Z.ai", "model": "zai-web/glm", "port": 47314, "profile": "zai-chrome", "site": "https://chat.z.ai/"},
}
MAX_PROMPT_CHARS = 30000          # one slow governed turn: keep prompts short (the endpoint itself allows 600000)
TIMEOUT = 330.0                   # a little above the endpoint's own 300 s completion timeout
CHARS_PER_TOKEN = 4
RECEIPTS = "chat_web_receipts.jsonl"


class HumanStop(Exception):
    """The job must stop and a person has to act. str(exc) always starts with `HUMAN:`."""

    def __init__(self, agent: str, kind: str, detail: str):
        super().__init__(f"HUMAN: {agent} {kind}: {detail}")
        self.kind = kind


def spec(agent: str) -> dict[str, Any]:
    return AGENTS[agent]


def url_env(agent: str) -> str:
    return f"AIYE_{agent.upper()}_URL"


def token_env(agent: str) -> str:
    return f"AIYE_{agent.upper()}_TOKEN"


def default_url(agent: str) -> str:
    return f"http://127.0.0.1:{AGENTS[agent]['port']}"


def base_url(agent: str) -> str:
    return (os.environ.get(url_env(agent)) or default_url(agent)).rstrip("/")


def _headers(agent: str) -> dict[str, str]:
    h = {"content-type": "application/json"}
    if os.environ.get(token_env(agent)):
        h["authorization"] = "Bearer " + os.environ[token_env(agent)]
    return h


def _error_info(raw: bytes) -> tuple[str, str]:
    try:
        err = (json.loads(raw.decode("utf-8", errors="replace")) or {}).get("error") or {}
        return str(err.get("type") or ""), str(err.get("message") or "")[:300]
    except ValueError:
        return "", raw[:200].decode("utf-8", errors="replace")


def _hints(agent: str) -> dict[str, str]:
    s = AGENTS[agent]
    return {
        "login_required": f"{s['label']} login missing in the {s['profile']} profile: the owner logs in once by hand, see tools/chat_dom/README.md (one-time login)",
        "provider_tripped": f"tripwire/circuit breaker open (limit, captcha, unusual traffic or account action): look at the {s['label']} window; no bypass, wait for the cool-down",
        "rate_limited": f"chat_dom governor or {s['label']} usage limit: wait for Retry-After; no second account, no paid fallback",
        "killed": "chat_dom kill switch is set (POST /admin/resume or delete state/machine/chat_dom/KILL)",
        "unauthorized": f"chat_dom token mismatch: set {token_env(agent)} to the server's --token",
    }


def estimate_tokens(text: str) -> int:
    return -(-len(text or "") // CHARS_PER_TOKEN) if text else 0


def ask(agent: str, prompt: str, url: str | None = None, timeout: float = TIMEOUT) -> dict[str, Any]:
    """One new-chat request. Returns {"text", "prompt_tokens", "completion_tokens", "x"} or raises HumanStop / RuntimeError.
    Token counts are chat-dom's character estimates; when it reports none they are estimated here (chars / 4)."""
    s = AGENTS[agent]
    base = (url or base_url(agent)).rstrip("/")
    body = json.dumps({"model": f"chat-dom/{s['provider']}", "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    req = urllib.request.Request(base + "/v1/chat/completions", body, _headers(agent), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(65536)
        finally:
            e.close()
        kind, msg = _error_info(raw)
        hints = _hints(agent)
        if kind in hints:
            retry = e.headers.get("Retry-After") if e.headers else None
            raise HumanStop(agent, kind, hints[kind] + (f" (Retry-After {retry}s)" if retry else "") + (f" [{msg}]" if msg else "")) from None
        raise RuntimeError(f"{agent} endpoint HTTP {e.code} {kind}: {msg}") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        if isinstance(e, TimeoutError) or "timed out" in str(e).lower():
            raise RuntimeError(f"{agent} endpoint timeout after {timeout}s") from None
        raise HumanStop(agent, "endpoint_down", f"nothing answers at {base}: start `python -m tools.chat_dom.server --provider {s['provider']} "
                                                 f"--accept-terms-risk` in D:\\projects\\projecth (profile {s['profile']} logged in by the owner)") from None
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    usage = data.get("usage") or {}
    x = data.get("x_chat_dom") or {}
    text = (msg.get("content") or "").strip()
    return {"text": text,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0) or estimate_tokens(prompt),
            "completion_tokens": int(usage.get("completion_tokens") or 0) or estimate_tokens(text),
            "x": {k: x.get(k) for k in ("continues", "truncated", "timings", "finish_reason") if k in x}}


def health(agent: str, url: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """GET /health of the endpoint (no chat turn, no governor budget). {"ok": False, ...} when it does not answer."""
    base = (url or base_url(agent)).rstrip("/")
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "/health", headers=_headers(agent)), timeout=timeout) as r:
            return {"ok": True, **json.loads(r.read())}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "error": type(e).__name__}


def write_receipt(root: Path, agent: str, job: str | None, prompt: str, result: dict[str, Any] | None, seconds: float, outcome: str) -> None:
    """Lengths, timings and a hash only: never the prompt or the answer."""
    text = (result or {}).get("text") or ""
    rec = {"at_ms": int(time.time() * 1000), "job": job, "agent": agent, "model": AGENTS[agent]["model"], "outcome": outcome,
           "prompt_chars": len(prompt), "answer_chars": len(text), "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else "",
           "seconds": round(seconds, 1), "new_chat": True, "estimated": True, "endpoint": base_url(agent), **((result or {}).get("x") or {})}
    try:
        with (Path(root) / RECEIPTS).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
