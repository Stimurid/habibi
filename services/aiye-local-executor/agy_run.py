"""Hub worker wrapper for the Google Antigravity CLI (`agy`), owner request 2026-12-19.

Why a wrapper and not the bare CLI: the hub starts this script so it can

* pick the right `--mode` (plan for audit, accept-edits for code; never yolo unless the owner's env overrides it);
* read `--output-format json` (one JSON dict with the model's response and, when agy prints them, token stats) into
  `<root>/direct_usage.jsonl` as one row per job, ledger provider `agy` — the same file the panel and budget already use;
* keep a status file `<root>/agy_status.json` (last ok / last error class / totals) that the dashboard turns into
  one health line for the `agy` row.

Owner cap (2026-12-19): Hydrogen only, Low or Medium. Anything else burns the subscription in a day. The `--model` value this
wrapper accepts is the exact human label agy expects ("Gemini Hydrogen (Low)" / "Gemini Hydrogen (Medium)"); unknown models
are refused so a router mistake does not quietly fall back to Neon XHigh.

Authorization: OAuth through ~/.gemini/oauth_creds.json (the retired Gemini CLI's creds, reused by agy). No API key handling
here — the CLI reads the file itself, this script just runs it. Not a paid API path.

Exit codes: 0 ok, 1 agy failed (first stderr line = `AGY_FAILED class=...`), 2 usage error.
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

PROVIDER = "agy"
# Owner 2026-12-25 (replaces the 2026-12-19 Hydrogen cap): ONLY Gemini Helium, any level; whatever is asked for is turned into Helium, never refused.
# Slugs match the hub's safe-model regex ([A-Za-z0-9][A-Za-z0-9/._:+-]{0,99}); agy itself needs the literal label.
LEVELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}
MODEL_ALIAS = {f"helium-{k}": f"Gemini Helium ({v})" for k, v in LEVELS.items()}
MODEL_ALIAS.update({label: label for label in list(MODEL_ALIAS.values())})
ALLOWED_MODELS = tuple(sorted(set(MODEL_ALIAS.values())))
DEFAULT_MODEL = "Gemini Helium (Medium)"
DEFAULT_SLUG = "helium-medium"


def resolve_model(raw: str) -> str:
    """Any requested model -> the literal Helium label. Keeps a level named in the request (xhigh before high), otherwise Medium."""
    t = re.sub(r"[^a-z]", "", (raw or "").lower())
    for key in ("xhigh", "high", "low", "medium"):
        if key in t:
            return f"Gemini Helium ({LEVELS[key]})"
    return DEFAULT_MODEL


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULT_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
MODE_ENV = "AIYE_AGY_MODE"           # override of --mode (accept-edits / auto / plan)
TIMEOUT_ENV = "AIYE_AGY_TIMEOUT"     # override of the wall-clock timeout (seconds)

_CLASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("auth", re.compile(r"unauthenticated|not signed in|please sign in|API key|login required|oauth", re.I)),
    ("limit", re.compile(r"quota|rate.?limit|too many requests|RESOURCE_EXHAUSTED|\b429\b", re.I)),
    ("location", re.compile(r"user location is not supported|location is not supported|region", re.I)),
    ("overloaded", re.compile(r"\b503\b|UNAVAILABLE|overloaded|try again later|high demand", re.I)),
    ("model_missing", re.compile(r"model[^\n]{0,40}not (?:recognized|found|available)|invalid model", re.I)),
)


def _classify(text: str) -> str:
    for cls, pat in _CLASS_PATTERNS:
        if pat.search(text):
            return cls
    return "other"


GUI_MCP_TOKENS = Path.home() / ".gemini" / "antigravity" / "mcp_oauth_tokens.json"
CLI_MCP_TOKENS = Path.home() / ".gemini" / "antigravity-cli" / "mcp_oauth_tokens.json"


def sync_mcp_tokens(src: Path = GUI_MCP_TOKENS, dst: Path = CLI_MCP_TOKENS) -> bool:
    """The Antigravity app and the agy CLI keep separate data dirs; MCP OAuth sign-in happens in the app.
    Copy the app's token store to the CLI when the app's copy is newer (fresh sign-in). The hub's refresh tokens are
    stable, so both clients can refresh from the same sign-in; a newer CLI copy (its own refresh) is left alone."""
    try:
        if not src.exists():
            return False
        if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return True
    except OSError:
        return False


def default_mode(mode: str) -> str:
    """audit = plan (read-only CLI mode), code = auto (edits AND shell run inside the job's isolated worktree).

    2026-12-24: accept-edits is useless headless: shell needs a prompt that `--print` cannot show, so it is auto-denied even with
    --dangerously-skip-permissions (probe jx-f26fc260fb19: 22 s, no output, denied_actions=[Bash]); `--mode auto` runs shell (probe: echo ran).
    Set AIYE_AGY_MODE=accept-edits to get the old edits-only behaviour."""
    return os.environ.get(MODE_ENV, "").strip() or ("auto" if mode == "code" else "plan")


def _json_doc(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    for start in (0, text.find("{")):
        if start < 0:
            continue
        with contextlib.suppress(ValueError):
            doc = json.loads(text[start:])
            if isinstance(doc, dict):
                return doc
    return None


def _kill_tree(proc: subprocess.Popen) -> None:
    with contextlib.suppress(Exception):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=20,
                           creationflags=NO_WINDOW, check=False)
        else:
            proc.kill()


def build_argv(instruction: str, model: str, mode: str, workspace: Path | None) -> list[str]:
    # The Hydrogen labels already carry their effort level (Low/Medium); `--effort` on top of that is an error.
    argv = ["--print", instruction, "--output-format", "json", "--mode", mode,
            "--dangerously-skip-permissions", "--disable-slash-commands"]
    if model:
        argv += ["--model", model]
    if workspace:
        argv += ["--add-dir", str(workspace)]
    return argv


def parse_stats(doc: dict[str, Any] | None) -> dict[str, int]:
    stats = {"input": 0, "output": 0, "cached": 0, "total": 0, "requests": 0}
    if not isinstance(doc, dict):
        return stats
    usage = doc.get("usage") or doc.get("stats") or {}
    if isinstance(usage, dict):
        stats["input"] = int(usage.get("prompt_tokens") or usage.get("input") or 0)
        stats["output"] = int(usage.get("output_tokens") or usage.get("candidates") or usage.get("output") or 0)
        stats["cached"] = int(usage.get("cached_tokens") or usage.get("cached") or 0)
        stats["total"] = int(usage.get("total_tokens") or usage.get("total") or 0) or (stats["input"] + stats["output"])
        stats["requests"] = int(usage.get("requests") or 1)
    return stats


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_usage(root: Path, job: str, model: str, stats: dict[str, int], seconds: float, ok: bool) -> None:
    row = {"at_ms": int(time.time() * 1000), "agent": PROVIDER, "model": model, "job": job,
           "seconds": round(seconds, 1), "cost_usd": 0.0, "source": "aiye-executor",
           "input": stats["input"], "output": stats["output"], "cache_write": stats["cached"],
           "requests": max(1, stats["requests"]), "ok": ok}
    _append_jsonl(root / "direct_usage.jsonl", row)


STATUS_NAME = "agy_status.json"


def read_status(root: Path) -> dict[str, Any]:
    p = root / STATUS_NAME
    if not p.exists():
        return {}
    with contextlib.suppress(Exception):
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def update_status(root: Path, ok: bool, cls: str, model: str, seconds: float, stats: dict[str, int]) -> None:
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
    rec = read_status(root)
    rec.setdefault("provider", PROVIDER)
    rec["model_last"] = model
    rec["seconds_last"] = round(seconds, 1)
    if ok:
        rec["last_ok_at"] = now_iso
        rec["ok_count"] = int(rec.get("ok_count") or 0) + 1
        rec["tokens_total"] = int(rec.get("tokens_total") or 0) + stats["total"]
    else:
        rec["last_error_at"] = now_iso
        rec["last_error_class"] = cls
        rec["err_count"] = int(rec.get("err_count") or 0) + 1
    (root / STATUS_NAME).write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")


HEALTH_TEXT = {
    "auth": ("agy не авторизован", "agy ждёт OAuth-вход: ~/.gemini/oauth_creds.json либо отсутствует, либо протух"),
    "limit": ("квота подписки Antigravity исчерпана", "agy вернул RESOURCE_EXHAUSTED/429 — дневной или недельный лимит подписки"),
    "location": ("Google не принимает регион", "agy вернул «location is not supported»"),
    "overloaded": ("модель перегружена (503)", "agy вернул 503/UNAVAILABLE"),
    "model_missing": ("модель недоступна", "agy не принял выбранную модель (404 / not recognized)"),
    "timeout": ("запрос не уложился во время", "agy был остановлен по таймауту"),
    "other": ("последний запрос не удался", "класс ошибки не распознан"),
}


def health(root: Path) -> list[dict[str, str]]:
    rec = read_status(root)
    if not rec:
        return []
    cls = rec.get("last_error_class")
    if not cls or str(rec.get("last_error_at") or "") <= str(rec.get("last_ok_at") or ""):
        return []
    text, detail = HEALTH_TEXT.get(cls, HEALTH_TEXT["other"])
    return [{"code": "agy_" + cls, "text": text, "detail": f"{detail} ({str(rec.get('last_error_at'))[:19]})"}]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Hub wrapper for the Antigravity CLI (agy)")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--job", default=os.environ.get("AIYE_EXEC_JOB_ID", ""))
    ap.add_argument("--mode", choices=("audit", "code"), default="audit")
    ap.add_argument("--model", default="")
    ap.add_argument("--agy-mode", default="", choices=("", "default", "accept-edits", "auto", "plan"))
    ap.add_argument("--instruction", required=True)
    ap.add_argument("--workspace", default="")
    ap.add_argument("--cli", default="", help="path of the agy CLI (default: agy.exe / agy on PATH)")
    ap.add_argument("--timeout", type=float, default=float(os.environ.get(TIMEOUT_ENV, "3600")))
    ns = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")
    root = Path(ns.root)
    cli = ns.cli or shutil.which("agy.exe") or shutil.which("agy") or ""
    if not cli:
        print("AGY_FAILED class=cli_missing :: agy CLI is not on PATH (winget install Google.AntigravityCLI)", file=sys.stderr)
        return 1
    raw_model = ns.model or DEFAULT_SLUG
    model = resolve_model(raw_model)      # never refused: anything that is not Helium is run as Helium
    mode_arg = ns.agy_mode or default_mode(ns.mode)
    workspace = Path(ns.workspace).resolve() if ns.workspace else None
    env = os.environ.copy()
    env.setdefault("TERM", "xterm-256color")
    sync_mcp_tokens()
    started = time.time()
    try:
        proc = subprocess.Popen([cli, *build_argv(ns.instruction, model, mode_arg, workspace)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                cwd=str(workspace) if workspace else None, creationflags=NO_WINDOW)
    except OSError as exc:
        print(f"AGY_FAILED class=spawn :: {exc}", file=sys.stderr)
        return 1
    try:
        out_b, err_b = proc.communicate(timeout=ns.timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        with contextlib.suppress(Exception):
            out_b, err_b = proc.communicate(timeout=20)
        seconds = time.time() - started
        with contextlib.suppress(Exception):
            if ns.job:
                write_usage(root, ns.job, model, parse_stats(None), seconds, ok=False)
            update_status(root, False, "timeout", model, seconds, parse_stats(None))
        print(f"AGY_FAILED class=timeout :: agy CLI did not finish within {int(ns.timeout)}s and was stopped", file=sys.stderr)
        return 1
    stdout = (out_b or b"").decode("utf-8", errors="replace")
    stderr = (err_b or b"").decode("utf-8", errors="replace")
    seconds = time.time() - started
    doc = _json_doc(stdout)
    response = ""
    if isinstance(doc, dict):
        response = str(doc.get("response") or doc.get("text") or doc.get("output") or "")
    error_obj = (doc or {}).get("error") if isinstance(doc, dict) else None
    ok = proc.returncode == 0 and (response.strip() or (isinstance(doc, dict) and not error_obj))
    stats = parse_stats(doc)
    cls = ""
    if not ok:
        evidence = "\n".join(p for p in (json.dumps(error_obj, ensure_ascii=False) if error_obj else "",
                                         stdout if doc is None else "", stderr) if p)
        cls = _classify(evidence) or "other"
    with contextlib.suppress(Exception):
        if ns.job:
            write_usage(root, ns.job, model, stats, seconds, ok=bool(ok))
        update_status(root, bool(ok), cls, model, seconds, stats)
    if ok:
        sys.stdout.write((response or stdout).rstrip() + "\n")
        return 0
    first = f"AGY_FAILED class={cls or 'other'} exit={proc.returncode}"
    print(first + " :: " + ((stderr or stdout).strip()[:1500] or "no output"), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
