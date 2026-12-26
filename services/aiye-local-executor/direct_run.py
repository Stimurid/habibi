"""The agent process of a DIRECT job (see direct.py): reads the task from stdin, calls the model API once, prints the answer to stdout.

Exit 0 and the answer on stdout; any API error goes to stderr and exit 1 (the hub's diagnosis reads it like any other agent's failure). Usage and USD cost are
appended to `<root>/direct_usage.jsonl`, which the spend cap adds to opencode's own database (spendcap.py). Anthropic and OpenRouter still take keys from the
process environment. MAI never does: it resolves `secret://llm/mai/api-key` inside this process and never writes the credential to env, files or logs.
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SYSTEM = ("You answer ONE self-contained task. Answer exactly in the format the task asks for, with no preamble. Nobody can answer questions: when something is missing, "
          "state your assumption in one short line and still answer. Do not claim to have run or read anything you have not.")
PRICES = {"anthropic/claude-sonnet-5-5": {"in": 2.0, "out": 10.0, "cache_read": 0.1, "cache_write": 2.5}}   # USD per million tokens, read live 2026-10-14
MAX_TOKENS = 4096
ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
import mai_endpoint  # noqa: E402
MAI_BASE_URL = mai_endpoint.base_url()
MAI_KEY_URI = "secret://llm/mai/api-key"
MAI_TIMEOUT = 120.0
_SK_TOKEN = re.compile(r"sk-[A-Za-z0-9._~-]{8,}")
_BEARER = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_HERE = Path(__file__).resolve().parent
_LLM_SHELL = next((p / "packages" / "llm_shell" / "src" for p in _HERE.parents
                   if (p / "packages" / "llm_shell" / "src" / "aorus_llm").is_dir()),
                  _HERE.parents[1] / "packages" / "llm_shell" / "src")
if str(_LLM_SHELL) not in sys.path:
    sys.path.insert(0, str(_LLM_SHELL))


def _header_secrets(headers: dict[str, str] | None) -> list[str]:
    """The credential values this request carries (key/token/authorization headers, also the bare Bearer value)."""
    found: list[str] = []
    for name, value in (headers or {}).items():
        if not value or not any(mark in name.lower() for mark in ("key", "token", "authorization")):
            continue
        if len(value) >= 8:
            found.append(value)
        if "authorization" in name.lower() and value.lower().startswith("bearer "):
            bare = value[7:]
            if len(bare) >= 8:
                found.append(bare)
    return sorted(set(found), key=len, reverse=True)


def _redact(text: str, headers: dict[str, str] | None = None) -> str:
    """Strip the request's own header credentials (any shape, a1713ccb), then sk-... tokens and Bearer
    credentials, before anything is logged or raised."""
    for secret in _header_secrets(headers):
        text = text.replace(secret, "[REDACTED]")
    return _BEARER.sub("***", _SK_TOKEN.sub("***", text))


def post(url: str, headers: dict[str, str], body: dict, timeout: float = 600,
         cafile: str | None = None) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode("utf-8"), {"content-type": "application/json", **headers})
    ctx = ssl.create_default_context(cafile=cafile) if cafile else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return json.loads(r.read())
    except TimeoutError as e:
        raise SystemExit(f"upstream timeout after {timeout}s: {type(e).__name__}") from e
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(65536).decode("utf-8", errors="replace")
        finally:
            e.close()
        # redact BEFORE truncating: a key straddling the 600-character cut must not leave a prefix (bf600ff0)
        body_txt = _redact(raw, headers)[:600]
        raise SystemExit(_redact(f"HTTP {e.code} from {url.split('/v1')[0]}: {body_txt}", headers))
    except urllib.error.URLError as e:
        reason = e.reason
        text = str(e).lower() + " " + str(reason).lower()
        if isinstance(reason, TimeoutError) or "timed out" in text or "timeout" in text:
            raise SystemExit(f"upstream timeout after {timeout}s: {type(e).__name__}") from e
        name = type(reason).__name__ if reason is not None else type(e).__name__
        raise SystemExit(_redact(f"upstream unreachable: {name}: {e}", headers))


def anthropic(model_id: str, prompt: str) -> tuple[str, dict]:
    d = post("https://api.anthropic.com/v1/messages", {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
             {"model": model_id, "max_tokens": MAX_TOKENS, "system": SYSTEM, "messages": [{"role": "user", "content": prompt}]})
    u = d.get("usage") or {}
    return "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text"), {
        "input": int(u.get("input_tokens") or 0), "output": int(u.get("output_tokens") or 0),
        "cache_read": int(u.get("cache_read_input_tokens") or 0), "cache_write": int(u.get("cache_creation_input_tokens") or 0),
        "finish": "length" if d.get("stop_reason") == "max_tokens" else None}


def openai_compatible(base: str, key: str, model_id: str, prompt: str, timeout: float = 600,
                      cafile: str | None = None) -> tuple[str, dict]:
    d = post(base.rstrip("/") + "/chat/completions", {"Authorization": "Bearer " + key},
             {"model": model_id, "max_tokens": MAX_TOKENS, "temperature": 0,
              "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]},
             timeout=timeout, cafile=cafile)
    msg = ((d.get("choices") or [{}])[0].get("message") or {})
    u = d.get("usage") or {}
    return (msg.get("content") or "").strip(), {"input": int(u.get("prompt_tokens") or 0), "output": int(u.get("completion_tokens") or 0), "cache_read": 0, "cache_write": 0,
                                                "finish": "length" if (d.get("choices") or [{}])[0].get("finish_reason") == "length" else None}


def mai(model_id: str, prompt: str) -> tuple[str, dict]:
    from aorus_llm import secrets as llm_secrets
    from aorus_llm.profiles import RUSSIAN_TRUSTED_CA_BUNDLE
    key = llm_secrets.resolve(MAI_KEY_URI)
    if not key:
        raise SystemExit("MAI SecretRef unavailable: " + MAI_KEY_URI)
    timeout = float(os.environ.get("AIYE_MAI_TIMEOUT") or MAI_TIMEOUT)
    cafile = mai_endpoint.cafile(MAI_BASE_URL)
    try:
        try:
            return openai_compatible(MAI_BASE_URL, key, model_id, prompt, timeout=timeout, cafile=cafile)
        except SystemExit as first:
            # bug-01MAAS1F4E: one stray upstream timeout on a short exact-model prompt (about 1 in 100 MAI calls) killed the whole job; the
            # same model, same prompt, once more (no other model, no fallback). Any other error stays final.
            if not str(first.code).startswith("upstream timeout"):
                raise
            print(f"mai: {first.code}; retrying once on the same model {model_id}", file=sys.stderr)
            return openai_compatible(MAI_BASE_URL, key, model_id, prompt, timeout=timeout, cafile=cafile)
    finally:
        key = None


def gemini_web_answer(prompt: str) -> tuple[str, dict]:
    """Gemini WEB chat through the local chat-dom endpoint (gemini_web.py): a new chat per job, no key, nothing paid. A limit, captcha, tripwire, kill
    switch, missing login or dead endpoint is a `HUMAN:` stop, never a retry. Token counts are chat-dom's character estimates (the web chat reports none)."""
    import gemini_web
    t0 = time.time()
    try:
        res = gemini_web.ask(prompt)
    except gemini_web.HumanStop as stop:
        gemini_web.write_receipt(ROOT, os.environ.get("AIYE_EXEC_JOB_ID"), prompt, None, time.time() - t0, "human:" + stop.kind)
        raise SystemExit(str(stop)) from None
    except RuntimeError as exc:
        gemini_web.write_receipt(ROOT, os.environ.get("AIYE_EXEC_JOB_ID"), prompt, None, time.time() - t0, "error")
        raise SystemExit(str(exc)) from None
    gemini_web.write_receipt(ROOT, os.environ.get("AIYE_EXEC_JOB_ID"), prompt, res, time.time() - t0, "ok" if res["text"] else "empty")
    return res["text"], {"input": res["prompt_tokens"], "output": res["completion_tokens"], "cache_read": 0, "cache_write": 0}


def chat_web_answer(agent: str, prompt: str) -> tuple[str, dict]:
    """DeepSeek / Qwen / Z.ai WEB chat through the local chat-dom endpoint (chat_web.py): same rules as gemini_web_answer. Counts are estimates (chars / 4)."""
    import chat_web
    t0 = time.time()
    job = os.environ.get("AIYE_EXEC_JOB_ID")
    try:
        res = chat_web.ask(agent, prompt)
    except chat_web.HumanStop as stop:
        chat_web.write_receipt(ROOT, agent, job, prompt, None, time.time() - t0, "human:" + stop.kind)
        raise SystemExit(str(stop)) from None
    except RuntimeError as exc:
        chat_web.write_receipt(ROOT, agent, job, prompt, None, time.time() - t0, "error")
        raise SystemExit(str(exc)) from None
    chat_web.write_receipt(ROOT, agent, job, prompt, res, time.time() - t0, "ok" if res["text"] else "empty")
    return res["text"], {"input": res["prompt_tokens"], "output": res["completion_tokens"], "cache_read": 0, "cache_write": 0}


def cost_usd(model: str, u: dict) -> float:
    p = PRICES.get(model)
    if not p:
        return 0.0
    return (u["input"] * p["in"] + u["output"] * p["out"] + u["cache_read"] * p["cache_read"] + u["cache_write"] * p["cache_write"]) / 1_000_000


def run_agent(agent: str, model: str, prompt: str) -> tuple[str, dict]:
    model_id = model.split("/", 1)[1] if "/" in model else model
    if agent == "anthropic":
        return anthropic(model_id, prompt)
    if agent == "local" and model == "local/qwen4-35b-a3b":
        return openai_compatible(os.environ.get("AIYE_LOCAL_LLM_URL","http://127.0.0.1:8089/v1"),
                                 "local", model_id, prompt)
    if agent == "tyumgu":
        sys.path.insert(0, str(_HERE))
        import tyumgu_proxy
        return openai_compatible(f"http://127.0.0.1:{tyumgu_proxy.PORT}/v1", "local", model_id, prompt)
    if agent == "openrouter":
        return openai_compatible("https://openrouter.ai/api/v1", os.environ["OPENROUTER_API_KEY"], model_id, prompt)
    if agent == "mai":
        return mai(model_id, prompt)
    if agent == "gemini_web":
        return gemini_web_answer(prompt)
    if agent in ("deepseek_web", "qwen_web", "zai_web"):
        return chat_web_answer(agent, prompt)
    raise SystemExit("direct runs support only anthropic, tyumgu, openrouter, mai, gemini_web, deepseek_web, qwen_web and zai_web")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True)
    ap.add_argument("--model", required=True)
    a = ap.parse_args()
    prompt = sys.stdin.buffer.read().decode("utf-8")
    model_id = a.model.split("/", 1)[1] if "/" in a.model else a.model
    t0 = time.time()
    text, usage = run_agent(a.agent, a.model, prompt)
    cost = round(cost_usd(a.model, usage), 6)
    truncated = usage.get("finish") == "length"
    rec = {"at_ms": int(time.time() * 1000), "agent": a.agent, "model": a.model, "job": os.environ.get("AIYE_EXEC_JOB_ID"), "seconds": round(time.time() - t0, 1), "cost_usd": cost, **{k: v for k, v in usage.items() if k != "finish"}, "truncated": truncated}
    try:
        with (ROOT / "direct_usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + chr(10))
    except OSError:
        pass
    sys.stdout.buffer.write((text + chr(10)).encode("utf-8"))
    print(_redact(f"direct run: {a.agent}/{model_id}, input {usage['input']} output {usage['output']} cache_read {usage['cache_read']} cache_write {usage['cache_write']} tokens, ${cost}"), file=sys.stderr)
    if truncated:
        # bug-01MAAK1P0GDRGT0R18QJPN1D1F: the cut answer (invalid JSON/JSONL tail) used to end exit 0 = SUCCEEDED. The partial text stays in stdout.
        print(f"OUTPUT_TRUNCATED: the model hit the output cap ({usage['output']} tokens, finish_reason=length); the answer is incomplete. "
              "Split the task, ask for less, or raise the cap.", file=sys.stderr)
        return 3
    return 0 if text.strip() else 1


if __name__ == "__main__":
    sys.exit(main())
