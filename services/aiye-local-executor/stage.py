"""Long text in small pieces for chats whose big tool calls die (2026-12-08).

ChatGPT loses its tool session ("The previous Code Mode continuation is no longer available") while it generates a
large tool call: the facade journal shows every call up to ~3 KB arriving and no bigger one ever arriving. So a chat
puts long text here part by part (executor_stage), each call small, and then passes the string "@stage:<id>" as the
value of any argument; remote_dispatch replaces it with the whole text before the tool runs.

Parts are files STAGE_DIR/<id>/<part>.txt. Sending the same part again is harmless (REPLAYED), so after a lost
session the chat just resends what `missing` lists. Stages older than KEEP_DAYS are dropped.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

STAGE_DIR = Path(os.environ.get("AIYE_STAGE_DIR", r"C:\AI\llm\aiye-executor\state\stage"))
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
REF_RE = re.compile(r"^@stage:([A-Za-z0-9._:-]{1,80})$")
MAX_PART_CHARS = 6000
MAX_PARTS = 300
KEEP_DAYS = 7


class StageError(ValueError):
    pass


def _dir(stage_id: str) -> Path:
    if not ID_RE.match(stage_id or ""):
        raise StageError("stage_id: 1-80 chars of A-Z a-z 0-9 . _ : -")
    return STAGE_DIR / stage_id.replace(":", "_")


def _meta(d: Path) -> dict[str, Any]:
    try:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _have(d: Path) -> list[int]:
    return sorted(int(p.stem) for p in d.glob("*.txt") if p.stem.isdigit())


def _sweep() -> None:
    try:
        cutoff = time.time() - KEEP_DAYS * 86400
        for d in STAGE_DIR.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def summary(stage_id: str) -> dict[str, Any]:
    d = _dir(stage_id)
    have = _have(d) if d.exists() else []
    total = int(_meta(d).get("total") or 0) if d.exists() else 0
    upto = total or (max(have) if have else 0)
    missing = [i for i in range(1, upto + 1) if i not in have]
    chars = sum(len((d / f"{i:04d}.txt").read_bytes().decode("utf-8")) for i in have)
    complete = bool(have) and not missing and (total == 0 or len(have) >= total)
    return {"stage_id": stage_id, "parts_have": have, "total": total or None, "missing": missing, "chars": chars,
            "complete": complete, "use_as": f"@stage:{stage_id}"}


def put(stage_id: str, part: int, text: str, total: int = 0) -> dict[str, Any]:
    try:
        d = _dir(stage_id)
        part, total = int(part), int(total or 0)
        if not 1 <= part <= MAX_PARTS:
            raise StageError(f"part: 1..{MAX_PARTS}")
        if total and not part <= total <= MAX_PARTS:
            raise StageError("total: the number of parts, >= part")
        if not isinstance(text, str) or not text:
            raise StageError("text: a non-empty string")
        if len(text) > MAX_PART_CHARS:
            raise StageError(f"text: at most {MAX_PART_CHARS} chars per part (keep parts ~1500 chars: big calls lose the chat session)")
    except (StageError, TypeError, ValueError) as exc:
        return {"ok": False, "error": f"STAGE_BAD_ARGS: {exc}"}
    _sweep()
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{part:04d}.txt"
    status = "STORED"
    if f.exists():
        status = "REPLAYED" if f.read_bytes().decode("utf-8") == text else "REPLACED"
    if status != "REPLAYED":
        tmp = f.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8", newline="")
        os.replace(tmp, f)
    if total:
        meta = _meta(d)
        meta["total"] = total
        (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    os.utime(d, None)
    return {"ok": True, "status": status, "part": part, **summary(stage_id)}


def text_of(stage_id: str) -> str:
    s = summary(stage_id)
    if not s["parts_have"]:
        raise StageError(f"STAGE_UNKNOWN: nothing staged under {stage_id!r}")
    if not s["complete"]:
        raise StageError(f"STAGE_INCOMPLETE: {stage_id!r} misses parts {s['missing']}; send them with executor_stage, then repeat this call")
    d = _dir(stage_id)
    return "".join((d / f"{i:04d}.txt").read_bytes().decode("utf-8") for i in s["parts_have"])


def resolve(value: Any) -> tuple[Any, list[str]]:
    """Replace every string that is exactly "@stage:<id>" (anywhere inside dicts/lists) by the staged text.
    Returns (new value, ids used). Raises StageError if a referenced stage is unknown or incomplete."""
    used: list[str] = []

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            m = REF_RE.match(v.strip())
            if m:
                used.append(m.group(1))
                return text_of(m.group(1))
            return v
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    return walk(value), used
