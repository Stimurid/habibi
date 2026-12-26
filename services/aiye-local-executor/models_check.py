"""Is every model named in models.json / routing_rules.json still offered by the opencode CLI? (owner 2026-10-21, HUB-MODEL-GONE-001)

minimax/MiniMax-M2.7 vanished from `opencode models` between 2026-10-11 and 2026-10-21 while models.json still named it
as the opencode cheap tier: every cheap-rung opencode job died in 4 s with "Model not found: minimax/MiniMax-M2.7"
(jx-ea183bca5286 and others; the evolution case ev-8c79e7b6dfeca2fabc01), silently, until the owner noticed. This is
the cheap self-check that would have caught it sooner: it runs `opencode models` (the three hub agents that go
through that one CLI binary are opencode, openrouter and anthropic - see executor.tool_path), diffs the result
against every model id those three agents name in models.json and routing_rules.json, and reports the ones that are
configured but gone.

Never raises and never blocks on its own: the CLI being absent, slow or erroring is UNKNOWN, not a finding (an
empty/unreadable result means "the catalogue could not be read this time", not "nothing is missing"). The result is
cached on disk for CACHE_SECONDS so the supervisor's periodic loop (not the submit path - a subprocess per submit
would be far too slow) can call `check()` every few minutes for free; `missing_ids()` only reads that cache and is
cheap enough for `route()`/`advise()` to call on every job.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

CACHE_FILE = "model_list_cache.json"
PROBLEMS_FILE = "model_problems.json"
CACHE_SECONDS = 6 * 3600
CHECKED_AGENTS = ("opencode", "openrouter", "anthropic")
LOCAL_PREFIX = "local/"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
HERE = Path(__file__).resolve().parent


def _json_read(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return default


def _json_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex[:8] + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _tool_path() -> str | None:
    for name in ("opencode.cmd", "opencode"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _parse(stdout: str) -> list[str]:
    """One `provider/model` id per matching line; a blank line or one with no '/' (a banner, a separator) is dropped."""
    out = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"([\w.\-]+/[\w.\-:/]+)", line)
        if m:
            out.append(m.group(1))
    return out


PROVIDER_KEYS = (("ANTHROPIC_API_KEY", "secret://llm/anthropic/api-key"),
                 ("OPENROUTER_API_KEY", "secret://llm/openrouter/api-key"))


def _catalogue_env() -> dict[str, str]:
    """The environment a hub job's opencode runs in: the executor puts the Anthropic/OpenRouter keys (which live only in the
    Proteus secret broker) into that one process at spawn time. A bare `opencode models` has no key, so it never lists
    those providers, and every anthropic/* and openrouter/* model looked 'gone' (2026-11-23: the credit Sonnet rung and all
    openrouter rungs dropped out of routing and sampling). Same keys here, for this one child process only; a key that
    cannot be resolved is simply left out (that provider then reads as absent, as before). Values are never logged."""
    env = dict(os.environ)
    try:
        from aorus_llm import secrets as llm_secrets
    except ImportError:
        return env
    for name, uri in PROVIDER_KEYS:
        if env.get(name):
            continue
        try:
            value = llm_secrets.resolve(uri)
        except Exception:  # noqa: BLE001 - no key / broker unavailable: provider just stays absent
            continue
        if value:
            env[name] = value
    return env


def list_models(timeout: float = 20.0) -> list[str] | None:
    """The opencode CLI's own model catalogue, or None when it cannot be read right now (absent CLI, timeout, non-zero exit,
    or no parseable line): that is UNKNOWN, never treated as 'nothing is configured'."""
    cli = _tool_path()
    if not cli:
        return None
    try:
        p = subprocess.run([cli, "models"], capture_output=True, text=True, env=_catalogue_env(),
                           timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    parsed = _parse(p.stdout)
    return parsed or None


def cached_models(root: Path, now: float | None = None, lister=list_models) -> list[str] | None:
    """The catalogue, refreshed at most once per CACHE_SECONDS (<root>/model_list_cache.json). A fresh read that
    fails falls back to a stale cached list rather than nothing (the CLI hiccuping must not erase yesterday's answer)."""
    now = now if now is not None else time.time()
    path = root / CACHE_FILE
    cached = _json_read(path, {}) or {}
    models = cached.get("models")
    if models and now - float(cached.get("at") or 0) < CACHE_SECONDS:
        return models
    fresh = lister()
    if fresh is None:
        return models
    _json_write(path, {"at": now, "models": fresh})
    return fresh


def configured_ids(models_cfg: dict[str, Any], routing_cfg: dict[str, Any]) -> dict[str, list[str]]:
    """model id -> sorted list of 'where named' labels, for every agent in CHECKED_AGENTS."""
    found: dict[str, set[str]] = {}

    def add(model: Any, where: str) -> None:
        model = str(model or "").strip()
        if model.startswith(LOCAL_PREFIX):  # served by the hub agent `local` (llama.cpp), never by the opencode CLI catalogue
            return  # bug-01MAA1DDJAVF: local/qwen4 listed in coding_ceiling.opencode read as "gone" and flagged jobs of agent local
        if model:
            found.setdefault(model, set()).add(where)

    tiers = models_cfg.get("tiers", {})
    for agent in CHECKED_AGENTS:
        for tier, model in (tiers.get(agent) or {}).items():
            add(model, f"tiers.{agent}.{tier}")
        ceiling = (models_cfg.get("coding_ceiling", {}) or {}).get(agent, {})
        for model in ceiling.get("models", []) or []:
            add(model, f"coding_ceiling.{agent}")
        top = (models_cfg.get("top_models", {}) or {}).get(agent, {})
        for model in top.get("models", []) or []:
            add(model, f"top_models.{agent}")
    for rule in routing_cfg.get("rules", []) or []:
        for pick in rule.get("pick", []) or []:
            if pick.get("agent") in CHECKED_AGENTS:
                add(pick.get("model"), f"routing_rules.rule.{rule.get('name')}")
    for pick in routing_cfg.get("default", []) or []:
        if pick.get("agent") in CHECKED_AGENTS:
            add(pick.get("model"), "routing_rules.default")
    for agent, entry in (routing_cfg.get("sampling", {}) or {}).items():
        if agent not in CHECKED_AGENTS or not isinstance(entry, dict):
            continue
        add(entry.get("model"), f"routing_rules.sampling.{agent}")
        for kind, model in (entry.get("model_by_kind") or {}).items():
            add(model, f"routing_rules.sampling.{agent}.model_by_kind.{kind}")
    return {model: sorted(where) for model, where in found.items()}


def check(root: Path, models_path: Path = HERE / "models.json", routing_path: Path = HERE / "routing_rules.json",
          lister=list_models, now: float | None = None) -> dict[str, Any]:
    """Run (or reuse the cached) catalogue and diff it against the configured ids. Never raises: a read/parse
    problem anywhere becomes `unknown: true` with an empty `missing` list, not an exception or a false positive.
    A failed round does not rewrite PROBLEMS_FILE, so the last good missing list stays routable-off."""
    now = now if now is not None else time.time()
    result = {"schema": "AIYE_MODEL_PROBLEMS_v0.1", "checked_at": _iso(now), "unknown": True, "missing": []}
    try:
        catalogue = cached_models(root, now=now, lister=lister)
        if catalogue is None:
            # The CLI could not be read this round: leave PROBLEMS_FILE as it was (the last good
            # missing list, or none) rather than overwriting real evidence with "unknown".
            return result
        models_cfg = _json_read(models_path, {}) or {}
        routing_cfg = _json_read(routing_path, {}) or {}
        configured = configured_ids(models_cfg, routing_cfg)
        available = set(catalogue)
        missing = [{"model": model, "where": where} for model, where in sorted(configured.items())
                   if model not in available]
        result = {"schema": "AIYE_MODEL_PROBLEMS_v0.1", "checked_at": _iso(now), "unknown": False, "missing": missing}
    except Exception:  # noqa: BLE001 - a problem here must never break the caller's loop
        return result
    _json_write(root / PROBLEMS_FILE, result)
    return result


def _iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def read_problems(root: Path) -> dict[str, Any]:
    """The last `check()` result, or the all-clear shape when none has run yet."""
    return _json_read(root / PROBLEMS_FILE, {}) or {"schema": "AIYE_MODEL_PROBLEMS_v0.1", "checked_at": None, "unknown": True, "missing": []}


def missing_ids(root: Path | None) -> set[str]:
    """Cheap read for route()/advise(): the model ids the last check found configured but gone. Never probes."""
    if root is None:
        return set()
    return {m["model"] for m in read_problems(root).get("missing") or []}
