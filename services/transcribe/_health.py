"""Preflight: Whisper /health + GPU headroom + one-heavy-process rule (AGENTS.md §2)."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from typing import Any

WHISPER_HEALTH_URL = "http://127.0.0.1:8787/health"
DEFAULT_MIN_FREE_MIB = 5000
DEFAULT_LOADED_MIN_FREE_MIB = 1000


def whisper_health(timeout: float = 5.0) -> dict[str, Any]:
    """OK if service is reachable and reports either 'healthy' (model loaded) or 'idle'
    (model auto-unloaded after idle; will reload on next request).
    """
    try:
        with urllib.request.urlopen(WHISPER_HEALTH_URL, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return {"ok": data.get("status") in ("healthy", "idle"), "data": data}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def gpu_state() -> dict[str, Any]:
    """Probe GPU via nvidia-smi.

    Prefer CREATE_NO_WINDOW (no flash console on Windows GUI hosts). When the
    parent has no console at all (MCP stdio servers), that flag can make
    nvidia-smi exit 255 — fall back to a plain spawn.
    """
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,memory.used,memory.free,memory.total,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    attempts: list[dict[str, Any]] = []
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if no_window:
        attempts.append({"creationflags": no_window})
    attempts.append({})  # inherited handles / no special flags

    last_err: Exception | None = None
    for kwargs in attempts:
        try:
            out = subprocess.check_output(cmd, text=True, timeout=5, **kwargs).strip()
            parts = [p.strip() for p in out.split(",")]
            return {
                "ok": True,
                "name": parts[0],
                "used_mib": int(parts[1]),
                "free_mib": int(parts[2]),
                "total_mib": int(parts[3]),
                "utilization_pct": int(parts[4]),
            }
        except Exception as e:
            last_err = e
            continue
    return {"ok": False, "error": f"{type(last_err).__name__}: {last_err}"}


def preflight(min_free_mib: int | None = None, loaded_min_free_mib: int | None = None) -> dict[str, Any]:
    if min_free_mib is None:
        min_free_mib = int(os.environ.get("TRANSCRIBE_MIN_FREE_MIB", DEFAULT_MIN_FREE_MIB))
    if loaded_min_free_mib is None:
        loaded_min_free_mib = int(os.environ.get("TRANSCRIBE_LOADED_MIN_FREE_MIB", DEFAULT_LOADED_MIN_FREE_MIB))
    wh = whisper_health()
    gpu = gpu_state()
    reasons: list[str] = []
    if not wh.get("ok"):
        detail = wh.get("error") or wh.get("data", {}).get("status", "unknown")
        reasons.append(f"whisper_unhealthy: {detail}")
    model_loaded = bool(wh.get("data", {}).get("model_loaded")) if wh.get("ok") else False
    required_free_mib = loaded_min_free_mib if model_loaded else min_free_mib
    if gpu.get("ok") and gpu["free_mib"] < required_free_mib:
        reasons.append(f"insufficient_vram: {gpu['free_mib']} MiB free, need >= {required_free_mib}")
    if not gpu.get("ok"):
        reasons.append(f"gpu_probe_failed: {gpu.get('error')}")
    return {"ok": not reasons, "reasons": reasons, "whisper": wh, "gpu": gpu}


if __name__ == "__main__":
    import sys
    r = preflight()
    print(json.dumps(r, ensure_ascii=False, indent=2))
    sys.exit(0 if r["ok"] else 1)
