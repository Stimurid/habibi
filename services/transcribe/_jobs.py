"""Job state manager: manifest, status, ledger (append-only)."""
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any

ROOT = Path(r"C:\AI\transcribe")
JOBS_DIR = ROOT / "jobs"

STATES = (
    "created", "fetching", "extracting", "transcribing", "qa",
    "publishing", "awaiting_publish", "done", "failed",
)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def new_job_id() -> str:
    return f"{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"


def job_dir(job_id: str) -> Path:
    d = JOBS_DIR / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "raw").mkdir(exist_ok=True)
    return d


def create(source: dict[str, Any], options: dict[str, Any] | None = None) -> str:
    """source: {'type': 'local'|'drive'|'url'|'youtube', 'value': str, ...}
       options: {'language': str|None, 'destination_folder_id': str|None, 'title': str|None}
    """
    job_id = new_job_id()
    d = job_dir(job_id)
    manifest = {
        "job_id": job_id,
        "created_at": _now(),
        "source": source,
        "options": options or {},
    }
    (d / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    set_status(job_id, "created", {})
    log(job_id, "created", {"source": source})
    return job_id


def load_manifest(job_id: str) -> dict[str, Any]:
    return json.loads((job_dir(job_id) / "manifest.json").read_text(encoding="utf-8"))


def status(job_id: str) -> dict[str, Any]:
    p = job_dir(job_id) / "status.json"
    if not p.exists():
        return {"state": "unknown", "job_id": job_id}
    payload = json.loads(p.read_text(encoding="utf-8"))
    payload["job_id"] = job_id
    return payload


def set_status(job_id: str, state: str, extra: dict[str, Any]) -> None:
    if state not in STATES:
        raise ValueError(f"unknown state: {state}")
    d = job_dir(job_id)
    payload = {"state": state, "updated_at": _now(), **extra}
    (d / "status.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def log(job_id: str, phase: str, extra: dict[str, Any]) -> None:
    p = job_dir(job_id) / "ledger.jsonl"
    row = {"at": _now(), "phase": phase, **extra}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def list_jobs() -> list[dict[str, Any]]:
    if not JOBS_DIR.exists():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(JOBS_DIR.iterdir()):
        if not d.is_dir():
            continue
        try:
            m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            s = status(d.name)
            out.append({
                "job_id": d.name,
                "state": s.get("state"),
                "source": m.get("source"),
                "created_at": m.get("created_at"),
            })
        except Exception as e:
            out.append({"job_id": d.name, "state": "corrupt", "error": str(e)})
    return out
