"""Daily catalog of the models that the external providers (MAI, TyumGU) really serve, and the fallback inside one provider.

Why (owner 2026-11-24): MAI dropped Qwen3.5-122B-A10B from its proxy, every premium job failed in 1-2 s with HTTP 400 "Invalid model name", and the hub
retried the same dead model on the next attempt. Now:
  * once a day a supervisor thread (`worker`, pattern of ci_runner.worker) asks each provider what it has (GET /v1/models, plus LiteLLM /model/info for
    context windows and output limits when the proxy offers it) and stores a snapshot `<root>/state/provider-catalog/<provider>.json` (time, SHA-256 of
    the model table, models with limits) with the previous one next to it as `<provider>.prev.json`; every change goes to `journal-YYYY-MM-DD.jsonl`;
  * a model that is absent from the live snapshot, or that the provider rejected as unknown (`record_rejected`, TTL below), is DEAD: `substitute` picks another
    live chat model of the SAME provider for it, so a retry never repeats a dead model and moves to another provider only when this one has nothing left;
  * limits (context, output) are read from the snapshot, not from hard-coded tables (`model_limits`).

How a model gets a place (no human edit needed, nothing silent):
  1. models.json `catalog_fallbacks[provider][tier]` is the owner-written ordered preference; the first LIVE entry wins.
  2. otherwise any other live chat model of the provider, ranked by `strength_rank` (parameter count in the id, "flash"/"mini"/"lite" count as small,
     the larger context window breaks ties). A NEW model therefore becomes a fallback candidate at once but never takes over a ladder rung: the tier
     tables in models.json stay the owner's decision, and the newcomer is listed in the journal and the self-check summary as information.
The sweep runs only while the provider's owner gate is open (aorus_llm.gates); it never opens a gate, never prints or stores a key, and a network failure
becomes an `error` record, not an exception.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

PROVIDERS = ("mai", "tyumgu")
DEFAULT_CONFIG: dict[str, Any] = {"enabled": True, "interval_hours": 24}
REJECTED_TTL_S = 12 * 3600          # a model the provider called unknown stays dead this long (the next successful sweep that no longer lists it keeps it dead anyway)
NON_CHAT_RE = re.compile(r"(?i)(bge|rerank|embed|ocr|whisper|gigaam|silero|stt|tts|diariz|speech|audio|moderation|image)")
NOT_AUTO_RE = re.compile(r"(?i)(uncensored|abliterated|aggressive|nsfw|jailbreak)")      # chat models the hub never picks on its own
SMALL_RE = re.compile(r"(?i)(flash|mini|lite|small|tiny|nano|haiku)")
SIZE_RE = re.compile(r"(?i)(?<![\w.])(\d+(?:\.\d+)?)\s*b(?![a-z])")
UNKNOWN_MODEL_RE = re.compile(
    r"(?i)invalid model name|model_not_found|unknown model|no such model|"
    r"model[^\n]{0,80}(?:does not exist|not found|is not available|not supported)|"
    r"(?:does not exist|not found)[^\n]{0,40}model")
ENDPOINTS: dict[str, dict[str, str]] = {
    "mai": {"base": __import__("mai_endpoint").base_url(), "key": "secret://llm/mai/api-key", "gate": "mai", "info": "/model/info"},
    "tyumgu": {"base": __import__("tyumgu_endpoint").base_url(), "key": "secret://llm/tyumgu/queue-token", "gate": "tyumgu", "info": ""},
}


def state_dir(root: Path) -> Path:
    return Path(root) / "state" / "provider-catalog"


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def config(root: Path) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    own = _read_json(state_dir(root) / "config.json", {}) or {}
    cfg.update({k: v for k, v in own.items() if k in cfg})
    return cfg


def set_config(root: Path, key: str, value: Any) -> dict[str, Any]:
    if key not in DEFAULT_CONFIG:
        raise ValueError(f"unknown provider-catalog setting {key!r}; known: {sorted(DEFAULT_CONFIG)}")
    own = _read_json(state_dir(root) / "config.json", {}) or {}
    own[key] = value
    _write_json(state_dir(root) / "config.json", own)
    return config(root)


# ---- parsing and snapshots ------------------------------------------------------------------------------------------------

def is_chat(model_id: str, info: dict[str, Any] | None) -> bool:
    """LiteLLM says `mode` for most models; when it is absent (DeepSeek on MAI, vLLM on TyumGU) the id decides."""
    mode = (info or {}).get("mode")
    if mode:
        return mode == "chat"
    return not NON_CHAT_RE.search(model_id)


def parse_catalog(models_payload: dict[str, Any], info_payload: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """{model_id: {chat, context, output, mode, reasoning, tools}} from /v1/models (+ /model/info). Context/output are None when unpublished."""
    infos: dict[str, dict[str, Any]] = {}
    for row in (info_payload or {}).get("data") or []:
        name = row.get("model_name")
        if name:
            infos[name] = {**(row.get("model_info") or {}), **{k: v for k, v in (row.get("litellm_params") or {}).items() if k in ("max_tokens",)}}
    out: dict[str, dict[str, Any]] = {}
    for row in (models_payload or {}).get("data") or []:
        mid = row.get("id")
        if not mid:
            continue
        info = infos.get(mid) or {}
        context = info.get("max_input_tokens") or row.get("max_model_len") or info.get("max_tokens")
        output = info.get("max_output_tokens") or info.get("max_tokens")
        out[mid] = {"chat": is_chat(mid, info), "mode": info.get("mode"),
                    "context": int(context) if context else None, "output": int(output) if output else None,
                    "reasoning": info.get("supports_reasoning"), "tools": info.get("supports_function_calling")}
    return out


def table_hash(models: dict[str, dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(models, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def compare(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """What changed between two snapshots: added / removed ids, models whose limits or kind changed. Empty lists = unchanged."""
    before = (old or {}).get("models") or {}
    after = new.get("models") or {}
    changed = {m: {"from": before[m], "to": after[m]} for m in before.keys() & after.keys() if before[m] != after[m]}
    return {"first": old is None, "added": sorted(after.keys() - before.keys()), "removed": sorted(before.keys() - after.keys()), "changed": changed,
            "added_chat": sorted(m for m in after.keys() - before.keys() if after[m].get("chat")),
            "removed_chat": sorted(m for m in before.keys() - after.keys() if before[m].get("chat"))}


def load(root: Path, provider: str) -> dict[str, Any] | None:
    return _read_json(state_dir(root) / f"{provider}.json")


def save(root: Path, provider: str, models: dict[str, dict[str, Any]], now: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Write the snapshot (the old one becomes <provider>.prev.json) and return (snapshot, diff against the old one)."""
    now = time.time() if now is None else now
    sd = state_dir(root)
    old = load(root, provider)
    snap = {"provider": provider, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "ts": now,
            "hash": table_hash(models), "models": models}
    diff = compare(old, snap)
    if old is not None and old.get("hash") != snap["hash"]:
        _write_json(sd / f"{provider}.prev.json", old)
    _write_json(sd / f"{provider}.json", snap)
    return snap, diff


# ---- live queries (injectable for tests) ----------------------------------------------------------------------------------

def _http_get_json(url: str, key: str, cafile: str | None, timeout: float = 30.0) -> dict[str, Any]:
    ctx = ssl.create_default_context(cafile=cafile) if url.startswith("https") else None
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url.split('/v1')[0]}") from None      # never the body: it may echo request details


def _llm_path() -> None:
    """Make aorus_llm importable (packages/llm_shell/src of this checkout) the way direct_run.py does."""
    import sys
    here = Path(__file__).resolve().parent
    llm = next((p / "packages" / "llm_shell" / "src" for p in here.parents if (p / "packages" / "llm_shell" / "src" / "aorus_llm").is_dir()), None)
    if llm and str(llm) not in sys.path:
        sys.path.insert(0, str(llm))


def fetch_live(provider: str) -> dict[str, dict[str, Any]]:
    """GET /models (+ /model/info where the provider has it) with the key resolved in this process; raises RuntimeError on any failure."""
    _llm_path()
    from aorus_llm import secrets as llm_secrets
    from aorus_llm.profiles import RUSSIAN_TRUSTED_CA_BUNDLE
    ep = ENDPOINTS[provider]
    key = llm_secrets.resolve(ep["key"])
    if not key:
        raise RuntimeError("SecretRef unavailable: " + ep["key"])
    cafile = __import__("mai_endpoint").cafile(ep["base"]) if provider == "mai" else None   # tyumgu: plain http directly, or a public Let's Encrypt cert on the RU-exit proxy: system store either way
    try:
        models = _http_get_json(ep["base"] + "/models", key, cafile)
        info: dict[str, Any] | None = None
        if ep["info"]:
            try:
                info = _http_get_json(ep["base"].rsplit("/v1", 1)[0] + ep["info"], key, cafile)
            except RuntimeError:
                info = None                  # limits are a bonus: the model list alone is still a valid catalog
        return parse_catalog(models, info)
    except RuntimeError as exc:
        raise RuntimeError(str(exc).replace(key, "***")) from None
    finally:
        key = ""


def gate_open(provider: str) -> bool:
    try:
        _llm_path()
        from aorus_llm import gates
        return bool(gates.is_open(ENDPOINTS[provider]["gate"]))
    except Exception:  # noqa: BLE001
        return False


def refresh(root: Path, provider: str, fetch: Callable[[str], dict[str, dict[str, Any]]] | None = None,
            now: float | None = None) -> dict[str, Any]:
    """One provider: fetch, save, compare; journal a change. Returns a record; failures are recorded, never raised."""
    now = time.time() if now is None else now
    rec: dict[str, Any] = {"provider": provider, "ts": now, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))}
    try:
        models = (fetch or fetch_live)(provider)
        if not models:
            raise RuntimeError("empty model list (kept the previous snapshot)")      # an empty answer must not kill every fallback
        snap, diff = save(root, provider, models, now)
        rec.update(ok=True, hash=snap["hash"], models=len(models), chat=sorted(m for m, v in models.items() if v.get("chat")), diff=diff)
    except Exception as exc:  # noqa: BLE001
        text = f"{type(exc).__name__}: {exc}"
        rec.update(ok=False, error=re.sub(r"(?i)bearer\s+\S+", "***", text)[:300])
    return rec


def journal(root: Path, rec: dict[str, Any]) -> None:
    sd = state_dir(root)
    sd.mkdir(parents=True, exist_ok=True)
    with (sd / f"journal-{time.strftime('%Y-%m-%d', time.localtime(rec['ts']))}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + chr(10))


def tick(root: Path, now: float | None = None, force: bool = False, fetch: Callable[[str], dict[str, dict[str, Any]]] | None = None,
         is_open: Callable[[str], bool] | None = None) -> list[dict[str, Any]]:
    """Sweep every provider whose snapshot is older than interval_hours. A closed gate skips the provider (nothing leaves the machine)."""
    now = time.time() if now is None else now
    cfg = config(root)
    if not cfg["enabled"] and not force:
        return []
    out = []
    for provider in PROVIDERS:
        snap = load(root, provider)
        latest = _read_json(state_dir(root) / f"{provider}.attempt.json", {}) or {}
        last = max(float((snap or {}).get("ts") or 0), float(latest.get("ts") or 0))
        if not force and now - last < float(cfg["interval_hours"]) * 3600:
            continue
        if not (is_open or gate_open)(provider):
            continue
        rec = refresh(root, provider, fetch, now)
        _write_json(state_dir(root) / f"{provider}.attempt.json", {"ts": now, "ok": rec["ok"], "error": rec.get("error")})
        journal(root, rec)
        out.append(rec)
    return out


def worker(root: Path, stop: Any, emit: Callable[..., None], check_every: float = 3600.0) -> None:
    """Supervisor thread: checks hourly (was every ten minutes, owner 2026-12-26: the sweep itself is a daily one) whether the daily sweep is due; never raises. A change of the model set is an INFORMATION event."""
    while not stop.is_set():
        try:
            for rec in tick(root):
                if not rec.get("ok"):
                    emit("PROVIDER_CATALOG_ERROR", provider=rec["provider"], error=rec.get("error"))
                else:
                    d = rec["diff"]
                    if not d["first"] and (d["added"] or d["removed"] or d["changed"]):
                        emit("PROVIDER_CATALOG_CHANGED", provider=rec["provider"], added=d["added"], removed=d["removed"], changed=sorted(d["changed"]))
        except Exception as exc:  # noqa: BLE001
            try:
                emit("PROVIDER_CATALOG_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
            except Exception:  # noqa: BLE001
                pass
        stop.wait(check_every)


# ---- what the hub asks -----------------------------------------------------------------------------------------------------

def bare(model: str) -> str:
    return model.split("/", 1)[1] if "/" in model else model


def _rejected(root: Path, provider: str, now: float | None = None) -> dict[str, float]:
    now = time.time() if now is None else now
    rows = _read_json(state_dir(root) / f"{provider}.rejected.json", {}) or {}
    return {m: float(t) for m, t in rows.items() if now - float(t) < REJECTED_TTL_S}


def record_rejected(root: Path, provider: str, model: str, now: float | None = None) -> None:
    """The provider answered 'unknown model' for this id: it is dead for REJECTED_TTL_S even before the next daily sweep."""
    now = time.time() if now is None else now
    rows = _rejected(root, provider, now)
    rows[bare(model)] = now
    _write_json(state_dir(root) / f"{provider}.rejected.json", rows)


def is_dead(root: Path, provider: str, model: str) -> bool:
    """True when the provider rejected the model recently, or a snapshot exists and does not list it as a chat model. No snapshot, no rejection = alive."""
    mid = bare(model)
    if mid in _rejected(root, provider):
        return True
    snap = load(root, provider)
    if not snap:
        return False
    row = (snap.get("models") or {}).get(mid)
    return not (row and row.get("chat"))


def live_chat_models(root: Path, provider: str) -> list[str]:
    snap = load(root, provider)
    dead = _rejected(root, provider)
    return [m for m, v in ((snap or {}).get("models") or {}).items() if v.get("chat") and m not in dead]


def strength_rank(model_id: str, row: dict[str, Any] | None = None) -> float:
    """Higher = stronger guess: parameter count from the id (27b -> 27); 'flash/mini/lite' are small (a fixed 8 unless the id has a size); no size -> 20."""
    m = SIZE_RE.search(model_id)
    size = float(m.group(1)) if m else (8.0 if SMALL_RE.search(model_id) else 20.0)
    return size + (float((row or {}).get("context") or 0) / 1e9)


def substitute(root: Path, provider: str, model: str, tier: str = "", fallbacks: dict[str, Any] | None = None,
               tried: set[str] | None = None) -> str | None:
    """Another LIVE chat model of the same provider for a dead `model` ("prov/id" in, "prov/id" out), or None when the provider has nothing else.
    `fallbacks` = models.json catalog_fallbacks[provider]: {tier: ["prov/id", ...]}; `tried` models are never returned (they already failed this job)."""
    skip = {bare(model)} | {bare(t) for t in (tried or set())}
    live = [m for m in live_chat_models(root, provider) if m not in skip and not NOT_AUTO_RE.search(m)]
    if not live:
        return None
    for want in ((fallbacks or {}).get(tier) or []) + [x for rung in ("premium", "standard", "cheap") for x in ((fallbacks or {}).get(rung) or [])]:
        if bare(want) in live:
            return f"{provider}/{bare(want)}"
    models = (load(root, provider) or {}).get("models") or {}
    best = max(live, key=lambda m: strength_rank(m, models.get(m)))
    if tier == "cheap":
        best = min(live, key=lambda m: strength_rank(m, models.get(m)))
    return f"{provider}/{best}"


def model_limits(root: Path, provider: str, model: str) -> dict[str, int | None] | None:
    """{context, output} from the newest snapshot, or None when the provider published none (callers keep their own default)."""
    row = ((load(root, provider) or {}).get("models") or {}).get(bare(model))
    if not row or not (row.get("context") or row.get("output")):
        return None
    return {"context": row.get("context"), "output": row.get("output")}


def is_unknown_model_error(text: str) -> bool:
    return bool(UNKNOWN_MODEL_RE.search(text or ""))


def summary(root: Path) -> dict[str, Any]:
    """Information for the self-check summary: per provider the snapshot age, counts and the last change (never an anomaly)."""
    out: dict[str, Any] = {}
    for provider in PROVIDERS:
        snap = load(root, provider)
        if not snap:
            out[provider] = {"snapshot": None}
            continue
        last_change = None
        for jf in sorted(state_dir(root).glob("journal-*.jsonl"), reverse=True):
            for line in reversed(jf.read_text(encoding="utf-8").splitlines()):
                with_rec = _loads(line)
                d = (with_rec or {}).get("diff") or {}
                if with_rec and with_rec.get("provider") == provider and (d.get("added") or d.get("removed") or d.get("changed")) and not d.get("first"):
                    last_change = {"at": with_rec["at"], "added": d["added"], "removed": d["removed"], "changed": sorted(d["changed"])}
                    break
            if last_change:
                break
        out[provider] = {"fetched_at": snap["fetched_at"], "age_h": round((time.time() - float(snap["ts"])) / 3600, 1), "models": len(snap["models"]),
                         "chat": live_chat_models(root, provider), "rejected": sorted(_rejected(root, provider)), "last_change": last_change}
    return out


def _loads(line: str) -> dict[str, Any] | None:
    try:
        return json.loads(line)
    except ValueError:
        return None
