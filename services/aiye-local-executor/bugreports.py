"""Bug-report inbox of the hub (2026-12-18).

A client of the hub (ChatGPT over MCP, Hestia over OpenClaw, Codex, Cursor, ...) says «take a bug report»: one call, one JSON file.
Taking a report is cheap and automatic: no model, no job, nothing in the background.
WORKING a report (`aiye-exec doctor review <bug_id>`) happens ONLY on the owner's explicit command, one bug per call,
with a hard token cap and at most two attempts. Nothing here starts by itself: no tick, no counter, no cron, no «all open bugs».
(History: the earlier automatic «doctor» (AIYE_EVOLUTION, HUB-EVO-*) burned ~25 M tokens for nothing.)

Layout under <root>/bugreports/:
  <yyyy-mm-dd>/bug-<ulid>.json   one file per report (the source of truth, replaced atomically)
  index.jsonl                    append-only: one line per event (received / status change); the last line of an id wins
  doctor_spend.jsonl             one line per finished doctor attempt (tokens, verdict, wasted)
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
PANEL_URL = os.environ.get("AIYE_PANEL_URL", "http://127.0.0.1:8765")

BUG_KINDS = ("hang", "wrong_result", "lost_result", "policy_violation", "ux", "other")
SEVERITIES = ("low", "normal", "high")
STATUSES = ("open", "taken", "resolved", "wont_fix")
VERDICTS = ("fixed", "hypothesis", "cannot_reproduce", "human_needed")
TITLE_MAX = 120
BODY_MAX = 20000
REQ_MAX = 2000

DOCTOR_CLIENT = "AIYE-DOCTOR"          # jobs of the doctor carry this client: autorepair never retries them, no doctor reviews them
DOCTOR_MAX_ATTEMPTS = 2
DOCTOR_DEFAULT_TOKENS = 1_000_000
DOCTOR_TERMINAL = ("SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT")

BUG_ID_RE = re.compile(r"^bug-[0-9A-HJKMNP-TV-Z]{26}$")
CALL_ID_RE = re.compile(r"^h[xk]-[0-9a-f]{6,40}$")
JOB_ID_RE = re.compile(r"^jx-[0-9A-Za-z_-]{3,60}$")
TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,79}$")

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_WRITE_LOCK = threading.Lock()
_VIEW_CACHE: dict[str, Any] = {"key": None, "value": None}


class BugError(ValueError):
    """A refused report or a refused doctor command; the text is meant for the caller."""


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    """bug-<ULID>: 48-bit millisecond time + 80 random bits, Crockford base32 (sortable by receipt time)."""
    n = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[n & 31])
        n >>= 5
    return "bug-" + "".join(reversed(chars))


def bugs_dir(root: Path | str = DEFAULT_ROOT) -> Path:
    return Path(root) / "bugreports"


def index_path(root: Path | str = DEFAULT_ROOT) -> Path:
    return bugs_dir(root) / "index.jsonl"


def viewer_url(bug_id: str) -> str:
    return f"{PANEL_URL.rstrip('/')}/bug/{bug_id}"


# ------------------------------------------------------------------ files

def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{secrets.token_hex(3)}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _index_append(root: Path | str, row: dict[str, Any]) -> None:
    """One write() of one short line: concurrent writers cannot interleave inside a line."""
    path = index_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(row, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    with _WRITE_LOCK, open(path, "ab") as fh:
        fh.write(line)


def _index_row(bug: dict[str, Any]) -> dict[str, Any]:
    return {"id": bug["id"], "received_at": bug["received_at"], "kind": bug["kind"], "title": bug["title"],
            "from": bug.get("from") or {}, "severity": bug["severity"], "status": bug["status"], "at": utc()}


def _find_file(root: Path | str, bug_id: str) -> Path | None:
    if not BUG_ID_RE.match(str(bug_id or "")):
        return None
    base = bugs_dir(root)
    if not base.exists():
        return None
    for day in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True):
        p = day / f"{bug_id}.json"
        if p.exists():
            return p
    return None


def get(root: Path | str, bug_id: str) -> dict[str, Any] | None:
    p = _find_file(root, bug_id)
    if p is None:
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save(root: Path | str, bug: dict[str, Any]) -> None:
    p = _find_file(root, bug["id"])
    if p is None:
        day = str(bug["received_at"])[:10]
        p = bugs_dir(root) / day / f"{bug['id']}.json"
    _atomic_write(p, bug)


def set_status(root: Path | str, bug_id: str, status: str, **fields: Any) -> dict[str, Any]:
    if status not in STATUSES:
        raise BugError(f"status must be one of {', '.join(STATUSES)}")
    bug = get(root, bug_id)
    if bug is None:
        raise BugError(f"unknown bug {bug_id}")
    bug["status"] = status
    bug.update(fields)
    save(root, bug)
    _index_append(root, _index_row(bug))
    return bug


# ------------------------------------------------------------------ context + snapshot

def _tail(path: Path, n: int = 4096) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(max(0, size - n))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _json_file(path: Path, cap: int = 200_000) -> Any:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if len(raw) > cap:
        return {"truncated": True, "bytes": len(raw), "head": raw[:cap]}
    try:
        return json.loads(raw)
    except ValueError:
        return {"unparsed": raw[:2000]}


def job_context(root: Path | str, job_id: str) -> dict[str, Any]:
    folder = Path(root) / "jobs" / job_id
    if not folder.is_dir():
        return {"job_id": job_id, "found": False}
    return {"job_id": job_id, "found": True,
            "receipt": _json_file(folder / "receipt.json"),
            "diagnosis": _json_file(folder / "diagnosis.json"),
            "stderr_tail": _tail(folder / "stderr.log", 4096)}


def _default_call_log(call_id: str) -> Any:
    import host_relay_hub_tools as hr
    return hr.host_exec_recent("", 5, call_id)


def _small(value: Any, cap: int = 800) -> Any:
    try:
        return value if len(json.dumps(value, default=str)) <= cap else None
    except (TypeError, ValueError):
        return None


def panel_snapshot(fetch: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Aggregated fields of /data.json at this moment (never the whole document). {} if the panel does not answer."""
    try:
        if fetch is not None:
            d = fetch()
        else:
            with urllib.request.urlopen(PANEL_URL.rstrip("/") + "/data.json", timeout=2) as r:
                d = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - a missing snapshot must not lose the report
        return {}
    sup = d.get("supervisor") or {}
    snap = {"now": d.get("now"), "running": len(d["running"]) if isinstance(d.get("running"), list) else d.get("running"), "queued": d.get("queued_total"),
            "counts": d.get("counts"), "gated_closed": d.get("gated_closed"), "ui": d.get("ui"),
            "supervisor": {k: sup.get(k) for k in ("status", "updated", "active", "slots_total")},
            "alarm": _small(d.get("alarm")), "provider_cooldown": _small(d.get("provider_cooldown"))}
    return {k: v for k, v in snap.items() if v is not None}


_VERSION_CACHE: dict[str, Any] = {}


def hub_version() -> str:
    """git short SHA of the hub's working copy (cached for a minute)."""
    now = time.monotonic()
    if _VERSION_CACHE.get("exp", 0) > now:
        return _VERSION_CACHE["v"]
    try:
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        v = out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        v = "unknown"
    _VERSION_CACHE.update(v=v, exp=now + 60)
    return v


# ------------------------------------------------------------------ intake

def _check_iso(value: str) -> str:
    if not value:
        return ""
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BugError("last_seen_at must be an ISO date/time, e.g. 2026-12-18T14:30:00+03:00") from exc
    return value


def report_bug(root: Path | str, kind: str, title: str, body: str, *, call_id: str = "", job_id: str = "", ticket: str = "",
               last_seen_at: str = "", severity: str = "normal", requested_action: str = "",
               caller: dict[str, Any] | None = None, snapshot_fn: Callable[[], dict[str, Any]] | None = None,
               call_log_fn: Callable[[str], Any] | None = None, version: str | None = None) -> dict[str, Any]:
    """Take one report. Raises BugError for a malformed one. No model, no job, no background work."""
    kind = str(kind or "").strip()
    if kind not in BUG_KINDS:
        raise BugError(f"kind must be one of {', '.join(BUG_KINDS)}")
    title = str(title or "").strip()
    if not title:
        raise BugError("title is required")
    if len(title) > TITLE_MAX:
        raise BugError(f"title is {len(title)} chars; at most {TITLE_MAX}")
    body = str(body or "").strip()
    if not body:
        raise BugError("body is required")
    severity = str(severity or "normal").strip() or "normal"
    if severity not in SEVERITIES:
        raise BugError(f"severity must be one of {', '.join(SEVERITIES)}")
    call_id, job_id, ticket = (str(call_id or "").strip(), str(job_id or "").strip(), str(ticket or "").strip())
    if call_id and not CALL_ID_RE.match(call_id):
        raise BugError("call_id looks like hx-<hex> (returned by executor_host_exec)")
    if job_id and not JOB_ID_RE.match(job_id):
        raise BugError("job_id looks like jx-... (returned by executor_submit / executor_order)")
    if ticket and not TICKET_RE.match(ticket):
        raise BugError("ticket looks like HUB-XYZ-001")
    received = utc()
    bug: dict[str, Any] = {
        "id": new_id(), "received_at": received, "status": "open", "kind": kind, "title": title, "body": body[:BODY_MAX],
        "severity": severity, "from": caller or {}, "hub_version": version or hub_version(),
        "panel": panel_snapshot(snapshot_fn),
    }
    for key, val in (("call_id", call_id), ("job_id", job_id), ("ticket", ticket), ("last_seen_at", _check_iso(str(last_seen_at or "").strip())),
                     ("requested_action", str(requested_action or "").strip()[:REQ_MAX])):
        if val:
            bug[key] = val
    context: dict[str, Any] = {}
    if call_id:
        try:
            context["call_log"] = (call_log_fn or _default_call_log)(call_id)
        except Exception as exc:  # noqa: BLE001 - context is a convenience; the report is what matters
            context["call_log"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    if job_id:
        context["job"] = job_context(root, job_id)
    if context:
        bug["context"] = context
    save(root, bug)
    _index_append(root, _index_row(bug))
    return bug


def intake(root: Path | str, **kw: Any) -> dict[str, Any]:
    """The MCP-facing wrapper: {ok, id, viewer_url} or {ok: False, error}."""
    try:
        bug = report_bug(root, **kw)
    except BugError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "id": bug["id"], "viewer_url": viewer_url(bug["id"]), "status": "open",
            "context_attached": sorted((bug.get("context") or {}).keys())}


def status(root: Path | str, bug_id: str) -> dict[str, Any]:
    bug_id = str(bug_id or "").strip()
    bug = get(root, bug_id)
    if bug is None:
        return {"ok": False, "error": f"unknown bug {bug_id!r}"}
    finalize_pending(root, bug_id)           # a finished doctor job whose command was interrupted is collected here (read-only for the owner's run)
    bug = get(root, bug_id) or bug
    out = {"ok": True, "id": bug_id, "status": bug["status"], "viewer_url": viewer_url(bug_id)}
    if bug.get("doctor_review"):
        out["doctor_review"] = bug["doctor_review"]
    return out


# ------------------------------------------------------------------ panel block

def _fold(root: Path | str) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    try:
        with open(index_path(root), "rb") as fh:
            for raw in fh:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("id"):
                    rows[r["id"]] = r
    except OSError:
        pass
    return rows


def doctor_spend(root: Path | str) -> dict[str, Any]:
    tokens = runs = wasted = unknown = 0
    last = ""
    try:
        with open(bugs_dir(root) / "doctor_spend.jsonl", "rb") as fh:
            for raw in fh:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                runs += 1
                t = r.get("tokens")
                if isinstance(t, (int, float)):
                    tokens += int(t)
                else:
                    unknown += 1
                wasted += bool(r.get("wasted"))
                last = r.get("at") or last
    except OSError:
        pass
    return {"label": "Доктор", "tokens": tokens, "runs": runs, "wasted_runs": wasted, "unknown_runs": unknown, "last": last}


def view(root: Path | str) -> dict[str, Any]:
    """The `bugs` block of /data.json: counters + the last ten. Reads only the index (cached by its size+mtime)."""
    ip, sp = index_path(root), bugs_dir(root) / "doctor_spend.jsonl"
    key = tuple((p.stat().st_size, p.stat().st_mtime_ns) if p.exists() else None for p in (ip, sp)) + (str(root),)
    if _VIEW_CACHE["key"] == key:
        return _VIEW_CACHE["value"]
    rows = _fold(root)
    counts = {s: 0 for s in STATUSES}
    by_kind: dict[str, int] = {}
    for r in rows.values():
        counts[r.get("status") if r.get("status") in counts else "open"] += 1
        by_kind[r.get("kind", "other")] = by_kind.get(r.get("kind", "other"), 0) + 1
    recent = sorted(rows.values(), key=lambda r: (r.get("received_at", ""), r.get("id", "")), reverse=True)[:10]
    out = {**counts, "total": len(rows), "by_kind": by_kind,
           "recent": [{k: r.get(k) for k in ("id", "title", "kind", "severity", "from", "received_at", "status")} for r in recent],
           "doctor_spend": doctor_spend(root)}
    _VIEW_CACHE.update(key=key, value=out)
    return out


# ------------------------------------------------------------------ viewer (served by the panel)

def viewer_html(bug: dict[str, Any]) -> str:
    import html
    return ("<!doctype html><meta charset=utf-8><title>" + html.escape(bug["id"]) + "</title>"
            "<style>body{background:#0b0f14;color:#d7e0ea;font:14px/1.4 Consolas,monospace;margin:16px}"
            "pre{white-space:pre-wrap;word-break:break-word}h1{font-size:16px}</style>"
            f"<h1>{html.escape(bug['id'])} · {html.escape(bug.get('status', ''))} · {html.escape(bug.get('title', ''))}</h1>"
            "<pre>" + html.escape(json.dumps(bug, ensure_ascii=False, indent=2, default=str)) + "</pre>")


def serve_bug(root: Path | str, path: str, accept: str = "") -> tuple[bytes, str] | None:
    """/bug/<id>, /bug/<id>.json, /api/bug?id=<id> -> (body, content-type) or None when unknown."""
    p = path.split("?")[0]
    want_json = p.endswith(".json") or p.startswith("/api/bug") or ("application/json" in accept and "text/html" not in accept)
    if p.startswith("/api/bug"):
        m = re.search(r"[?&]id=([^&]+)", path)
        bug_id = m.group(1) if m else ""
    else:
        bug_id = p[len("/bug/"):]
        if bug_id.endswith(".json"):
            bug_id = bug_id[:-5]
    bug = get(root, bug_id)
    if bug is None:
        return None
    if want_json:
        return json.dumps(bug, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8"
    return viewer_html(bug).encode(), "text/html; charset=utf-8"


# ------------------------------------------------------------------ doctor (owner's command only)

def doctor_guard(bug_id: Any) -> str:
    """One explicit bug id, nothing else: no «all», no list, no wildcard, no empty."""
    text = str(bug_id or "").strip()
    if not text:
        raise BugError("doctor review needs an explicit <bug_id>: one bug per call, never «all open bugs»")
    if not BUG_ID_RE.match(text):
        raise BugError(f"{text!r} is not a bug id (bug-<26 chars>); one bug per call, no lists or wildcards")
    return text


def _is_doctor_made(root: Path | str, bug: dict[str, Any]) -> bool:
    """A bug about the doctor's own job (or filed by the doctor) is not reviewed by a doctor: the loop is cut at once."""
    frm = bug.get("from") or {}
    if str(frm.get("client") or "") == DOCTOR_CLIENT or str(frm.get("label") or "").lower().startswith("doctor"):
        return True
    jid = bug.get("job_id")
    if jid:
        spec = _json_file(Path(root) / "jobs" / jid / "spec.json") or {}
        if isinstance(spec, dict) and spec.get("client") == DOCTOR_CLIENT:
            return True
    for run in (bug.get("doctor") or {}).get("runs") or []:
        if jid and run.get("job_id") == jid:
            return True
    return False


def build_prompt(bug: dict[str, Any], max_tokens: int) -> str:
    ctx = json.dumps(bug.get("context") or {}, ensure_ascii=False, default=str)[:30000]
    return (
        "Ты разбираешь ОДИН багрепорт клиента хаба AIYE (C:\\projects\\aorus-ecosystem-live\\services\\aiye-local-executor). "
        "Бюджет: не более " + str(max_tokens) + " токенов на весь разбор; уложись заметно меньше. "
        "Не создавай новых задач, багрепортов и вызовов `aiye-exec doctor`; не запускай никого другого. Только этот один баг.\n\n"
        f"ID: {bug['id']}\nВид: {bug['kind']}  Важность: {bug['severity']}  Версия хаба при приёме: {bug.get('hub_version')}\n"
        f"Заголовок: {bug['title']}\n\nОписание клиента:\n{bug['body']}\n\n"
        f"Что хотят увидеть разобранным: {bug.get('requested_action') or '(не указано)'}\n"
        f"Связи: call_id={bug.get('call_id') or '-'} job_id={bug.get('job_id') or '-'} ticket={bug.get('ticket') or '-'} "
        f"last_seen_at={bug.get('last_seen_at') or '-'}\n\nСнимок панели на момент приёма: "
        f"{json.dumps(bug.get('panel') or {}, ensure_ascii=False, default=str)[:3000]}\n\nПрикреплённый контекст (журнал вызова / задача):\n{ctx}\n\n"
        "Задача: найди причину по коду и логам, воспроизведи, если можешь. Если правки не разрешены, только диагноз и предложения.\n"
        "ОТВЕТ закончи ровно одним блоком ```json с полями: "
        '{"verdict": "fixed|hypothesis|cannot_reproduce|human_needed", "summary": "2-5 предложений", '
        '"commits": ["sha", ...], "proposed_tasks": [{"title": "...", "why": "..."}]}. '
        "Пустой или бессодержательный ответ считается холостым расходом токенов."
    )


_JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)


def parse_review(text: str) -> dict[str, Any] | None:
    """The doctor's verdict block, or None when the answer is empty / has no usable verdict (= NO_CODE_DELIVERABLE)."""
    text = text or ""
    cands = _JSON_BLOCK.findall(text)
    if not cands:
        m = re.findall(r"\{[^{}]*\"verdict\"[^{}]*\}", text, re.S)
        cands = m
    for raw in reversed(cands):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("verdict") in VERDICTS:
            return {"verdict": d["verdict"], "summary": str(d.get("summary") or "")[:4000],
                    "commits": [str(c)[:64] for c in (d.get("commits") or [])][:20],
                    "proposed_tasks": [t for t in (d.get("proposed_tasks") or []) if isinstance(t, dict)][:20]}
    return None


def _job_tokens(root: Path | str, job_id: str) -> int | None:
    rec = _json_file(Path(root) / "jobs" / job_id / "receipt.json") or {}
    t = rec.get("tokens") if isinstance(rec, dict) else None
    if isinstance(t, dict) and any(isinstance(t.get(k), (int, float)) for k in ("input", "output")):
        total = int(t.get("input") or 0) + int(t.get("output") or 0)
        return total if total or t.get("source") not in (None, "unknown", "not_started") else None
    return None


def _job_state(root: Path | str, job_id: str) -> str:
    st = _json_file(Path(root) / "jobs" / job_id / "status.json") or {}
    return str(st.get("state") or "") if isinstance(st, dict) else ""


def _spend_append(root: Path | str, row: dict[str, Any]) -> None:
    p = bugs_dir(root) / "doctor_spend.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK, open(p, "ab") as fh:
        fh.write((json.dumps(row, ensure_ascii=False, default=str) + "\n").encode("utf-8"))


def _mark_diagnosis(root: Path | str, job_id: str, quality: str) -> None:
    """Make «the doctor burned tokens for nothing» visible in the job's own diagnosis.json (best effort)."""
    p = Path(root) / "jobs" / job_id / "diagnosis.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        d["quality"] = quality
        d["doctor_wasted"] = True
        _atomic_write(p, d)
    except (OSError, ValueError):
        pass


def collect_attempt(root: Path | str, bug_id: str, run: dict[str, Any]) -> dict[str, Any]:
    """Read one FINISHED doctor job into its run record: tokens, parsed verdict or NO_CODE_DELIVERABLE. Idempotent."""
    job_id = run["job_id"]
    report = Path(root) / "jobs" / job_id / "report.md"
    try:
        text = report.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    review = parse_review(text)
    run["tokens"] = _job_tokens(root, job_id)
    run["state"] = _job_state(root, job_id)
    run["finished_at"] = utc()
    if review is None:
        run.update(quality="NO_CODE_DELIVERABLE", wasted=True)
        _mark_diagnosis(root, job_id, "NO_CODE_DELIVERABLE")
    else:
        run.update(quality="OK", wasted=False, review=review)
    _spend_append(root, {"bug_id": bug_id, "job_id": job_id, "attempt": run.get("attempt"), "tokens": run["tokens"],
                         "quality": run["quality"], "wasted": run["wasted"], "at": run["finished_at"]})
    return run


def _apply_outcome(root: Path | str, bug_id: str, bug: dict[str, Any], human_reason: str = "") -> dict[str, Any]:
    """Write doctor_review + status from the runs of the bug. A good verdict decides the status; otherwise HUMAN."""
    runs = (bug.get("doctor") or {}).get("runs") or []
    good = next((r for r in reversed(runs) if r.get("review")), None)
    spent = sum(r.get("tokens") or 0 for r in runs)
    if good:
        rv = good["review"]
        review = {**rv, "job_id": good["job_id"], "tokens_total": spent, "attempts": len(runs), "at": utc()}
        new_status = {"fixed": "resolved", "hypothesis": "taken"}.get(rv["verdict"], "open")
    else:
        review = {"verdict": "human_needed", "summary": human_reason or "HUMAN: доктор не дал проработки", "commits": [],
                  "proposed_tasks": [], "tokens_total": spent, "attempts": len(runs), "at": utc(),
                  "human": True, "quality": "NO_CODE_DELIVERABLE"}
        new_status = "open"
    bug["doctor"]["pending"] = None
    bug["doctor"]["spent_tokens"] = spent
    return set_status(root, bug_id, new_status, doctor=bug["doctor"], doctor_review=review)


def finalize_pending(root: Path | str, bug_id: str) -> None:
    """If a doctor job of this bug finished while its owner command was gone, record its outcome. Starts NOTHING."""
    bug = get(root, bug_id)
    if not bug:
        return
    pend = (bug.get("doctor") or {}).get("pending")
    if not pend or _job_state(root, pend["job_id"]) not in DOCTOR_TERMINAL:
        return
    run = collect_attempt(root, bug_id, dict(pend))
    bug["doctor"].setdefault("runs", []).append(run)
    _apply_outcome(root, bug_id, bug, "HUMAN: попытка доктора завершилась без разбора; повторить может только владелец")


def run_doctor_review(root: Path | str, bug_id: Any, *, submit: Callable[[dict[str, Any]], str], max_tokens: int = DOCTOR_DEFAULT_TOKENS,
                      model: str | None = None, allow_edits: bool = False, max_seconds: int = 1200, poll_s: float = 10.0,
                      sleep: Callable[[float], None] = time.sleep, wait_limit_s: float | None = None) -> dict[str, Any]:
    """The owner's command. ONE bug, at most two attempts, hard token cap checked between attempts, a failed doctor never makes a doctor.
    Attempt 2 starts only after an EMPTY attempt 1 (NO_CODE_DELIVERABLE) and only while budget remains; otherwise HUMAN and stop."""
    bug_id = doctor_guard(bug_id)
    if os.environ.get("AIYE_DOCTOR_RUN") == "1":
        raise BugError("doctor_does_not_start_doctor: this process is itself a doctor run")
    max_tokens = int(max_tokens)
    if max_tokens <= 0:
        raise BugError("--max-tokens must be positive")
    bug = get(root, bug_id)
    if bug is None:
        raise BugError(f"unknown bug {bug_id}")
    if _is_doctor_made(root, bug):
        raise BugError("doctor_does_not_review_doctor: this bug concerns a doctor's own job; the owner reads it by hand")
    finalize_pending(root, bug_id)
    bug = get(root, bug_id) or bug
    doc = bug.setdefault("doctor", {})
    if doc.get("pending"):
        raise BugError(f"a doctor job {doc['pending']['job_id']} for this bug is still running; wait for it")
    doc["runs"] = []                      # a new explicit command starts a new two-attempt allowance (the old runs stay in the spend journal)
    doc["max_tokens"] = max_tokens
    spent = 0
    reason = ""
    for attempt in range(1, DOCTOR_MAX_ATTEMPTS + 1):
        if spent >= max_tokens:
            reason = f"HUMAN: лимит {max_tokens} токенов исчерпан ({spent}); повторить может только владелец"
            break
        spec: dict[str, Any] = {"agent": "auto", "kind": "reasoning", "mode": "code" if allow_edits else "audit", "role": "analyze",
                                "prompt": build_prompt(bug, max_tokens - spent), "client": DOCTOR_CLIENT, "ticket": "HUB-BUG-DOCTOR",
                                "max_seconds": int(max_seconds)}
        if allow_edits:
            spec["allow_edits"] = True
        if model:
            spec["model"] = model
        else:
            spec["model_tier"] = "premium"       # never the router's cheapest pick (a free/flash model's empty answer burns the cap); --model overrides
        job_id = submit(spec)
        run = {"attempt": attempt, "job_id": job_id, "started_at": utc(), "model": model or "premium"}
        doc["pending"] = dict(run)
        if bug.get("status") == "open":
            bug["status"] = "taken"
        bug["doctor"] = doc
        set_status(root, bug_id, bug["status"], doctor=doc)
        t0 = time.monotonic()
        limit = wait_limit_s if wait_limit_s is not None else max_seconds + 300
        while _job_state(root, job_id) not in DOCTOR_TERMINAL:
            if time.monotonic() - t0 > limit:
                return {"ok": False, "bug_id": bug_id, "job_id": job_id, "state": "STILL_RUNNING",
                        "note": f"job {job_id} still running; its outcome is recorded by `executor_bug_status {bug_id}` once it ends"}
            sleep(poll_s)
        run = collect_attempt(root, bug_id, run)
        doc["runs"].append(run)
        doc["pending"] = None
        spent += run.get("tokens") or 0
        bug = get(root, bug_id) or bug
        bug["doctor"] = doc
        if run.get("review"):
            break
        if attempt == DOCTOR_MAX_ATTEMPTS:
            reason = f"HUMAN: две попытки доктора без проработки (NO_CODE_DELIVERABLE), потрачено {spent} токенов; повторить может только владелец"
    if not any(r.get("review") for r in doc["runs"]) and not reason:
        reason = "HUMAN: доктор остановлен; повторить может только владелец"
    bug["doctor"] = doc
    final = _apply_outcome(root, bug_id, bug, reason)
    rv = final.get("doctor_review") or {}
    return {"ok": not rv.get("human"), "bug_id": bug_id, "status": final["status"], "verdict": rv.get("verdict"),
            "tokens_total": rv.get("tokens_total"), "attempts": rv.get("attempts"), "summary": rv.get("summary"),
            "viewer_url": viewer_url(bug_id)}
