"""Write into / read an EXISTING Antigravity conversation (owner 2026-12-24).

Address form: ``antigravity:<conversationId>`` (a bare UUID works too).  Antigravity is a desktop IDE, not a browser tab,
so ``executor_chat_send`` cannot reach it.  What does work, proven on a test conversation: ``agy --print <text>
--conversation <id>`` runs one more turn in that conversation (same id, history kept) and the language server stores it,
so the IDE shows the new turn.  Reading is from the conversation's transcript on disk (read-only).

Limits, stated plainly:
* one turn runs at a time per conversation; a send to a conversation that is busy in the open IDE window is not detected;
* headless mode cannot ask for permissions: ``allow_tools=False`` (default) = ``--mode plan`` + MCP read rules for
  thoth/habibi2 only; ``allow_tools=True`` = ``--mode auto`` + skip-permissions (shell and edits run in the conversation's
  workspace) — the caller decides;
* models are run by the owner's rule only as Gemini Helium, any level (agy_run.resolve_model);
* the IDE window may need a refresh to show the turn; nothing is injected into the GUI.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import agy_run

HOMES = (Path.home() / ".gemini" / "antigravity", Path.home() / ".gemini" / "antigravity-cli")
_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_REQ = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.I | re.S)
_WRAP = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</\1>", re.I | re.S)
MAX_TEXT = 60000
READ_ALLOW = ["mcp(thoth/*)", "mcp(habibi2/*)"]
MARKER_MAX_AGE_S = 3600.0
_running: dict[str, dict[str, Any]] = {}


def _marker(root: Path, cid: str) -> Path:
    return root / "agy_chat" / f"{cid}.running"


def is_busy_locked(cid: str, root: Path | None = None) -> bool:
    """is_busy for a caller that already holds _lock."""
    if _running.get(cid, {}).get("state") == "running":
        return True
    m = _marker(root or agy_run.DEFAULT_ROOT, cid)
    try:
        return m.is_file() and (time.time() - m.stat().st_mtime) < MARKER_MAX_AGE_S
    except OSError:
        return False


def is_busy(cid: str, root: Path | None = None) -> bool:
    """A turn is running in ANY hub process: in-memory flag or a fresh marker file (the answer-wait worker runs in
    another process than the MCP server)."""
    with _lock:
        if _running.get(cid, {}).get("state") == "running":
            return True
    m = _marker(root or agy_run.DEFAULT_ROOT, cid)
    try:
        return m.is_file() and (time.time() - m.stat().st_mtime) < MARKER_MAX_AGE_S
    except OSError:
        return False
_lock = threading.RLock()


def parse_address(ref: str) -> str:
    s = (ref or "").strip()
    if s.lower().startswith("antigravity:"):
        s = s.split(":", 1)[1].strip()
    if not _ID.fullmatch(s):
        raise ValueError("antigravity address must be antigravity:<conversation UUID>")
    return s.lower()


def _homes(homes=None):
    return [Path(h) for h in (homes or HOMES)]


def _find_home(cid: str, homes=None) -> Path | None:
    for h in _homes(homes):
        if (h / "brain" / cid).is_dir() or (h / "conversations" / f"{cid}.db").is_file():
            return h
    return None


def _summary(home: Path, cid: str) -> dict[str, Any]:
    import sqlite3
    db = home / "conversation_summaries.db"
    if not db.is_file():
        return {}
    with contextlib.suppress(Exception):
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=3)
        try:
            con.row_factory = sqlite3.Row
            r = con.execute("SELECT title,workspace_uris,last_modified_time,step_count FROM conversation_summaries "
                            "WHERE conversation_id=?", (cid,)).fetchone()
            return dict(r) if r else {}
        finally:
            con.close()
    return {}


def _transcript(home: Path, cid: str) -> Path | None:
    logs = home / "brain" / cid / ".system_generated" / "logs"
    best = None
    for n in ("transcript_full.jsonl", "transcript.jsonl"):
        p = logs / n
        if p.is_file():
            k = (p.stat().st_size, n.startswith("transcript_full"))
            if best is None or k > best[0]:
                best = (k, p)
    return best[1] if best else None


def _user_text(raw: str) -> str:
    f = _REQ.findall(raw)
    return "\n".join(x.strip() for x in f if x.strip()) if f else _WRAP.sub("", raw).strip()


def read(ref: str, turns: int = 10, homes=None, root: Path | None = None) -> dict[str, Any]:
    """Last `turns` user/assistant messages of the conversation (read-only)."""
    cid = parse_address(ref)
    home = _find_home(cid, homes)
    if home is None:
        return {"ok": False, "error": "CONVERSATION_NOT_FOUND", "address": f"antigravity:{cid}"}
    meta = _summary(home, cid)
    tr = _transcript(home, cid)
    msgs: list[dict[str, Any]] = []
    if tr is not None:
        with tr.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                t, s = row.get("type"), row.get("source")
                if t == "USER_INPUT" and s == "USER_EXPLICIT":
                    role, text = "user", _user_text(str(row.get("content") or ""))
                elif t == "PLANNER_RESPONSE":
                    role, text = "assistant", str(row.get("content") or "").strip()
                else:
                    continue
                if text:
                    msgs.append({"role": role, "text": text, "at": row.get("created_at")})
    n = max(1, min(int(turns or 10), 200))
    busy = is_busy(cid, root)
    # `turns`/`total_turns` use the same shape as a browser chat read, so tab_wait can follow this conversation.
    return {"ok": True, "address": f"antigravity:{cid}", "title": meta.get("title") or "",
            "workspace": meta.get("workspace_uris") or "", "total_messages": len(msgs), "messages": msgs[-n:],
            "turns": msgs[-n:], "total_turns": len(msgs), "busy": busy, "source": "transcript", "carrier": home.name}


def list_conversations(limit: int = 30, query: str = "", homes=None) -> dict[str, Any]:
    import sqlite3
    q, rows = (query or "").casefold(), []
    for h in _homes(homes):
        db = h / "conversation_summaries.db"
        if not db.is_file():
            continue
        with contextlib.suppress(Exception):
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=3)
            try:
                con.row_factory = sqlite3.Row
                for r in con.execute("SELECT conversation_id,title,workspace_uris,last_modified_time,step_count "
                                     "FROM conversation_summaries ORDER BY last_modified_time DESC"):
                    if q and q not in f"{r['title']} {r['workspace_uris']}".casefold():
                        continue
                    rows.append({"address": f"antigravity:{r['conversation_id']}", "title": r["title"],
                                 "workspace": r["workspace_uris"], "updated": r["last_modified_time"],
                                 "steps": r["step_count"], "carrier": h.name})
            finally:
                con.close()
    rows.sort(key=lambda x: str(x["updated"]), reverse=True)
    return {"ok": True, "count": min(len(rows), limit), "total": len(rows), "conversations": rows[:max(1, limit)]}


def _workspace(meta: dict[str, Any]) -> Path | None:
    raw = str(meta.get("workspace_uris") or "")
    for part in re.split(r"[,\s\[\]\"']+", raw):
        if part.startswith("file:"):
            p = unquote(urlparse(part).path).lstrip("/") if os.name == "nt" else unquote(urlparse(part).path)
            if p and Path(p).is_dir():
                return Path(p)
    return None


def build_argv(cid: str, text: str, model: str, allow_tools: bool) -> list[str]:
    argv = ["--print", text, "--conversation", cid, "--output-format", "json", "--disable-slash-commands",
            "--model", model]
    if allow_tools:
        argv += ["--mode", "auto", "--dangerously-skip-permissions"]
    else:
        argv += ["--mode", "plan", "--settings", json.dumps({"permissions": {"allow": READ_ALLOW}})]
    return argv


def _run(cid: str, argv: list[str], cwd: Path | None, timeout: float, result_path: Path, model: str, root: Path) -> None:
    cli = shutil.which("agy.exe") or shutil.which("agy") or ""
    started = time.time()
    res = {"address": f"antigravity:{cid}", "started": started}
    try:
        if not cli:
            raise OSError("agy CLI not on PATH")
        with contextlib.suppress(Exception):
            agy_run.sync_mcp_tokens()
        proc = subprocess.Popen([cli, *argv], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=str(cwd) if cwd else None, creationflags=agy_run.NO_WINDOW)
        try:
            out_b, err_b = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            agy_run._kill_tree(proc)
            res.update(state="failed", error="TIMEOUT")
            return
        doc = agy_run._json_doc((out_b or b"").decode("utf-8", "replace"))
        resp = str((doc or {}).get("response") or "")
        ok = proc.returncode == 0 and isinstance(doc, dict) and (doc.get("status") == "SUCCESS")
        res.update(state="done" if ok else "failed", response=resp, exit=proc.returncode,
                   denied_actions=(doc or {}).get("denied_actions"),
                   conversation_id=(doc or {}).get("conversation_id"),
                   error=None if ok else ((err_b or b"").decode("utf-8", "replace")[:800] or "agy failed"))
        with contextlib.suppress(Exception):
            agy_run.update_status(root, bool(ok), "" if ok else (agy_run._classify(res.get("error") or "") or "other"),
                                  model, time.time() - started, agy_run.parse_stats(doc))
    except Exception as exc:  # noqa: BLE001
        res.update(state="failed", error=f"{type(exc).__name__}: {exc}"[:400])
    finally:
        res["seconds"] = round(time.time() - started, 1)
        with contextlib.suppress(Exception):
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        with _lock:
            _running[cid] = {"state": res.get("state"), "result": str(result_path)}
        with contextlib.suppress(Exception):
            _marker(root, cid).unlink()


def send(ref: str, text: str, *, model: str = "", allow_tools: bool = False, wait_s: float = 90.0,
         timeout: float = 1800.0, root: Path | None = None, homes=None) -> dict[str, Any]:
    """Run one more turn in an existing conversation. Returns the answer if it arrives within wait_s, else running=True
    and the answer is readable with read() when done (result file path in `result`)."""
    cid = parse_address(ref)
    text = (text or "").strip()
    if not text or len(text) > MAX_TEXT:
        return {"ok": False, "sent": False, "error": "TEXT_EMPTY_OR_TOO_LONG"}
    label = agy_run.resolve_model(model or agy_run.DEFAULT_SLUG)      # owner 2026-12-25: always Helium, never refused
    home = _find_home(cid, homes)
    if home is None:
        return {"ok": False, "sent": False, "error": "CONVERSATION_NOT_FOUND"}
    root = root or agy_run.DEFAULT_ROOT
    with _lock:
        if is_busy_locked(cid, root):
            return {"ok": False, "sent": False, "error": "CHAT_BUSY", "address": f"antigravity:{cid}"}
        _running[cid] = {"state": "running"}
    with contextlib.suppress(Exception):
        _marker(root, cid).parent.mkdir(parents=True, exist_ok=True)
        _marker(root, cid).write_text(str(time.time()), encoding="utf-8")
    result = root / "agy_chat" / f"{cid}.{int(time.time())}.json"
    cwd = _workspace(_summary(home, cid))
    th = threading.Thread(target=_run, args=(cid, build_argv(cid, text, label, allow_tools), cwd, timeout, result, label, root),
                          daemon=True)
    th.start()
    th.join(max(0.0, min(float(wait_s), 600.0)))
    if th.is_alive():
        return {"ok": True, "sent": True, "running": True, "address": f"antigravity:{cid}", "result": str(result),
                "note": "turn still running; read it with executor_chat_read(antigravity:<id>)"}
    doc = json.loads(result.read_text(encoding="utf-8")) if result.is_file() else {"state": "failed", "error": "NO_RESULT"}
    done = doc.get("state") == "done"
    return {"ok": done, "sent": done, "running": False, "address": f"antigravity:{cid}", "response": doc.get("response"),
            "error": doc.get("error"), "denied_actions": doc.get("denied_actions"), "seconds": doc.get("seconds"),
            "mode": "auto+tools" if allow_tools else "plan(read-only)"}
