"""Keep the hub's OpenRouter FREE model rungs alive (owner 2026-11-24, t14u: "обновить список бесплатных моделей ... и поставить
обновлялку регулярную, пару раз в неделю скан и обновление").

The OpenRouter free lineup changes often: cohere/north-mini-code:free and nvidia/nemotron-3-super-120b-a12b:free left the
catalogue and every openrouter rung died (MODEL_PROBLEMS). This script, run by the Windows task
AIYE-OpenRouter-FreeModels-Refresh (Mon/Thu 05:00) or by hand:

  1. reads the live catalogue https://openrouter.ai/api/v1/models (3 tries with backoff). Unreachable / unparsable =>
     NOTHING is changed (the current list stays), the run is logged and exits 0;
  2. keeps the free set: id ends in ':free', prompt and completion price exactly 0, text in/out, tool calling, context
     >= 128k, and (when known) offered by the opencode CLI catalogue the hub actually runs openrouter jobs through
     (models_check.cached_models);
  3. for each openrouter tier in models.json (cheap=code, standard=reasoning, premium=premium) keeps the current model when it
     is still in that set and answers a tiny smoke prompt; otherwise picks the best-scoring live replacement that answers
     the smoke prompt and is not already named anywhere in the two files;
  4. replaces each dead id by its replacement TEXTUALLY in models.json and routing_rules.json (formatting and comments are
     preserved, every place the id was named moves together), refreshes the price-row note, validates the JSON, backs both
     files up under <root>/backups/openrouter-free-refresh/<timestamp>/ and writes atomically (aborts if a file changed
     under it). Budgets/caps are never touched: only model ids of the openrouter agent, which accepts ':free' ids only;
  5. re-runs models_check.check() so model_problems.json reflects the new list at once (the hub re-reads both JSON files
     on every routing decision; no supervisor restart is needed).

Smoke calls: at most MAX_SMOKE per run (OpenRouter free limit is 20/min and 50/day), max_tokens small, spaced out.
The API key is resolved from the Proteus broker (secret://llm/openrouter/api-key) into this process only; never logged.
Idempotent: a run with nothing dead writes nothing but the log and state file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "packages" / "llm_shell" / "src"))
sys.path.insert(0, str(HERE))

DEFAULT_ROOT = Path(r"C:\AI\llm\aiye-executor")
CATALOG_URL = "https://openrouter.ai/api/v1/models"
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
KEY_URI = "secret://llm/openrouter/api-key"
MIN_CONTEXT = 128_000
MAX_SMOKE = 8
SMOKE_GAP_S = 4.0
TIER_ROLE = {"cheap": "code", "standard": "reasoning", "premium": "premium"}
UA = "aiye-executor-openrouter-free-refresh/1.0"
# <root>/openrouter-free/prefs.json (owner-editable, optional): {"avoid": {"id": "why"}, "demote": {"id": "why"}, "prefer": {"id": "why"}}
# avoid = never picked; demote = -4 score; prefer = +4 score. A missing/broken file means no preferences.
PREF_DELTA = 4.0


# ---------------------------------------------------------------- small utils
def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Log:
    def __init__(self, path: Path, echo: bool = True):
        self.path, self.echo = path, echo
        path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, msg: str) -> None:
        line = f"{now_iso()} {msg}"
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.echo:
            try:
                print(line, flush=True)
            except Exception:  # noqa: BLE001 - console encoding under a scheduled task
                pass


def http_json(url: str, *, data: dict | None = None, headers: dict | None = None, timeout: float = 30.0) -> tuple[int, Any]:
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body else "GET",
                                 headers={"User-Agent": UA, "Accept": "application/json",
                                          **({"Content-Type": "application/json"} if body else {}), **(headers or {})})
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            payload = None
        return e.code, payload


def fetch_catalog(log: Log, tries: int = 3) -> list[dict] | None:
    for attempt in range(1, tries + 1):
        try:
            status, payload = http_json(CATALOG_URL, timeout=40)
            if status == 200 and isinstance(payload, dict) and isinstance(payload.get("data"), list) and payload["data"]:
                return payload["data"]
            log(f"catalog attempt {attempt}: HTTP {status}, unusable payload")
        except Exception as e:  # noqa: BLE001 - network flakiness is expected
            log(f"catalog attempt {attempt}: {type(e).__name__}: {str(e)[:200]}")
        if attempt < tries:
            time.sleep(15 * attempt)
    return None


def is_zero(v: Any) -> bool:
    try:
        return float(v) == 0.0
    except (TypeError, ValueError):
        return False


def free_models(catalog: list[dict]) -> dict[str, dict]:
    out = {}
    for m in catalog:
        mid = str(m.get("id") or "")
        p = m.get("pricing") or {}
        arch = m.get("architecture") or {}
        params = m.get("supported_parameters") or []
        if not mid.endswith(":free") or not (is_zero(p.get("prompt")) and is_zero(p.get("completion"))):
            continue
        if "text" not in (arch.get("input_modalities") or ["text"]) or "text" not in (arch.get("output_modalities") or ["text"]):
            continue
        if "tools" not in params or int(m.get("context_length") or 0) < MIN_CONTEXT:
            continue
        out["openrouter/" + mid] = m
    return out


def params_b(text: str) -> tuple[float, float]:
    """(total, active) billions of parameters guessed from the id/description (0 when unknown)."""
    total = active = 0.0
    m = re.search(r"(\d+(?:\.\d+)?)b[-_ ]?a(\d+(?:\.\d+)?)b", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*b(?:illion)?\s+active", text) or re.search(r"(\d+(?:\.\d+)?)b active", text)
    if m:
        active = float(m.group(1))
    m = re.search(r"(\d+(?:\.\d+)?)\s*b(?:illion)?\s+total", text) or re.search(r"out of (\d+(?:\.\d+)?)b", text)
    if m:
        total = float(m.group(1))
    if not total:
        m = re.search(r"[-/](\d+(?:\.\d+)?)b\b", text)
        if m:
            total = float(m.group(1))
    return total, active


def score(mid: str, m: dict, role: str) -> float:
    text = (mid + " " + str(m.get("name") or "") + " " + str(m.get("description") or "")).lower()
    params = m.get("supported_parameters") or []
    ctx = int(m.get("context_length") or 0)
    s = math.log2(max(ctx, 1) / 1000.0)                       # 128k -> 7, 1M -> 10
    s += 1.0 if "reasoning" in params else 0.0
    s += 0.5 if "structured_outputs" in params or "response_format" in params else 0.0
    total, active = params_b(text)
    size = active or (total / 8 if total else 0)
    s += min(math.log2(size + 1), 6.0) if size else 1.5
    if total and total < 10:
        s -= 6.0                                               # 1-9B dense toys are not a rung
    if re.search(r"\b(nano|lightning|mini|tiny|1\.7b|omni)\b", text):
        s -= 2.5
    kw_code = len(re.findall(r"\b(coding|code|software|agentic|terminal|codebase|swe)\b", text))
    kw_reason = len(re.findall(r"\b(reasoning|frontier|orchestration|research|math)\b", text))
    if role == "code":
        s += min(kw_code, 4) * 1.5
    elif role == "reasoning":
        s += min(kw_reason, 4) * 1.2 + min(kw_code, 2) * 0.5
    else:
        s += min(kw_reason, 4) * 1.0 + (total / 100 if total else 0)
    if "preview" in text:
        s -= 1.0                                               # previews vanish first and were slow through opencode (ERNIE 5.5 Flash Preview 70-129 s for PONG, 2026-11-24)
    if "retained" in text or "used to train" in text or "logged" in text:
        s -= 1.0                                               # prompt-retention providers: lower, not excluded
    return round(s, 2)


def resolve_key() -> str | None:
    if os.environ.get("OPENROUTER_API_KEY"):
        return os.environ["OPENROUTER_API_KEY"]
    try:
        from aorus_llm import secrets as llm_secrets
        return llm_secrets.resolve(KEY_URI) or None
    except Exception:  # noqa: BLE001
        return None


def smoke(mid: str, key: str) -> dict:
    """One tiny chat call. ok = HTTP 200 with a non-error choice; pong = the answer contains PONG."""
    model = mid.removeprefix("openrouter/")
    t0 = time.time()
    try:
        status, payload = http_json(CHAT_URL, timeout=90, headers={"Authorization": f"Bearer {key}",
                                                                    "X-Title": "aiye-executor free refresh"},
                                    data={"model": model, "max_tokens": 400,
                                          "messages": [{"role": "user", "content": "Reply with exactly one word: PONG"}]})
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": None, "error": f"{type(e).__name__}: {str(e)[:160]}", "s": round(time.time() - t0, 1)}
    res = {"status": status, "s": round(time.time() - t0, 1)}
    if status == 200 and isinstance(payload, dict) and payload.get("choices"):
        msg = (payload["choices"][0] or {}).get("message") or {}
        content = str(msg.get("content") or "")
        res.update(ok=True, pong="PONG" in content.upper(), answer=content.strip()[:40],
                   provider=payload.get("provider"), tokens=(payload.get("usage") or {}).get("total_tokens"))
    else:
        err = (payload or {}).get("error") if isinstance(payload, dict) else None
        res.update(ok=False, error=str((err or {}).get("message") if isinstance(err, dict) else err or payload)[:200])
        res["rate_limited"] = status == 429
    return res


# ---------------------------------------------------------------- config editing
def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def replace_ids(text: str, mapping: dict[str, str]) -> str:
    for old, new in mapping.items():
        text = text.replace(f'"{old}"', f'"{new}"')
    return text


def refresh_price_note(text: str, mid: str, note: str) -> str:
    pat = re.compile(r'("' + re.escape(mid) + r'":\s*\{"in":\s*0(?:\.0)?,\s*"out":\s*0(?:\.0)?,\s*"confidence":\s*")([^"]*)(")')
    return pat.sub(lambda m: m.group(1) + note.replace('"', "'") + m.group(3), text, count=1)


def write_atomic(path: Path, text: str, expect_hash: str) -> None:
    current = path.read_text(encoding="utf-8-sig")
    if sha(current) != expect_hash:
        raise RuntimeError(f"{path.name} changed while the refresh was running; nothing written")
    tmp = path.with_name(path.name + ".orfree.tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, path)


# ---------------------------------------------------------------- main
def run(args: argparse.Namespace) -> int:
    root = Path(args.root)
    state_dir = root / "openrouter-free"
    log = Log(state_dir / "refresh.log", echo=not args.quiet)
    models_path, routing_path = Path(args.models), Path(args.routing)
    log(f"=== run start (dry_run={args.dry_run}) models={models_path} routing={routing_path}")
    state: dict[str, Any] = {"schema": "AIYE_OPENROUTER_FREE_REFRESH_v1", "started_at": now_iso(), "dry_run": args.dry_run}

    def finish(result: str, code: int = 0) -> int:
        state.update(result=result, finished_at=now_iso())
        try:
            (state_dir / "last-run.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        log(f"=== run end: {result}")
        return code

    catalog = fetch_catalog(log)
    if catalog is None:
        return finish("catalog unreachable: list kept unchanged")
    free = free_models(catalog)
    state["catalog_models"] = len(catalog)
    snap = {k: {"context": v.get("context_length"), "created": v.get("created"), "name": v.get("name")} for k, v in free.items()}
    (state_dir / "free-catalog-latest.json").write_text(json.dumps({"at": now_iso(), "free": snap}, indent=2, ensure_ascii=False),
                                                        encoding="utf-8")
    log(f"catalog: {len(catalog)} models, {len(free)} usable free (tools, ctx>={MIN_CONTEXT}): {sorted(free)}")
    if not free:
        return finish("no usable free model in the catalogue: list kept unchanged")

    cli_known = None
    try:
        import models_check
        cli = models_check.cached_models(root)
        if cli:
            cli_known = {m for m in cli if m.startswith("openrouter/")}
    except Exception as e:  # noqa: BLE001
        log(f"opencode catalogue unreadable ({type(e).__name__}); CLI filter skipped")
    if cli_known is not None:
        dropped = sorted(set(free) - cli_known)
        if dropped:
            log(f"not offered by the opencode CLI catalogue (skipped): {dropped}")
        free = {k: v for k, v in free.items() if k in cli_known}

    mtext = models_path.read_text(encoding="utf-8-sig")
    rtext = routing_path.read_text(encoding="utf-8-sig")
    mhash, rhash = sha(mtext), sha(rtext)
    tiers = (json.loads(mtext).get("tiers") or {}).get("openrouter") or {}
    state["before"] = dict(tiers)
    log(f"current tiers: {tiers}")

    key = None if args.no_smoke else resolve_key()
    if not args.no_smoke and not key:
        log("OpenRouter key not resolvable: smoke tests impossible, nothing replaced this run")
        return finish("no key: list kept unchanged")
    smokes: dict[str, dict] = {}

    def try_smoke(mid: str) -> dict:
        if args.no_smoke:
            return {"ok": True, "skipped": True}
        if mid in smokes:
            return smokes[mid]
        if len(smokes) >= MAX_SMOKE:
            return {"ok": False, "error": "smoke budget for this run used up"}
        if smokes:
            time.sleep(SMOKE_GAP_S)
        r = smoke(mid, key)
        smokes[mid] = r
        log(f"smoke {mid}: {json.dumps(r, ensure_ascii=False)}")
        return r

    prefs = {}
    try:
        prefs = json.loads((state_dir / "prefs.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        pass
    avoid = set((prefs.get("avoid") or {}).keys())
    demote = set((prefs.get("demote") or {}).keys())
    prefer = set((prefs.get("prefer") or {}).keys())

    def pscore(k: str, v: dict, role: str) -> float:
        return round(score(k, v, role) - (PREF_DELTA if k in demote else 0) + (PREF_DELTA if k in prefer else 0), 2)

    mapping: dict[str, str] = {}
    used = set(tiers.values())
    for tier in ("cheap", "standard", "premium"):
        cur = tiers.get(tier)
        if not cur or cur in mapping:
            continue
        role = TIER_ROLE[tier]
        if cur in free:
            r = try_smoke(cur)
            if r.get("ok") or r.get("rate_limited") or "budget" in str(r.get("error")):
                log(f"{tier}: keep {cur} (live in catalogue; smoke {'ok' if r.get('ok') else 'inconclusive'})")
                continue
            log(f"{tier}: {cur} is listed but failed the smoke test -> replacing")
        else:
            log(f"{tier}: {cur} is GONE from the free catalogue -> replacing")
        ranked = sorted(((pscore(k, v, role), k) for k, v in free.items()
                         if k not in used and k not in avoid and f'"{k}"' not in mtext and f'"{k}"' not in rtext), reverse=True)
        log(f"{tier} ({role}) candidates: {ranked[:6]}")
        pick = None
        for _s, cand in ranked[:4]:
            r = try_smoke(cand)
            if r.get("ok") and (r.get("pong") or r.get("skipped")) and float(r.get("s") or 0) <= 60:
                pick = cand
                break
        if pick:
            mapping[cur] = pick
            used.add(pick)
            log(f"{tier}: {cur} -> {pick}")
        else:
            log(f"{tier}: no live replacement answered; {cur} left as is (the hub keeps skipping it)")

    state["smokes"] = smokes
    state["mapping"] = mapping
    if not mapping:
        state["after"] = dict(tiers)
        return finish("nothing to change")

    new_m, new_r = replace_ids(mtext, mapping), replace_ids(rtext, mapping)
    day = datetime.now().strftime("%Y-%m-%d")
    for old, new in mapping.items():
        sm = smokes.get(new, {})
        note = (f"catalogue price 0 on {day} (openrouter_free_refresh.py replaced {old.removeprefix('openrouter/')}); "
                f"ctx {free[new].get('context_length')}; direct API smoke "
                f"{'PONG' if sm.get('pong') else ('answered' if sm.get('ok') else 'not run')} {day}")
        new_m = refresh_price_note(new_m, new, note)
    try:
        after = (json.loads(new_m).get("tiers") or {}).get("openrouter") or {}
        json.loads(new_r)
    except ValueError as e:
        return finish(f"edited JSON does not parse ({e}); nothing written", 1)
    if any(not re.fullmatch(r"openrouter/[\w.\-/]+:free", v or "") for v in after.values()):
        return finish("a non-free id would land on the openrouter tiers; nothing written", 1)
    state["after"] = dict(after)
    if args.dry_run:
        log(f"dry run: would write tiers {after}")
        return finish("dry run: changes computed, nothing written")

    bdir = root / "backups" / "openrouter-free-refresh" / datetime.now().strftime("%Y%m%d-%H%M%S")
    bdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(models_path, bdir / models_path.name)
    shutil.copy2(routing_path, bdir / routing_path.name)
    (bdir / "mapping.json").write_text(json.dumps(mapping, indent=2), encoding="utf-8")
    log(f"backup: {bdir}")
    try:
        write_atomic(models_path, new_m, mhash)
        write_atomic(routing_path, new_r, rhash)
    except Exception as e:  # noqa: BLE001
        shutil.copy2(bdir / models_path.name, models_path)
        shutil.copy2(bdir / routing_path.name, routing_path)
        return finish(f"write failed ({e}); originals restored from {bdir}", 1)
    state["backup"] = str(bdir)
    try:
        import models_check
        res = models_check.check(root, models_path=models_path, routing_path=routing_path)
        state["model_problems_after"] = res.get("missing")
        log(f"models_check after write: unknown={res.get('unknown')} missing={[m['model'] for m in res.get('missing') or []]}")
    except Exception as e:  # noqa: BLE001
        log(f"models_check after write failed: {type(e).__name__}")
    return finish(f"updated: {mapping}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--models", default=str(HERE / "models.json"))
    ap.add_argument("--routing", default=str(HERE / "routing_rules.json"))
    ap.add_argument("--dry-run", action="store_true", help="compute and smoke-test, write nothing to the configs")
    ap.add_argument("--no-smoke", action="store_true", help="skip the smoke calls (tests only)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    try:
        return run(args)
    except Exception as e:  # noqa: BLE001 - a scheduled run must leave a trace, never a silent crash
        Log(Path(args.root) / "openrouter-free" / "refresh.log", echo=not args.quiet)(f"FATAL {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
