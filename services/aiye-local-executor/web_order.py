"""Pull-model orders executed by a ChatGPT chat through the Hub facade.

The store deliberately contains no credentials and performs no background work.  A
caller creates and readies an order, a chat pulls it, and the Hub records and verifies
the returned evidence.  Every update is a same-directory atomic replace.
"""
from __future__ import annotations

import hashlib
import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import statistics
import uuid
from datetime import datetime, timezone
from typing import Any

import ticket_gate


STATUSES = ("DRAFT", "READY", "DELIVERED", "SUBMITTED", "VERIFIED", "REJECTED", "EXPIRED")
ROLES = ("review", "analyze", "plan", "doc", "implement")
FORMATS = ("diff", "doc", "json")
ID_RE = re.compile(r"^WO-\d{8}-\d{3}$")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class WebOrderError(ValueError):
    pass


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def store(root: Path) -> Path:
    return Path(root) / "web-orders"


DEFAULT_POLICY = {
    "enabled": False, "min_queue_eta_s": 300,
    "allowed_roles": ["review", "analyze", "plan", "doc"],
    "max_prompt_chars": 8000, "never_when_tests_needed": True,
    "only_caller": "CHATGPT", "expire_after_s": 1500,
}


def policy(root: Path) -> dict[str, Any]:
    value = dict(DEFAULT_POLICY)
    path = store(root) / "defer_policy.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            value.update({k: raw[k] for k in DEFAULT_POLICY if k in raw})
    except (OSError, ValueError):
        pass
    return value


def queue_eta_s(root: Path, exclude_job_id: str | None = None) -> int:
    queued = 0
    for path in (Path(root) / "jobs").glob("jx-*/status.json"):
        if exclude_job_id and path.parent.name == exclude_job_id:
            continue
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("state") in ("QUEUED", "RUNNING"):
                queued += 1
        except (OSError, ValueError):
            pass
    return queued * 300


def defer_decision(root: Path, spec: dict[str, Any], defer_ok: bool = False,
                   prefer_queue: bool = False,
                   exclude_job_id: str | None = None) -> tuple[bool, str]:
    cfg = policy(root)
    if prefer_queue:
        return False, "caller preferred queue"
    if not (defer_ok or cfg["enabled"]):
        return False, "defer policy is off"
    caller = str(spec.get("client") or "").upper()
    if caller != str(cfg["only_caller"]).upper():
        return False, f"caller {caller or 'UNKNOWN'} is not {cfg['only_caller']}"
    role = str(spec.get("role") or "").lower()
    if role not in cfg["allowed_roles"]:
        return False, f"role {role} is not eligible"
    prompt_chars = len(str(spec.get("prompt") or ""))
    if prompt_chars > int(cfg["max_prompt_chars"]):
        return False, f"prompt {prompt_chars} chars exceeds {cfg['max_prompt_chars']}"
    if cfg["never_when_tests_needed"] and (spec.get("test_cmd") or spec.get("tests_needed")):
        return False, "tests are required"
    eta = queue_eta_s(root, exclude_job_id=exclude_job_id)
    # Explicit caller opt-in permits a small task even below the automatic queue threshold.
    if not defer_ok and eta < int(cfg["min_queue_eta_s"]):
        return False, f"queue ETA {eta}s is below {cfg['min_queue_eta_s']}s"
    return True, f"queue ETA {eta}s; prompt {prompt_chars} chars"


def _path(root: Path, order_id: str) -> Path:
    if not ID_RE.fullmatch(str(order_id)):
        raise WebOrderError("invalid web order id")
    return store(root) / f"{order_id}.json"


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WebOrderError("unknown web order") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise WebOrderError(f"unreadable web order: {exc}") from exc
    if not isinstance(value, dict):
        raise WebOrderError("web order record must be an object")
    return value


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _next_id(root: Path, now: datetime | None = None) -> str:
    day = (now or datetime.now(timezone.utc)).strftime("%Y%m%d")
    used = []
    for path in store(root).glob(f"WO-{day}-*.json") if store(root).exists() else ():
        if ID_RE.fullmatch(path.stem):
            used.append(int(path.stem.rsplit("-", 1)[1]))
    number = max(used, default=0) + 1
    if number > 999:
        raise WebOrderError("daily web order id space exhausted")
    return f"WO-{day}-{number:03d}"


def _required_text(raw: dict[str, Any], key: str) -> str:
    value = str(raw.get(key) or "").strip()
    if not value:
        raise WebOrderError(f"{key} is required")
    return value


def create(root: Path, raw: dict[str, Any]) -> dict[str, Any]:
    ticket = ticket_gate.find(raw.get("ticket"))
    if not ticket:
        raise WebOrderError("TICKET_REQUIRED: " + ticket_gate.HELP)
    ticket_gate.check(ticket)
    role = str(raw.get("role") or raw.get("kind") or "").strip().lower()
    if role not in ROLES:
        raise WebOrderError("role/kind must be review | analyze | plan | implement")
    result_format = str(raw.get("result_format") or "").strip().lower()
    if result_format not in FORMATS:
        raise WebOrderError("result_format must be diff | doc | json")
    max_cycles = int(raw.get("max_cycles", 3))
    if not 1 <= max_cycles <= 20:
        raise WebOrderError("max_cycles must be between 1 and 20")
    instructions = _required_text(raw, "instructions")
    title = _required_text(raw, "title")
    order_id = _next_id(root)
    branch = f"aiye/chatgpt/{ticket}-{order_id}"
    supplied_delivery = raw.get("deliver_to") if isinstance(raw.get("deliver_to"), dict) else {}
    rec: dict[str, Any] = {
        "order_id": order_id,
        "ticket": ticket,
        "decision_id": str(raw.get("decision_id") or "") or None,
        "kind": role,
        "role": role,
        "title": title,
        "instructions": instructions,
        "repo": str(raw.get("repo") or "") or None,
        "ref": str(raw.get("ref") or "") or None,
        "test_cmd": raw.get("test_cmd") or None,
        "result_format": result_format,
        "deliver_to": {
            "git_branch": str(supplied_delivery.get("git_branch") or branch),
            "drive_folder": str(supplied_delivery.get("drive_folder") or "results/"),
        },
        "stop_conditions": [str(x) for x in (raw.get("stop_conditions") or [])],
        "max_cycles": max_cycles,
        "expire_after_s": int(policy(root)["expire_after_s"]),
        "status": "DRAFT",
        "created_utc": utc(),
        "delivered_utc": None,
        "submitted": None,
        "verification": None,
        "last_seen_utc": None,
        "original_job_id": str(raw.get("original_job_id") or "") or None,
        "completion_job_id": None,
        "late": False,
        "parent_order_id": raw.get("parent_order_id") or None,
        "part_index": raw.get("part_index"),
        "parts_total": raw.get("parts_total"),
        "route_hint": raw.get("route_hint") or None,
        "original_task": raw.get("original_task") if isinstance(raw.get("original_task"), dict) else None,
    }
    # Match the job duplicate gate's intent without conflating web orders with token jobs.
    for old in list_orders(root):
        if old.get("status") not in ("VERIFIED", "REJECTED", "EXPIRED") and old.get("ticket") == ticket:
            same = old.get("instructions") == instructions and old.get("repo") == rec["repo"] and old.get("ref") == rec["ref"]
            if same:
                raise WebOrderError(f"DUPLICATE_ORDER: {old['order_id']}")
    _write(_path(root, order_id), rec)
    return rec


def get(root: Path, order_id: str, deliver: bool = True) -> dict[str, Any]:
    path = _path(root, order_id)
    rec = _read(path)
    if deliver:
        if rec.get("status") not in ("READY", "DELIVERED"):
            raise WebOrderError("web order can be delivered only from READY or DELIVERED")
        if rec["status"] == "READY":
            rec["status"] = "DELIVERED"
            rec["delivered_utc"] = utc()
            rec["last_seen_utc"] = rec["delivered_utc"]
            _write(path, rec)
    return rec


def ready(root: Path, order_id: str) -> dict[str, Any]:
    path = _path(root, order_id)
    rec = _read(path)
    if rec.get("status") != "DRAFT":
        raise WebOrderError("ready requires DRAFT")
    rec["status"] = "READY"
    _write(path, rec)
    return rec


def brief(rec: dict[str, Any]) -> str:
    submit = ("hub_call -> executor_web_order_submit({"
              f'"order_id":"{rec["order_id"]}","branch":"{rec["deliver_to"]["git_branch"]}",'
              '"drive_url":"<url-or-empty>","summary":"<summary>","claimed_tests":[],"tool_calls_total":0})')
    stops = "; ".join(rec.get("stop_conditions") or []) or "none"
    heartbeat = ("hub_call -> executor_web_order_progress({"
                 f'"order_id":"{rec["order_id"]}","note":"<progress>","tool_calls_so_far":<count>}})')
    expire_after_s = int(rec.get("expire_after_s") or DEFAULT_POLICY["expire_after_s"])
    return (f"{rec['order_id']} · {rec['title']}\n{rec['instructions']}\n"
            f"Deliver Git: {rec['deliver_to']['git_branch']}\nDeliver Drive: {rec['deliver_to']['drive_folder']}\n"
            f"Submit exactly with: {submit}\n"
            f"Heartbeat while working (before {expire_after_s}s of silence): {heartbeat}\n"
            f"Stop conditions: {stops}\nMax cycles: {rec['max_cycles']}")


def _completion_job(root: Path, rec: dict[str, Any]) -> str:
    jid = rec.get("completion_job_id") or "jx-" + uuid.uuid4().hex[:12]
    folder = Path(root) / "jobs" / jid
    folder.mkdir(parents=True, exist_ok=True)
    submitted = rec.get("submitted") or {}
    verdict = ((rec.get("verification") or {}).get("verdict") or
               ("UNCOMMITTED_CHANGES" if submitted.get("branch") else "ANSWER_ONLY"))
    spec = {"schema": "AIYE_LOCAL_EXEC_TASK_v0.1", "job_id": jid, "kind": "web-oracle-self",
            "agent": "chatgpt", "model": rec.get("chat_model_setting") or "(self-reported)",
            "role": rec.get("role"), "ticket": rec.get("ticket"), "client": "CHATGPT",
            "mode": "code" if rec.get("result_format") == "diff" else "audit",
            "allow_edits": rec.get("result_format") == "diff", "repo": rec.get("repo"),
            "ref": rec.get("ref"), "created_at": rec.get("created_utc"),
            "web_order_id": rec.get("order_id"), "synthetic_web_order_completion": True}
    receipt = {"job_id": jid, "kind": "web-oracle-self", "state": "SUCCEEDED",
               "quality": "OK", "agent": "chatgpt", "model": rec.get("chat_model_setting"),
               "role": rec.get("role"), "ticket": rec.get("ticket"), "client": "CHATGPT",
               "started_at": rec.get("started_at") or rec.get("delivered_utc"),
               "ended_at": rec.get("ended_at") or (rec.get("receipt") or {}).get("submitted_utc"),
               "outcome": {"evidence": verdict}, "verdict": verdict,
               "branch": submitted.get("branch"), "drive_url": submitted.get("drive_url"),
               "chat_model_setting": rec.get("chat_model_setting"), "effort": rec.get("effort"),
               "tool_calls_total": rec.get("tool_calls_total"), "chat_url": rec.get("chat_url"),
               "web_order_id": rec.get("order_id")}
    _write(folder / "spec.json", spec)
    (folder / "prompt.txt").write_text(rec.get("instructions") or "", encoding="utf-8")
    _write(folder / "receipt.json", receipt)
    _write(folder / "status.json", {"job_id": jid, "state": "SUCCEEDED", "updated_at": receipt["ended_at"]})
    _write(folder / "published.json", {"job_id": jid})
    (folder / "report.md").write_text(
        f"# Web oracle result {jid}\n\n**Order:** {rec['order_id']}\n\n**Verdict:** {verdict}\n\n"
        f"**Summary:** {submitted.get('summary') or ''}\n\n**Branch:** {submitted.get('branch') or '—'}\n\n"
        f"**Drive:** {submitted.get('drive_url') or '—'}\n", encoding="utf-8")
    return jid


def _sync_completion(root: Path, rec: dict[str, Any]) -> None:
    jid = rec.get("completion_job_id")
    if not jid:
        return
    path = Path(root) / "jobs" / jid / "receipt.json"
    try:
        receipt = _read(path)
    except WebOrderError:
        return
    verified = (rec.get("verification") or {}).get("verdict")
    if verified == "VERIFIED":
        evidence = "COMMITTED" if (rec.get("submitted") or {}).get("branch") else "ANSWER_ONLY"
    elif verified == "REJECTED":
        evidence = "NO_CHANGES" if rec.get("result_format") == "diff" else "ANSWER_ONLY"
    else:
        evidence = "ANSWER_ONLY" if rec.get("result_format") != "diff" else "UNCOMMITTED_CHANGES"
    receipt["verdict"] = evidence
    receipt["outcome"] = {"evidence": evidence}
    receipt["verification"] = rec.get("verification")
    _write(path, receipt)
    report_path = path.parent / "report.md"
    report_path.write_text(
        f"# Web oracle result {jid}\n\n**Order:** {rec['order_id']}\n\n**Verdict:** {evidence}\n\n"
        f"**Summary:** {(rec.get('submitted') or {}).get('summary') or ''}\n\n"
        f"**Verification:** {(rec.get('verification') or {}).get('note') or '—'}\n",
        encoding="utf-8")


def submit(root: Path, order_id: str, branch: str, drive_url: str, summary: str,
           claimed_tests: list[str] | None, caller: str = "CHATGPT", **calibration: Any) -> dict[str, Any]:
    path = _path(root, order_id)
    rec = _read(path)
    late = rec.get("status") == "EXPIRED"
    if rec.get("status") not in ("DELIVERED", "EXPIRED"):
        raise WebOrderError("submit requires DELIVERED")
    expected = rec.get("deliver_to", {}).get("git_branch")
    branch = str(branch or "").strip()
    if rec.get("result_format") == "diff" and branch != expected:
        raise WebOrderError(f"branch must be {expected}")
    summary = str(summary or "").strip()
    if not summary:
        raise WebOrderError("summary is required")
    when = utc()
    rec["status"] = "SUBMITTED"
    rec["late"] = late
    rec["submitted"] = {
        "branch": branch or None,
        "drive_url": str(drive_url or "") or None,
        "summary": summary,
        "claimed_tests": [str(x) for x in (claimed_tests or [])],
    }
    rec["receipt"] = {
        "prompt_sha256": hashlib.sha256(rec["instructions"].encode("utf-8")).hexdigest(),
        "created_utc": rec["created_utc"],
        "delivered_utc": rec["delivered_utc"],
        "submitted_utc": when,
        "caller": caller,
        "cycle_count": 1,
    }
    for key in ("chat_model_setting", "effort", "started_at", "ended_at", "chat_url"):
        value = str(calibration.get(key) or "").strip()
        if value or rec.get(key) is None:
            rec[key] = value or None
    calls = int(calibration.get("tool_calls_total") or 0)
    rec["tool_calls_total"] = calls or int((rec.get("progress") or {}).get("tool_calls_so_far") or 0)
    rec["last_seen_utc"] = when
    rec["completion_job_id"] = _completion_job(root, rec)
    rec["receipt"].update({k: rec.get(k) for k in ("chat_model_setting", "effort", "tool_calls_total", "started_at", "ended_at", "chat_url")})
    _write(path, rec)
    return rec


def from_job(root: Path, spec: dict[str, Any], job_id: str | None = None,
             route_hint: str = "deferred") -> dict[str, Any]:
    prompt = str(spec.get("prompt") or "")
    fmt = "diff" if spec.get("mode") == "code" or spec.get("allow_edits") else "doc"
    raw = {"ticket": spec.get("ticket"), "decision_id": spec.get("decision_id"),
           "role": spec.get("role"), "title": str(spec.get("purpose") or prompt.splitlines()[0] or "Deferred task")[:160],
           "instructions": prompt, "repo": spec.get("repo"), "ref": spec.get("ref"),
           "test_cmd": spec.get("test_cmd"), "result_format": fmt,
           "original_job_id": job_id, "original_task": spec, "route_hint": route_hint}
    rec = create(root, raw)
    rec = ready(root, rec["order_id"])
    return get(root, rec["order_id"])


def progress(root: Path, order_id: str, note: str = "", tool_calls_so_far: int = 0,
             **calibration: Any) -> dict[str, Any]:
    path = _path(root, order_id)
    rec = _read(path)
    if rec.get("status") not in ("DELIVERED", "EXPIRED"):
        raise WebOrderError("progress requires DELIVERED or EXPIRED")
    rec["last_seen_utc"] = utc()
    rec["progress"] = {"note": str(note or "")[:1000], "tool_calls_so_far": int(tool_calls_so_far or 0)}
    for key in ("chat_model_setting", "effort", "started_at", "chat_url"):
        if calibration.get(key) is not None:
            rec[key] = str(calibration[key]) or None
    _write(path, rec)
    return rec


def _repin_ref(raw: dict[str, Any]) -> dict[str, str] | None:
    """If the job pins `ref_sha` and the ref has moved, pin the current tip instead and add one line to the prompt.
    Returns {"from": old, "to": new} when it changed something. A failed lookup drops the pin rather than keep a stale one."""
    old = str(raw.get("ref_sha") or "")
    repo, ref = str(raw.get("repo") or ""), str(raw.get("ref") or "")
    if not old or not repo or not ref:
        return None
    try:
        out = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}"], capture_output=True, text=True,
                             timeout=20, creationflags=NO_WINDOW)
        tip = out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        tip = ""
    if not tip:
        raw.pop("ref_sha", None)
        return {"from": old, "to": ""}
    if tip == old:
        return None
    raw["ref_sha"] = tip
    raw["prompt"] = (str(raw.get("prompt") or "").rstrip() + f"\n\n[Hub note: this task was re-queued after its web order expired. "
                     f"The branch {ref} moved from {old[:10]} to {tip[:10]} meanwhile; work from the current tip.]")
    return {"from": old, "to": tip}


def sweep_expired(root: Path, requeue) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    expired = []
    ttl = int(policy(root)["expire_after_s"])
    for rec in list_orders(root, "DELIVERED"):
        try:
            stamp = rec.get("last_seen_utc") or rec.get("delivered_utc")
            if not stamp or (now - datetime.fromisoformat(stamp)).total_seconds() < ttl:
                continue
            path = _path(root, rec["order_id"])
            rec["status"] = "EXPIRED"
            rec["expired_utc"] = utc()
            raw = dict(rec.get("original_task") or {})
            if not str(raw.get("prompt") or "").strip():
                rec["requeue_skipped"] = "no original_task (order was created directly)"
                _write(path, rec)
                expired.append(rec)
                continue
            raw.pop("owner_approved", None)
            orig_agent, orig_model = str(raw.get("agent") or ""), str(raw.get("model") or "")
            # The branch moves while an order waits. The preflight pins ref_sha, so an unchanged pin refuses every requeue after the branch advanced
            # (2026-11-24: 4 of 5 PROJECTD orders lost). Re-pin to the current tip and say so in the prompt; the work stays on the same branch.
            moved = _repin_ref(raw)
            raw.update(ticket=rec["ticket"], role=rec["role"], web_order_requeue_of=rec["order_id"], defer_ok=False, prefer_queue=True,
                       _hub_coding_child=True)
            # First keep the caller's own choice of agent and model (an empty model made a review fail REVIEW_MODEL_TOO_WEAK: an unknown
            # model cannot establish review strength); if the hub refuses that, let the router pick.
            attempts = [(orig_agent, orig_model)] if orig_agent and orig_model else []
            attempts.append(("auto", ""))
            errors = []
            jid = None
            for agent_, model_ in attempts:
                try:
                    jid = requeue({**raw, "agent": agent_, "model": model_})
                    break
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{agent_}/{model_ or '-'}: {type(exc).__name__}: {str(exc)[:240]}")
            if jid is None:
                # The order is expired either way. Before 2026-11-24 a refused requeue (ecology preflight ref_sha mismatch) left it DELIVERED and the
                # supervisor retried all of them every 30 s forever, 3-4 s of validate each, in the dispatch thread (a queued job never started).
                rec["requeue_skipped"] = " | ".join(errors)[:600]
                _write(path, rec)
                expired.append(rec)
                continue
            if moved:
                rec["requeue_repinned"] = moved
            if errors:
                rec["requeue_first_attempt_refused"] = errors[0]
            rec["requeued_job_id"] = jid
            _write(path, rec)
            try:
                spec_path = Path(root) / "jobs" / jid / "spec.json"
                spec = _read(spec_path); spec["expired_web_order_id"] = rec["order_id"]; _write(spec_path, spec)
            except WebOrderError:
                pass
            expired.append(rec)
        except Exception:
            # A malformed record or failed fallback must not prevent other orders
            # from expiring, nor escape into the supervisor scheduling loop.
            continue
    return expired


def stats(root: Path, by: str = "setting") -> list[dict[str, Any]]:
    if by not in ("setting", "role", "size_bucket"):
        raise WebOrderError("stats --by must be setting | role | size_bucket")
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in list_orders(root):
        chars = len(rec.get("instructions") or "")
        bucket = "S" if chars < 2000 else "M" if chars < 8000 else "L" if chars < 30000 else "XL"
        key = str(rec.get("chat_model_setting") or "(unknown)") if by == "setting" else str(rec.get("role")) if by == "role" else bucket
        groups.setdefault(key, []).append(rec)
    rows = []
    for key, rs in sorted(groups.items()):
        walls, tools = [], []
        for r in rs:
            a, b = r.get("started_at") or r.get("delivered_utc"), r.get("ended_at") or (r.get("receipt") or {}).get("submitted_utc")
            if a and b:
                with contextlib.suppress(ValueError): walls.append((datetime.fromisoformat(b)-datetime.fromisoformat(a)).total_seconds())
            if r.get("tool_calls_total") is not None: tools.append(int(r.get("tool_calls_total") or 0))
        def rating(r: dict[str, Any]) -> str | None:
            jid = r.get("completion_job_id")
            if not jid: return None
            try: return _read(Path(root) / "jobs" / jid / "rating.json").get("verdict")
            except WebOrderError: return None
        successful = [int(r.get("tool_calls_total") or 0) for r in rs
                      if r.get("status") == "VERIFIED" or rating(r) == "accepted"]
        rows.append({"group": key, "count": len(rs),
                     "verified": sum(r.get("status") == "VERIFIED" or rating(r) == "accepted" for r in rs),
                     "rejected": sum(r.get("status") == "REJECTED" or rating(r) in ("rework", "rejected") for r in rs),
                     "expired": sum(bool(r.get("expired_utc")) for r in rs), "late": sum(bool(r.get("late")) for r in rs),
                     "median_wall_s": statistics.median(walls) if walls else None,
                     "median_tool_calls": statistics.median(tools) if tools else None,
                     "max_tool_calls_success": max(successful) if successful else None})
    return rows


def ingest(root: Path, order_id: str, result_path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(Path(result_path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WebOrderError(f"cannot read RESULT.json: {exc}") from exc
    if not isinstance(raw, dict):
        raise WebOrderError("RESULT.json must contain an object")
    return submit(root, order_id, raw.get("branch", ""), raw.get("drive_url", ""),
                  raw.get("summary", ""), raw.get("claimed_tests") or [], caller="CHATGPT_DRIVE_INGEST")


def list_orders(root: Path, status: str | None = None) -> list[dict[str, Any]]:
    if status and status not in STATUSES:
        raise WebOrderError("invalid status")
    rows = []
    if store(root).exists():
        for path in sorted(store(root).glob("WO-*.json")):
            try:
                rec = _read(path)
            except WebOrderError:
                continue
            if status is None or rec.get("status") == status:
                rows.append(rec)
    return rows


def next_ready(root: Path) -> dict[str, Any] | None:
    rows = list_orders(root, "READY")
    rows.sort(key=lambda x: (x.get("created_utc") or "", x.get("order_id") or ""))
    return rows[0] if rows else None


def _run(argv: list[str], cwd: Path, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)


def verify(root: Path, order_id: str) -> dict[str, Any]:
    path = _path(root, order_id)
    rec = _read(path)
    if rec.get("status") != "SUBMITTED":
        raise WebOrderError("verify requires SUBMITTED")
    fmt = rec.get("result_format")
    submitted = rec.get("submitted") or {}
    report_dir = store(root) / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"{order_id}.json"
    if fmt == "doc":
        url = submitted.get("drive_url")
        if url:
            result = {"verdict": "NEEDS_HUMAN", "report_ref": str(report_path), "drive_url": url,
                      "note": "Drive link is present; document content requires human or connector verification."}
        else:
            result = {"verdict": "REJECTED", "report_ref": str(report_path), "drive_url": None,
                      "note": "Document result has no Drive link."}
            rec["status"] = "REJECTED"
        rec["verification"] = result
        _write(report_path, result)
        _write(path, rec)
        _sync_completion(root, rec)
        return rec
    if fmt == "json":
        result = {"verdict": "NEEDS_HUMAN", "report_ref": str(report_path),
                  "note": "JSON semantic acceptance is human-owned."}
        rec["verification"] = result
        _write(report_path, result)
        _write(path, rec)
        _sync_completion(root, rec)
        return rec

    repo = Path(str(rec.get("repo") or ""))
    branch = str(submitted.get("branch") or "")
    worktree = store(root) / "worktrees" / order_id
    commands: list[dict[str, Any]] = []
    verdict = "REJECTED"
    note = ""
    try:
        if not repo.is_dir():
            raise WebOrderError("order repo is missing")
        fetch = _run(["git", "fetch", "origin", branch], repo, 120)
        commands.append({"argv": ["git", "fetch", "origin", branch], "exit_code": fetch.returncode,
                         "stdout": fetch.stdout[-4000:], "stderr": fetch.stderr[-4000:]})
        if fetch.returncode:
            raise WebOrderError("branch fetch failed")
        if worktree.exists():
            stale = _run(["git", "worktree", "remove", "--force", str(worktree)], repo, 120)
            commands.append({"argv": ["git", "worktree", "remove", "--force", str(worktree)],
                             "exit_code": stale.returncode, "stdout": stale.stdout[-2000:], "stderr": stale.stderr[-2000:]})
            if stale.returncode or worktree.exists():
                raise WebOrderError("stale isolated worktree could not be removed")
        worktree.parent.mkdir(parents=True, exist_ok=True)
        add = _run(["git", "worktree", "add", "--detach", str(worktree), "FETCH_HEAD"], repo, 120)
        commands.append({"argv": ["git", "worktree", "add", "--detach", str(worktree), "FETCH_HEAD"],
                         "exit_code": add.returncode, "stdout": add.stdout[-4000:], "stderr": add.stderr[-4000:]})
        if add.returncode:
            raise WebOrderError("isolated worktree creation failed")
        test_cmd = rec.get("test_cmd")
        if test_cmd:
            argv = [str(x) for x in test_cmd] if isinstance(test_cmd, list) else ["powershell", "-NoProfile", "-Command", str(test_cmd)]
            test = _run(argv, worktree, 600)
            commands.append({"argv": argv, "exit_code": test.returncode,
                             "stdout": test.stdout[-12000:], "stderr": test.stderr[-12000:]})
            if test.returncode:
                raise WebOrderError("test command failed")
        verdict = "VERIFIED"
        note = "Fetched submitted branch into an isolated worktree; declared test command passed." if test_cmd else \
               "Fetched submitted branch into an isolated worktree; no test_cmd was declared."
    except (OSError, subprocess.TimeoutExpired, WebOrderError) as exc:
        note = f"{type(exc).__name__}: {exc}"
    finally:
        if worktree.exists() and repo.is_dir():
            remove = _run(["git", "worktree", "remove", "--force", str(worktree)], repo, 120)
            commands.append({"argv": ["git", "worktree", "remove", "--force", str(worktree)],
                             "exit_code": remove.returncode, "stdout": remove.stdout[-2000:], "stderr": remove.stderr[-2000:]})
    result = {"verdict": verdict, "report_ref": str(report_path), "note": note, "commands": commands,
              "claimed_tests": submitted.get("claimed_tests") or [], "verified_utc": utc()}
    rec["status"] = verdict
    rec["verification"] = result
    _write(report_path, result)
    _write(path, rec)
    _sync_completion(root, rec)
    return rec


def summary_rows(root: Path, limit: int = 12) -> list[dict[str, Any]]:
    rows = list_orders(root)
    rows.sort(key=lambda x: x.get("created_utc") or "", reverse=True)
    return [{k: rec.get(k) for k in ("order_id", "ticket", "title", "role", "result_format", "status", "created_utc")}
            for rec in rows[:limit]]
