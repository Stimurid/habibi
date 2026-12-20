"""Hub worker wrapper for the Gemini CLI (`gemini -p`), owner request 2026-12-08.

The hub starts this script instead of the bare CLI so that it can do what a bare `gemini -p` cannot:

* two API keys, GEMINI_API_KEY and GEMINI_API_KEY_2 (two Google accounts = two projects = two free quotas). A quota / auth refusal on key 1
  repeats the SAME request on key 2 when it is set. The CLI itself never rotates keys. The "location is not supported" refusal and an overloaded
  model (503) do not switch keys: the second key leaves from the same IP and meets the same wall.
* exact token accounting. `--output-format json` returns `stats.models.<id>.tokens` (prompt / candidates / cached / thoughts / total) and
  `api.totalRequests`; they go to `<root>/direct_usage.jsonl` (the file the hub already reads for receipts, ledger and the panel), one row per job
  and per key actually used (`agent` = the LEDGER provider: `gemini` for key 1, `gemini_2` for key 2, so the panel shows usage per key).
* a status file `<root>/gemini_status.json` (per key: present, last ok, last error class, request/token totals) that the dashboard turns into
  health lines, so "Google rejects this exit region" or "the free quota is spent" is visible without opening a job.

Keys are read from the environment (the hub fills the user's registry environment into every child), the Windows user environment and ~/.gemini/.env,
and are only ever handed to the one child process. They are never printed, logged or written to any file; every line that leaves this script is
scrubbed of them. The free tier is the only tier: no billing, no paid fallback.

Exit codes: 0 ok, 1 Gemini failed (the class is on the first stderr line as `GEMINI_FAILED class=...`), 2 usage error.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# slot -> (environment variable, ledger/panel provider)
KEY_SLOTS: dict[int, tuple[str, str]] = {1: ("GEMINI_API_KEY", "gemini"), 2: ("GEMINI_API_KEY_2", "gemini_2")}
LEDGER_PROVIDERS = tuple(p for _, p in KEY_SLOTS.values())
DEFAULT_MODEL = "gemini-3.5-flash-lite"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULT_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
RETRY_WAITS_ENV = "AIYE_GEMINI_RETRY_WAITS"       # seconds between retries of an overloaded (503) model on the same key, default "10,30"
APPROVAL_ENV = "AIYE_GEMINI_APPROVAL"             # override of the approval mode (default / auto_edit / yolo / plan)

_KEY_SHAPE = re.compile(r"AIza[0-9A-Za-z_\-]{30,}")
_CLASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("location", re.compile(r"user location is not supported|location is not supported for the api use", re.I)),
    ("limit", re.compile(r"RESOURCE_EXHAUSTED|exceeded your current quota|\bquota\b|rate.?limit|too many requests|"
                         r"(?:status|code|error|http)[^\n]{0,40}\b429\b|\b429\b[^\n]{0,40}(?:too many|rate|limit|exhaust)", re.I)),
    ("auth", re.compile(r"API_KEY_INVALID|API key not valid|PERMISSION_DENIED|UNAUTHENTICATED|"
                        r"(?:status|code|error|http)[^\n]{0,40}\b40[13]\b|API key expired", re.I)),
    ("overloaded", re.compile(r"\b503\b|UNAVAILABLE|overloaded|high demand|try again later", re.I)),
    ("model_missing", re.compile(r"\b404\b|NOT_FOUND|no longer available|model[^\n]{0,40}not found", re.I)),
)


# ------------------------------------------------------------------ keys
def _dotenv_values(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    with contextlib.suppress(OSError):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            name = name.strip().removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            if name and value:
                out[name] = value
    return out


def _registry_env(name: str) -> str:
    if os.name != "nt":
        return ""
    with contextlib.suppress(Exception):
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value if isinstance(value, str) else ""
    return ""


def discover_keys(env: dict[str, str] | None = None) -> list[tuple[int, str]]:
    """[(slot, key)] for every slot that has a key, slot order. Process environment first, then the user's registry environment, then ~/.gemini/.env."""
    environ = os.environ if env is None else env
    dotenv = _dotenv_values(Path(environ.get("GEMINI_CLI_HOME") or Path.home()) / ".gemini" / ".env") if env is None else {}
    keys: list[tuple[int, str]] = []
    for slot, (name, _provider) in KEY_SLOTS.items():
        value = (environ.get(name) or "").strip() or (_registry_env(name).strip() if env is None else "") or dotenv.get(name, "")
        if value:
            keys.append((slot, value))
    return keys


def key_presence() -> dict[int, bool]:
    have = {slot for slot, _ in discover_keys()}
    return {slot: slot in have for slot in KEY_SLOTS}


def scrub(text: str, secrets: list[str] | None = None) -> str:
    for secret in secrets or []:
        if secret:
            text = text.replace(secret, "<key>")
    return _KEY_SHAPE.sub("<key>", text)


# ------------------------------------------------------------------ parsing
def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def parse_stats(doc: dict[str, Any] | None) -> dict[str, int]:
    """Token and request totals out of a `--output-format json` document (stats.models.<id>.tokens / .api) or a stream-json `result` event.

    input + cache_write + output == total: `cache_write` carries the CACHED prompt tokens (the hub's `cache` column), `output` = candidates + thoughts."""
    zero = {"input": 0, "output": 0, "cache_write": 0, "total": 0, "requests": 0, "errors": 0}
    stats = (doc or {}).get("stats")
    if not isinstance(stats, dict):
        return zero
    models = stats.get("models")
    if isinstance(models, dict) and models:
        prompt = cached = cand = thoughts = tool = total = req = err = 0
        for m in models.values():
            if not isinstance(m, dict):
                continue
            tok, api = m.get("tokens") or {}, m.get("api") or {}
            prompt += _int(tok.get("prompt") or tok.get("input"))
            cached += _int(tok.get("cached"))
            cand += _int(tok.get("candidates"))
            thoughts += _int(tok.get("thoughts"))
            tool += _int(tok.get("tool"))
            total += _int(tok.get("total"))
            req += _int(api.get("totalRequests"))
            err += _int(api.get("totalErrors"))
        total = total or (prompt + cand + thoughts + tool)
        output = cand + thoughts
        return {"input": max(0, total - output - cached), "output": output, "cache_write": cached, "total": total,
                "requests": req, "errors": err}
    # stream-json result event: {total_tokens, input_tokens, output_tokens, cached, ...}
    total = _int(stats.get("total_tokens"))
    if total:
        cached = _int(stats.get("cached"))
        output = _int(stats.get("output_tokens"))
        return {"input": max(0, total - output - cached), "output": output, "cache_write": cached, "total": total,
                "requests": 1, "errors": 0}
    return zero


def classify_error(text: str) -> str:
    for name, pattern in _CLASS_PATTERNS:
        if pattern.search(text or ""):
            return name
    return "agent_error"


def _json_doc(stdout: str) -> dict[str, Any] | None:
    """The CLI prints one pretty JSON object; tolerate banner lines before it."""
    text = (stdout or "").strip()
    for start in (0, text.find("{")):
        if start < 0:
            continue
        with contextlib.suppress(ValueError):
            doc = json.loads(text[start:])
            if isinstance(doc, dict):
                return doc
    return None


# ------------------------------------------------------------------ one CLI call
def _kill_tree(proc: subprocess.Popen) -> None:
    with contextlib.suppress(Exception):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=20, creationflags=NO_WINDOW, check=False)
        else:
            proc.kill()


def run_once(cli: list[str], argv: list[str], key: str, timeout: float, cwd: str | None = None) -> dict[str, Any]:
    """One `gemini -p` run with one key. Returns {ok, cls, response, stats, text, exit}; `text` is the scrubbed failure evidence."""
    env = os.environ.copy()
    for _slot, (name, _p) in KEY_SLOTS.items():
        env.pop(name, None)
    env["GEMINI_API_KEY"] = key
    env.setdefault("TERM", "xterm-256color")
    started = time.time()
    proc = subprocess.Popen(cli + argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
                            creationflags=NO_WINDOW)
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        with contextlib.suppress(Exception):
            out_b, err_b = proc.communicate(timeout=20)
        return {"ok": False, "cls": "timeout", "response": "", "stats": parse_stats(None), "exit": None, "seconds": time.time() - started,
                "text": f"gemini CLI did not finish within {int(timeout)}s and was stopped"}
    stdout = (out_b or b"").decode("utf-8", errors="replace")
    stderr = (err_b or b"").decode("utf-8", errors="replace")
    doc = _json_doc(stdout)
    error = (doc or {}).get("error")
    ok = proc.returncode == 0 and doc is not None and not error
    result = {"ok": ok, "exit": proc.returncode, "seconds": time.time() - started, "cls": "", "text": "",
              "response": str((doc or {}).get("response") or ""), "stats": parse_stats(doc)}
    if ok and not result["response"].strip() and not result["stats"]["total"]:
        ok = result["ok"] = False
        error = {"message": "empty response and no tokens"}
    if not ok:
        evidence = "\n".join(p for p in (json.dumps(error, ensure_ascii=False) if error else "", stdout if doc is None else "", stderr) if p)
        # keep the provider's own lines, drop the CLI's terminal banners
        lines = [ln for ln in evidence.splitlines() if ln.strip() and not ln.startswith("Warning:") and "Ripgrep is not available" not in ln]
        text = scrub("\n".join(lines), [key])[-1800:]
        result["text"] = text
        result["cls"] = classify_error(text)
    return result


# ------------------------------------------------------------------ the job
def _retry_waits() -> list[float]:
    raw = os.environ.get(RETRY_WAITS_ENV, "10,30")
    out = []
    for part in raw.split(","):
        with contextlib.suppress(ValueError):
            out.append(max(0.0, float(part)))
    return out


def run_with_fallback(cli: list[str], argv: list[str], keys: list[tuple[int, str]], timeout: float, cwd: str | None = None,
                      sleep=time.sleep) -> dict[str, Any]:
    """Run the request on key 1, then on key 2 after a quota/auth refusal. Returns the outcome with one attempt record per call (no secrets)."""
    attempts: list[dict[str, Any]] = []
    final: dict[str, Any] | None = None
    waits = _retry_waits()
    for slot, key in keys:
        tries = 0
        while True:
            res = run_once(cli, argv, key, timeout, cwd)
            attempts.append({"slot": slot, "provider": KEY_SLOTS[slot][1], "ok": res["ok"], "cls": res["cls"], "requests": max(1, res["stats"]["requests"]),
                             "seconds": round(res["seconds"], 1), "stats": res["stats"], "text": res["text"][:400]})
            final = res
            if res["ok"]:
                return {"ok": True, "slot": slot, "final": res, "attempts": attempts}
            if res["cls"] == "overloaded" and tries < len(waits):
                sleep(waits[tries])
                tries += 1
                continue
            break
        if final and final["cls"] in ("limit", "auth"):
            continue                                   # another key may still have quota
        break
    slot_used = attempts[-1]["slot"] if attempts else 0
    return {"ok": False, "slot": slot_used, "final": final or {"cls": "no_key", "text": "no GEMINI_API_KEY is set", "stats": parse_stats(None)},
            "attempts": attempts}


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_usage_rows(root: Path, job: str, model: str, outcome: dict[str, Any]) -> list[dict[str, Any]]:
    """One direct_usage.jsonl row per key that did real work in this job (its tokens are exact), plus a zero row per key that only refused.

    `agent` is the LEDGER provider of that key. `limit_hit` names the providers whose key the API refused for QUOTA on this job (an auth refusal is a health line, not a spent window)."""
    rows = []
    limit_hit = sorted({a["provider"] for a in outcome["attempts"] if a["cls"] == "limit"})
    by_provider: dict[str, dict[str, Any]] = {}
    for a in outcome["attempts"]:
        g = by_provider.setdefault(a["provider"], {"input": 0, "output": 0, "cache_write": 0, "requests": 0, "seconds": 0.0, "slot": a["slot"]})
        for k in ("input", "output", "cache_write"):
            g[k] += a["stats"][k]
        g["requests"] += a["requests"]
        g["seconds"] += a["seconds"]
    worked = [p for p, g in by_provider.items() if g["input"] + g["output"] + g["cache_write"]]
    if not worked and by_provider:
        worked = [list(by_provider)[-1]]
    for provider in worked:
        g = by_provider[provider]
        rows.append({"at_ms": int(time.time() * 1000), "agent": provider, "model": model, "job": job, "seconds": round(g["seconds"], 1), "cost_usd": 0.0,
                     "input": g["input"], "output": g["output"], "cache_read": 0, "cache_write": g["cache_write"], "requests": g["requests"],
                     "key": g["slot"], "ok": bool(outcome["ok"] and provider == KEY_SLOTS[outcome["slot"]][1]), "limit_hit": limit_hit})
    for row in rows:
        _append_jsonl(root / "direct_usage.jsonl", row)
    return rows


def update_status(root: Path, outcome: dict[str, Any], presence: dict[int, bool], model: str) -> None:
    path = root / "gemini_status.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    keys = doc.setdefault("keys", {})
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    for slot, (_name, provider) in KEY_SLOTS.items():
        rec = keys.setdefault(provider, {})
        rec["slot"], rec["present"] = slot, bool(presence.get(slot))
    for a in outcome["attempts"]:
        rec = keys.setdefault(a["provider"], {})
        rec["requests"] = _int(rec.get("requests")) + a["requests"]
        rec["tokens"] = _int(rec.get("tokens")) + a["stats"]["total"]
        if a["ok"]:
            rec["last_ok_at"], rec["last_ok_model"] = now, model
        else:
            rec["last_error_at"], rec["last_error_class"], rec["last_error"] = now, a["cls"], a["text"][:300]
            if a["cls"] in ("limit", "auth"):
                rec["limit_hits"] = _int(rec.get("limit_hits")) + 1
    doc["updated_at"] = now
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_status(root: Path) -> dict[str, Any]:
    try:
        return json.loads((Path(root) / "gemini_status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


HEALTH_TEXT = {
    "location": ("Google не принимает регион выхода", "Gemini API ответил «User location is not supported»: выход в интернет с этой машины Google считает неподдерживаемым регионом; ключ и квота ни при чём"),
    "limit": ("бесплатная квота ключа исчерпана", "Gemini API ответил RESOURCE_EXHAUSTED/429 на этом ключе"),
    "auth": ("ключ отклонён", "Gemini API не принял ключ (API_KEY_INVALID / PERMISSION_DENIED)"),
    "overloaded": ("модель перегружена (503)", "Gemini API ответил 503/UNAVAILABLE: нагрузка на стороне Google"),
    "model_missing": ("модель недоступна", "Gemini API ответил 404: модель снята или недоступна новым пользователям"),
    "timeout": ("запрос не уложился во время", "gemini CLI был остановлен по таймауту"),
}


def health(root: Path, provider: str) -> list[dict[str, str]]:
    """Dashboard health lines for the limits row of a Gemini key: missing key, or the last error that is newer than the last success."""
    slot = next((s for s, (_n, p) in KEY_SLOTS.items() if p == provider), None)
    if slot is None:
        return []
    out: list[dict[str, str]] = []
    if not key_presence().get(slot):
        name = KEY_SLOTS[slot][0]
        out.append({"code": "no_auth" if slot == 1 else "no_key2", "text": "ключ не задан" if slot == 1 else "второй ключ не задан",
                    "detail": f"{name} нет ни в окружении пользователя, ни в ~/.gemini/.env" + ("" if slot == 1 else "; пока он не задан, при исчерпании квоты ключа 1 запасного канала нет")})
        return out
    rec = (read_status(root).get("keys") or {}).get(provider) or {}
    cls = rec.get("last_error_class")
    if cls and str(rec.get("last_error_at") or "") >= str(rec.get("last_ok_at") or ""):
        text, detail = HEALTH_TEXT.get(cls, ("последний запрос не удался", "класс ошибки: " + str(cls)))
        out.append({"code": "gemini_" + cls, "text": text, "detail": f"{detail} ({str(rec.get('last_error_at'))[:19]})"})
    return out


# ------------------------------------------------------------------ CLI entry
def default_approval(mode: str) -> str:
    """audit = `plan` (the CLI's read-only mode), code = `auto_edit` (edits run, shell is not auto-approved); never yolo unless the owner sets the env."""
    return os.environ.get(APPROVAL_ENV, "").strip() or ("auto_edit" if mode == "code" else "plan")


def build_argv(instruction: str, model: str, mode: str, approval: str = "") -> list[str]:
    approval = approval or default_approval(mode)
    argv = ["-p", instruction, "--output-format", "json", "--skip-trust", "--approval-mode", approval]
    if model:
        argv += ["-m", model]
    return argv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Hub wrapper for the Gemini CLI")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--job", default=os.environ.get("AIYE_EXEC_JOB_ID", ""))
    ap.add_argument("--mode", choices=("audit", "code"), default="audit")
    ap.add_argument("--model", default="")
    ap.add_argument("--approval-mode", default="", choices=("", "default", "auto_edit", "yolo", "plan"))
    ap.add_argument("--instruction", required=True)
    ap.add_argument("--cli", default="", help="path of the gemini CLI (default: gemini.cmd / gemini on PATH)")
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("AIYE_GEMINI_TIMEOUT", "3600")))
    ns = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")
    root = Path(ns.root)
    cli = ns.cli or shutil.which("gemini.cmd") or shutil.which("gemini") or ""
    if not cli:
        print("GEMINI_FAILED class=cli_missing :: the gemini CLI is not on PATH", file=sys.stderr)
        return 1
    cli_argv = [sys.executable, cli] if cli.lower().endswith(".py") else [cli]
    keys = discover_keys()
    model = ns.model or DEFAULT_MODEL
    if not keys:
        print("GEMINI_FAILED class=no_key :: GEMINI_API_KEY is not set (environment, HKCU\\Environment or ~/.gemini/.env)", file=sys.stderr)
        return 1
    outcome = run_with_fallback(cli_argv, build_argv(ns.instruction, model, ns.mode, ns.approval_mode), keys, ns.timeout)
    with contextlib.suppress(Exception):
        if ns.job:
            write_usage_rows(root, ns.job, model, outcome)
        update_status(root, outcome, key_presence(), model)
    final = outcome["final"]
    if outcome["ok"]:
        sys.stdout.write(scrub(final["response"], [k for _s, k in keys]) + "\n")
        return 0
    first = f"GEMINI_FAILED class={final.get('cls')} key={KEY_SLOTS.get(outcome['slot'], ('', '?'))[1]} tried={len(outcome['attempts'])}"
    print(first + " :: " + str(final.get("text") or "")[:1500], file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
