"""gemini_web: the hub agent that asks the Gemini WEB chat (gemini.google.com, owner's own Google account) through the local chat-dom endpoint.

Owner 2026-12-14. The endpoint is tools/chat_dom of the HYDRA repo (D:\\projects\\projecth): Playwright, a dedicated Chrome profile (gemini-chrome), an
OpenAI-compatible /v1/chat/completions, its own governor (cadence + daily budget), tripwires (captcha / unusual traffic / usage limit / account action) and a
kill switch. This module is only the CLIENT: one job = one request = one NEW chat (stateless, no X-Chat-Session), the answer text is the job's stdout.

Rules, none of them negotiable:
* free web chat only, no paid fallback: any refusal ends the job.
* a usage limit, a captcha / "unusual traffic" page, a tripwire, a closed breaker, a kill switch, a missing login or a dead endpoint end the job with a line that
  starts with `HUMAN:`. Nothing here retries, solves, waits it out or switches account; Retry-After is only reported.
* the hub never touches the Google password or the profile; the owner's one manual step is the login in the gemini-chrome profile (see chat_dom/README.md).
* no prompt or answer text is logged; the receipt keeps lengths, timings and a SHA-256 of the answer.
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

MODEL = "gemini-web/gemini"
DEFAULT_URL = "http://127.0.0.1:47313"          # chat_dom DEFAULT_PORTS["gemini"]; 8765/8791 belong to the hub itself
URL_ENV = "AIYE_GEMINI_WEB_URL"
TOKEN_ENV = "AIYE_GEMINI_WEB_TOKEN"              # optional bearer token of the chat_dom server (--token)
TIMEOUT = 330.0                                  # a little above the endpoint's own 300 s completion timeout
RECEIPTS = "gemini_web_receipts.jsonl"


class HumanStop(Exception):
    """The job must stop and a person has to act. str(exc) always starts with `HUMAN:`."""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"HUMAN: gemini_web {kind}: {detail}")
        self.kind = kind


def base_url() -> str:
    return (os.environ.get(URL_ENV) or DEFAULT_URL).rstrip("/")


def _headers() -> dict[str, str]:
    h = {"content-type": "application/json"}
    if os.environ.get(TOKEN_ENV):
        h["authorization"] = "Bearer " + os.environ[TOKEN_ENV]
    return h


def _error_info(raw: bytes) -> tuple[str, str]:
    try:
        err = (json.loads(raw.decode("utf-8", errors="replace")) or {}).get("error") or {}
        return str(err.get("type") or ""), str(err.get("message") or "")[:300]
    except ValueError:
        return "", raw[:200].decode("utf-8", errors="replace")


# chat_dom error type -> what the owner has to do. Anything listed here is a HUMAN stop.
_HUMAN_HINTS = {
    "login_required": "Google login missing in the gemini-chrome profile: run the one-time login from tools/chat_dom/README.md",
    "provider_tripped": "tripwire/circuit breaker open (limit, captcha, unusual traffic or account action): look at the Gemini window; no bypass, wait for the cool-down",
    "rate_limited": "chat_dom governor or Gemini usage limit: wait for Retry-After; no second account, no paid fallback",
    "killed": "chat_dom kill switch is set (POST /admin/resume or delete state/machine/chat_dom/KILL)",
    "unauthorized": f"chat_dom token mismatch: set {TOKEN_ENV} to the server's --token",
}


def ask(prompt: str, url: str | None = None, timeout: float = TIMEOUT) -> dict[str, Any]:
    """One new-chat request. Returns {"text", "prompt_tokens", "completion_tokens", "x"} or raises HumanStop / RuntimeError."""
    base = (url or base_url()).rstrip("/")
    body = json.dumps({"model": "chat-dom/gemini", "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    req = urllib.request.Request(base + "/v1/chat/completions", body, _headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(65536)
        finally:
            e.close()
        kind, msg = _error_info(raw)
        if kind in _HUMAN_HINTS:
            retry = e.headers.get("Retry-After") if e.headers else None
            raise HumanStop(kind, _HUMAN_HINTS[kind] + (f" (Retry-After {retry}s)" if retry else "") + (f" [{msg}]" if msg else "")) from None
        raise RuntimeError(f"gemini_web endpoint HTTP {e.code} {kind}: {msg}") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        if isinstance(e, (TimeoutError,)) or "timed out" in str(e).lower():
            raise RuntimeError(f"gemini_web endpoint timeout after {timeout}s") from None
        raise HumanStop("endpoint_down", f"nothing answers at {base}: start `python -m tools.chat_dom.server --provider gemini --accept-terms-risk` in D:\\projects\\projecth") from None
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    usage = data.get("usage") or {}
    x = data.get("x_chat_dom") or {}
    return {"text": (msg.get("content") or "").strip(),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "x": {k: x.get(k) for k in ("continues", "truncated", "timings", "finish_reason") if k in x}}


def health(url: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """GET /health of the endpoint (no chat turn, no governor budget). {"ok": False, ...} when it does not answer."""
    base = (url or base_url()).rstrip("/")
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "/health", headers=_headers()), timeout=timeout) as r:
            return {"ok": True, **json.loads(r.read())}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "error": type(e).__name__}


def write_receipt(root: Path, job: str | None, prompt: str, result: dict[str, Any] | None, seconds: float, outcome: str) -> None:
    """Lengths, timings and a hash only: never the prompt or the answer."""
    text = (result or {}).get("text") or ""
    rec = {"at_ms": int(time.time() * 1000), "job": job, "agent": "gemini_web", "model": MODEL, "outcome": outcome,
           "prompt_chars": len(prompt), "answer_chars": len(text), "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else "",
           "seconds": round(seconds, 1), "new_chat": True, "endpoint": base_url(), **((result or {}).get("x") or {})}
    try:
        with (Path(root) / RECEIPTS).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
