"""While you were away: the first facade call of a ChatGPT session after a pause carries what finished meanwhile.

Bug-01MACD92RQKZ / Bug-01MAC12ZJ5N3 (2026-12-21): a chat turn was cut ("You stopped") with no hub call in flight (all calls before the cut
lasted < 14 s, all ok). The work kept going, and the next turn had to rebuild the picture by hand. The hub cannot stop the cut, but it can
make the next call self-sufficient: jobs and host processes of THIS session (or of the chat it is mapped to) that reached a final state
since the session's previous call are listed once, with the exact next read. No state is changed by reading."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

GAP_S = float(os.environ.get("AIYE_RESUME_GAP_S", "30"))
LIMIT = 8
SESSION_RE = re.compile(r"^[0-9a-f]{10}$")


def _state_path(root: Path, session: str) -> Path:
    return Path(root) / "state" / "session-resume" / f"{session}.json"


def _ts(iso: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except (TypeError, ValueError):
        return None


def _candidates(cf, root: Path, now: float):
    """Recent jobs with their caller block, including jobs that name only a session (cf.scan wants a chat or a label), plus host processes."""
    try:
        entries = list(os.scandir(Path(root) / "jobs"))
    except OSError:
        entries = []
    for e in entries:
        if not e.name.startswith("jx-"):
            continue
        try:
            mt = e.stat().st_mtime
        except OSError:
            continue
        if now - mt > cf.SCAN_WINDOW_S:
            continue
        info = cf._caller(root, e.name, mt)
        if info:
            yield e.name, info
    yield from cf.scan_procs(root, now)


def build(root: Path, session: str, now: float | None = None, gap_s: float | None = None) -> dict[str, Any] | None:
    """None unless this session paused for >= gap_s and something of it finished in the pause. Always records this call's time. Never raises."""
    try:
        session = str(session or "")
        if not SESSION_RE.match(session):
            return None
        now = time.time() if now is None else now
        gap = GAP_S if gap_s is None else gap_s
        path = _state_path(root, session)
        prev = None
        try:
            prev = float(json.loads(path.read_text(encoding="utf-8")).get("last_call"))
        except (OSError, ValueError, TypeError):
            prev = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"last_call": now}), encoding="utf-8")
        except OSError:
            pass
        if prev is None or now - prev < gap:
            return None
        import chat_follow as cf
        mapped = cf.chat_for_session(Path(root), session)
        rows = []
        for jid, info in _candidates(cf, Path(root), now):
            if info.get("session") != session and not (mapped and info.get("chat") == mapped):
                continue
            st = cf.job_state(Path(root), jid)
            if st.get("state") not in cf.TERMINAL:
                continue
            ended = _ts(st.get("updated_at"))
            if ended is None or ended < prev:
                continue
            rows.append((ended, st))
        if not rows:
            return None
        rows.sort(key=lambda r: r[0])
        shown = [{"job_id": st["job_id"], "state": st["state"], "ticket": st.get("ticket"), "summary": (st.get("summary") or "")[:160],
                  "finished_at": st.get("updated_at")} for _, st in rows[-LIMIT:]]
        return {"paused_s": round(now - prev), "finished": shown, "more": max(0, len(rows) - LIMIT),
                "next": "These ended while you were away (a cut turn loses nothing in the hub). Read each with executor_report(job_id) "
                        "(processes p-...: executor_proc_read(proc_id, since=0)); do not resubmit work that already has a receipt."}
    except Exception:  # noqa: BLE001 - a digest must never break a call
        return None
