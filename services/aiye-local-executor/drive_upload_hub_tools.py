"""Hub tool upload_local_source: a local file on this host -> a Drive folder, in the BACKGROUND (never blocks the caller).

start() launches services/drive-upload/drive_upload_big.py as a detached process and returns op_id at once; status() reads the typed
result (stages LOCAL_VERIFY / UPLOAD / DRIVE_READBACK, file_id, actual_parent_id, sizes, sha256, error_code, next_action).
Idempotent (same name + same bytes in that folder is reused, a different file with that name is never overwritten)."""
from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[1] / "drive-upload" / "drive_upload_big.py"


def _dir(root: Path) -> Path:
    d = Path(root) / "drive-upload-ops"
    d.mkdir(parents=True, exist_ok=True)
    return d


def start(root: Path, source_path: str, destination_folder_id: str, expected_sha256: str = "", mime_type: str = "", name: str = "") -> dict[str, Any]:
    if not Path(source_path).is_file():
        return {"ok": False, "error_code": "NO_SOURCE", "next_action": "pass the absolute path of a file on this host"}
    if not destination_folder_id or not all(c.isalnum() or c in "-_" for c in destination_folder_id.replace("ROOT", "x")):
        return {"ok": False, "error_code": "BAD_FOLDER_ID", "next_action": "pass the Drive folder id (or ROOT)"}
    op = "up-" + uuid.uuid4().hex[:10]
    out = _dir(root) / f"{op}.json"
    cmd = [sys.executable, "-I", str(SCRIPT), source_path, destination_folder_id]
    for flag, val in (("--sha256", expected_sha256), ("--mime", mime_type), ("--name", name)):
        if val:
            cmd += [flag, val]
    f = out.open("w", encoding="utf-8")
    subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, env={**__import__("os").environ, "PYTHONUTF8": "1"},
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))  # not DETACHED_PROCESS: it overrides NO_WINDOW, the venv launcher's child python.exe then opens a visible console
    (_dir(root) / f"{op}.meta").write_text(json.dumps({"op_id": op, "source_path": source_path, "folder": destination_folder_id, "started": time.time()}), encoding="utf-8")
    return {"ok": True, "op_id": op, "status": "RUNNING", "note": "Not blocking. Ask executor_upload_local_source_status(op_id); the call is idempotent, a repeat never duplicates."}


def status(root: Path, op_id: str) -> dict[str, Any]:
    if not op_id.startswith("up-") or not op_id[3:].isalnum():
        return {"ok": False, "error_code": "BAD_OP_ID"}
    f = _dir(root) / f"{op_id}.json"
    if not f.exists():
        return {"ok": False, "error_code": "UNKNOWN_OP"}
    txt = f.read_text(encoding="utf-8", errors="replace").strip()
    try:
        return {"ok": True, **json.loads(txt)}
    except ValueError:
        return {"ok": True, "status": "RUNNING", "stage": "UPLOAD", "log_tail": txt[-300:]}
