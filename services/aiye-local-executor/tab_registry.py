"""Hub route "Open chats": which chat tabs are open right now, on which machine, browser and window.

Plan: D:\\projects\\projecth\\docs\\HUB_TAB_REGISTRY_PLAN_20261126.md (R2). Source of truth is the HYDRA extension: each
browser profile posts its chat-tab metadata to the machine's loopback HYDRA bridge (127.0.0.1:8792); this module reads
that bridge with the bridge's hub token (%LOCALAPPDATA%\\HYDRA\\daily-focus\\hub-read.token), keeps the last snapshot
per host under <root>/tab-registry/<host>.json and merges hosts into one list keyed by chat address.

Address of a chat = "<provider>:<conversationId>" (stable). A tab where it is open = presence (host, browser profile,
window, tabId); one chat can have several presences. Only metadata: title, project id, origin+path. No chat text.
Read-only: it never opens, focuses or writes to a tab. Other hosts (R3) are not read yet.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import send_ops
import browser_chat_refs as browser_refs
import browser_attachments

BRIDGE_URL = os.environ.get("HYDRA_TABS_URL", "http://127.0.0.1:8792/daily-focus/v1/tabs")
TOKEN_FILE = Path(os.environ.get("HYDRA_TABS_TOKEN_FILE") or
                  Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "HYDRA" / "daily-focus" / "hub-read.token")
SCHEMA = "hydra.tab_registry.snapshot.v1"
STALE_S = 10 * 60          # a profile not heard from for 10 min is shown as stale
DROP_S = 24 * 3600         # and dropped after a day
TIMEOUT_S = 3.0
HOST_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")
ADDRESS_RE = re.compile(r"^(?:chatgpt|gemini|claude):[0-9a-f-]+$")
LIMITATIONS = [
    "Browser last access is not the last message or agent action.",
    "Titles and URLs do not establish what a chat is about.",
    "Only supported browser chat tabs reported by HYDRA; closed chats are not listed. Gemini browser access is separate from Gemini CLI.",
    "Only this machine (AORUS) is read; other machines are not connected yet.",
]


def _dir(root: Path) -> Path:
    return Path(root) / "tab-registry"


def _host_name(raw: Any) -> str:
    h = str(raw or "").strip().lower()
    return h if HOST_RE.match(h) else "local"


def fetch_local(url: str = BRIDGE_URL, token_file: Path = TOKEN_FILE, timeout: float = TIMEOUT_S) -> dict[str, Any]:
    """GET the local bridge snapshot. Returns {"ok": True, ...snapshot} or {"ok": False, "error": CODE}."""
    try:
        token = Path(token_file).read_text(encoding="utf-8").strip()
    except OSError:
        return {"ok": False, "error": "HUB_TOKEN_MISSING"}
    req = urllib.request.Request(url, headers={"X-Hydra-Hub-Token": token, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"BRIDGE_HTTP_{e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"ok": False, "error": "BRIDGE_UNREACHABLE"}
    except ValueError:
        return {"ok": False, "error": "BRIDGE_BAD_JSON"}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("clients"), list):
        return {"ok": False, "error": "BRIDGE_BAD_SCHEMA"}
    return {**data, "ok": True}


def _save(root: Path, host: str, snap: dict[str, Any], fetched_at: float) -> None:
    d = _dir(root)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"{host}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps({"fetched_at": fetched_at, "snapshot": snap}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, d / f"{host}.json")


def _load_all(root: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    d = _dir(root)
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and isinstance(rec.get("snapshot"), dict):
            out[p.stem] = rec
    return out


def refresh(root: Path, fetch=fetch_local, now_s: float | None = None) -> dict[str, Any]:
    """Read the local bridge now and store it. Returns the host status line."""
    t = time.time() if now_s is None else now_s
    snap = fetch()
    if not snap.get("ok"):
        return {"host": "local", "ok": False, "error": snap.get("error"), "fetched_at": t}
    host = _host_name(snap.get("host"))
    _save(root, host, snap, t)
    return {"host": host, "ok": True, "fetched_at": t}


def merge(stored: dict[str, dict[str, Any]], now_s: float) -> dict[str, Any]:
    """Merge stored host snapshots into chats keyed by address, each with its presences."""
    chats: dict[str, dict[str, Any]] = {}
    unaddressed: list[dict[str, Any]] = []
    for host, rec in stored.items():
        snap = rec["snapshot"]
        bridge_now = snap.get("serverNow") or 0
        fetched_at = rec.get("fetched_at") or now_s
        for c in snap.get("clients") or []:
            received = c.get("receivedAt") or 0
            # age on the bridge's clock when fetched, plus time since the fetch
            age = max(0.0, (bridge_now - received) / 1000.0) + max(0.0, now_s - fetched_at)
            if age > DROP_S:
                continue
            for w in c.get("windows") or []:
                for t in w.get("tabs") or []:
                    p = {"host": host, "browser": c.get("browser"), "client_id": c.get("clientId"),
                         "window_key": w.get("key"), "window_name": w.get("name") or "",
                         "window_unnamed": bool(w.get("unnamed")), "window_focused": bool(w.get("focused")),
                         "tab_id": t.get("tabId"), "line_index": t.get("lineIndex"),
                         "active": bool(t.get("active")), "discarded": bool(t.get("discarded")),
                         "browser_last_accessed_at": t.get("browserLastAccessedAt"),
                         "observed_age_s": round(age), "stale": age > STALE_S}
                    conv = t.get("conversationId")
                    if not conv:
                        unaddressed.append({**p, "title": t.get("title") or "", "url": t.get("url")})
                        continue
                    addr = f"{t.get('provider') or 'chatgpt'}:{conv}"
                    chat = chats.setdefault(addr, {"address": addr, "provider": t.get("provider") or "chatgpt",
                                                   "conversation_id": conv, "title": t.get("title") or "",
                                                   "native_project_id": t.get("nativeProjectId"),
                                                   "url": t.get("url"), "presences": []})
                    chat["presences"].append(p)
    for chat in chats.values():
        chat["presences"].sort(key=lambda p: (p["stale"], -(p["browser_last_accessed_at"] or 0)))
        chat["stale"] = all(p["stale"] for p in chat["presences"])
        chat["last_accessed_at"] = max((p["browser_last_accessed_at"] or 0) for p in chat["presences"]) or None
    rows = sorted(chats.values(), key=lambda c: (c["stale"], -(c["last_accessed_at"] or 0)))
    return {"chats": rows, "unaddressed": unaddressed}


def _matches(chat: dict[str, Any], q: str, window: str, project: str, host: str) -> bool:
    if host and not any(p["host"] == host.lower() for p in chat["presences"]):
        return False
    if window:
        w = window.lower()
        if not any(w in (p["window_name"] or "").lower() or w == (p["window_key"] or "").lower()
                   for p in chat["presences"]):
            return False
    if project and project != (chat.get("native_project_id") or "") and \
            not any(project.lower() in (p["window_name"] or "").lower() for p in chat["presences"]):
        return False
    if q:
        words = q.lower().split()
        hay = " ".join([chat["title"], chat.get("native_project_id") or "", chat["conversation_id"]] +
                       [p["window_name"] for p in chat["presences"]]).lower()
        if not all(word in hay for word in words):
            return False
    return True


def list_tabs(root: Path, q: str = "", window: str = "", project: str = "", host: str = "",
              include_stale: bool = True, limit: int = 100, refresh_now: bool = True,
              fetch=fetch_local, now_s: float | None = None) -> dict[str, Any]:
    now_s = time.time() if now_s is None else now_s
    status = [refresh(root, fetch, now_s)] if refresh_now else []
    stored = _load_all(Path(root))
    merged = merge(stored, now_s)
    rows = [c for c in merged["chats"] if _matches(c, q, window, project, host) and (include_stale or not c["stale"])]
    limit = max(1, min(int(limit), 500))
    windows: dict[tuple, dict[str, Any]] = {}
    for c in merged["chats"]:
        for p in c["presences"]:
            k = (p["host"], p["client_id"], p["window_key"])
            w = windows.setdefault(k, {"host": p["host"], "browser": p["browser"], "window_key": p["window_key"],
                                       "window_name": p["window_name"], "unnamed": p["window_unnamed"], "chats": 0})
            w["chats"] += 1
    out = {"ok": True, "refresh": status, "hosts": sorted(stored),
           "counts": {"chats": len(merged["chats"]), "matched": len(rows), "returned": min(len(rows), limit),
                      "windows": len(windows), "unaddressed_tabs": len(merged["unaddressed"])},
           "windows": sorted(windows.values(), key=lambda w: (w["unnamed"], w["window_name"].lower())),
           "chats": rows[:limit], "limitations": LIMITATIONS}
    if q:
        words = q.lower().split()
        # tabs with no conversation id (a new/empty chat, a Gemini or Antigravity page) have no address, but they ARE open: show them
        out["unaddressed_matches"] = [{"title": u.get("title"), "url": u.get("url"), "host": u["host"], "browser": u["browser"],
                                       "tab_id": u["tab_id"], "stale": u["stale"]}
                                      for u in merged["unaddressed"]
                                      if all(w in f"{u.get('title') or ''} {u.get('url') or ''}".lower() for w in words)][:20]
        if not rows and not out["unaddressed_matches"]:
            providers = sorted({c["provider"] for c in merged["chats"]})
            out["not_found"] = {
                "status": "NOT_OPEN_OR_NOT_REPORTED",
                "providers_reported": providers,
                "answer_now": f"No open tab matches '{q}'. This is a final answer for this moment, not a timeout: do NOT schedule hourly polling.",
                "how": ["Ask the owner for the tab link (https://gemini.google.com/app/<id> or https://chatgpt.com/c/<id>) or open the tab; "
                        "it appears here within ~30 s.",
                        "Send and get the answer without waiting yourself: executor_chat_send(chat=<link>, text=..., op_key=<stable key>) "
                        "(returns within seconds with delivery_id), then executor_chat_read(chat=<link>) later or executor_uzda_result(delivery_id); "
                        "ask the target to answer in ITS tab; if you call from a ChatGPT chat the hub WAITS for that answer itself and writes it back "
                        "into your chat (reply_wait in the send result), so end the turn instead of scheduling hourly checks.",
                        "executor_chat_search searches ARCHIVED chats, not open tabs."]}
        if "gemini" not in {c["provider"] for c in merged["chats"]}:
            out["limitations"] = out["limitations"] + [
                "No Gemini tab (gemini.google.com/app/<id>) is reported by any browser profile right now. Antigravity is a desktop IDE/CLI, "
                "not a browser tab: HYDRA cannot see it; reach it as a hub agent (agy), not through tabs."]
    return out


def get_tab(root: Path, address: str, refresh_now: bool = True, fetch=fetch_local,
            now_s: float | None = None) -> dict[str, Any]:
    if not isinstance(address, str) or not ADDRESS_RE.fullmatch(address.strip().lower()) or not browser_refs.target(address):
        return {"ok": False, "error": "address must be '<provider>:<conversationId>', e.g. chatgpt:6aee4f50-95b8-83ea-b94d-95aae3b13457"}
    address = address.strip().lower()
    now_s = time.time() if now_s is None else now_s
    status = [refresh(root, fetch, now_s)] if refresh_now else []
    merged = merge(_load_all(Path(root)), now_s)
    for c in merged["chats"]:
        if c["address"] == address:
            return {"ok": True, "refresh": status, "open": True, "chat": c, "limitations": LIMITATIONS}
    return {"ok": True, "refresh": status, "open": False, "address": address,
            "note": "not open in any reported browser profile (or the profile has not reported)"}


# ---- R5: send a READY web order to one open chat -------------------------------------------------------------
# The hub never sends free text: the browser inserts the fixed line "Возьми ордер <id> из хаба ..." into the composer
# of that chat (empty composer only, limiter, duplicate guard, daily cap) and the OWNER presses Send. The chat then
# pulls the order with executor_web_order_get and returns the result with executor_web_order_submit as usual.

def _bridge_call(method: str, url: str, body: dict[str, Any] | None = None, token_file: Path = TOKEN_FILE,
                 timeout: float = TIMEOUT_S) -> dict[str, Any]:
    try:
        token = Path(token_file).read_text(encoding="utf-8").strip()
    except OSError:
        return {"ok": False, "error": "HUB_TOKEN_MISSING"}
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"X-Hydra-Hub-Token": token, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            return {"ok": False, "error": f"BRIDGE_HTTP_{e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"ok": False, "error": "BRIDGE_UNREACHABLE"}
    except ValueError:
        return {"ok": False, "error": "BRIDGE_BAD_JSON"}


DELIVER_URL = BRIDGE_URL.rstrip("/") + "/deliver"
DELIVERY_ID_RE = re.compile(r"^dl_[0-9a-f]{24}$")


def _pick_presence(chat: dict[str, Any], local_host: str) -> tuple[dict[str, Any] | None, str]:
    here = [p for p in chat["presences"] if p["host"] == local_host]
    if not here:
        return None, "the chat is open only on another machine; other machines are not connected yet"
    fresh = [p for p in here if not p["stale"]]
    if not fresh:
        return None, "the browser that has this chat open has not reported for over 10 minutes"
    live = [p for p in fresh if not p["discarded"]]
    if not live:
        return None, "the tab is unloaded by the browser (discarded); open it once and send again"
    live.sort(key=lambda p: (not p["active"], -(p["browser_last_accessed_at"] or 0)))
    return live[0], ""


def send_order(root: Path, order_id: str, address: str, fetch=fetch_local, call=_bridge_call,
               now_s: float | None = None, wait_s: float = 50, sleep=None) -> dict[str, Any]:
    import web_order
    try:
        rec = web_order.get(Path(root), order_id, deliver=False)
    except Exception as exc:  # noqa: BLE001 - unknown id, bad format
        return {"ok": False, "error": f"order: {exc}"}
    if rec.get("status") != "READY":
        return {"ok": False, "error": f"order {order_id} is {rec.get('status')}; only READY orders can be sent"}
    # Owner 2026-11-26: no confirmation. The order line is SENT into the chat (same sender as «Узда»).
    line = (f"Возьми ордер {rec['order_id']} из хаба (hub_call -> executor_web_order_get), выполни по CALLER_PROTOCOL, "
            "результат сдай через executor_web_order_submit.")
    r = chat_send(root, address, line, fetch=fetch, call=call, now_s=now_s, wait_s=wait_s, sleep=sleep)
    return {**r, "order_id": rec["order_id"]}


def send_status(delivery_id: str, call=_bridge_call) -> dict[str, Any]:
    if not isinstance(delivery_id, str) or not DELIVERY_ID_RE.match(delivery_id):
        return {"ok": False, "error": "delivery_id must look like dl_<24 hex>"}
    out = call("GET", DELIVER_URL + "?id=" + delivery_id)
    if not out.get("ok"):
        return {"ok": False, "error": out.get("error")}
    d = out["delivery"]
    meaning = {"PENDING": "waiting for the browser to pick it up",
               "DELIVERED": "order line is in the chat's composer; Send is up to the owner",
               "FAILED": "not inserted, see outcome/message",
               "EXPIRED": "the browser did not pick it up within 10 min"}.get(d.get("status"), "")
    return {"ok": True, "delivery_id": d.get("deliveryId"), "status": d.get("status"), "outcome": d.get("outcome"),
            "message": d.get("message"), "order_id": d.get("orderId"), "conversation_id": d.get("conversationId"),
            "meaning": meaning}


# ---- U1/U2: read a chat by its link, run HYDRA «Узда» from the hub ----------------------------------------------
# The command rides the same bridge queue to the browser profile that has the chats open; the result comes back
# in the delivery's ack. «Узда» itself sends (HydraChatActions.startText, real Send) under its own gates:
# a429, owner-source lock, turn limit (default 6, max 200), anti-loop, STOP. Nothing here bypasses those.

URL_ID_RE = re.compile(r"/c/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.I)
WAIT_DEFAULT_S = 18   # owner 2026-12-19: executor_chat_read упирался в 30+ с и рвал ChatGPT турн как You stopped (bug-01MA7AVX5QZX2Y3RWJ37P4MGPV). Держу под tool_use timeout: клиент успевает получить ответ или PENDING-статус с deliveryId.
WAIT_MAX_S = 110      # верхняя граница когда вызывающий ЯВНО просит дольше (например executor_chat_send долгий, не из ChatGPT-chat_read)


def parse_chat(ref: str) -> str | None:
    """ChatGPT legacy UUID or a provider-qualified browser identity (never a CLI)."""
    return browser_refs.legacy_key(ref)


def _sessions_file(root: Path) -> Path:
    return _dir(root) / "uzda-sessions.json"


BRIDGE_TASK = "HYDRA-Intent-Bridge-8792"
_BRIDGE_WHY = {
    "BRIDGE_UNREACHABLE": "the HYDRA bridge on 127.0.0.1:8792 is not running, so nothing was sent and nothing can be handed to another chat. "
                          f"Start the Windows scheduled task {BRIDGE_TASK} (Task Scheduler) or run: node tools/intent-bridge.cjs in D:/projects/projecth. "
                          "Then repeat the command: it never reached the browser, so a repeat cannot duplicate it.",
    "HUB_TOKEN_MISSING": "the hub's read token for the HYDRA bridge is missing (%LOCALAPPDATA%/HYDRA/daily-focus/hub-read.token); open HYDRA once so the bridge creates it.",
}


def bridge_why(code: Any) -> str:
    """The error code of a bridge call in words: what is wrong and what to do (the chat and the owner read this, not the bare code)."""
    c = str(code or "")
    return f"{c} - {_BRIDGE_WHY[c]}" if c in _BRIDGE_WHY else c


def _profile_for(root: Path, conv_ids: list[str], fetch, now_s) -> tuple[dict[str, Any] | None, str]:
    """The one fresh browser profile on this machine that has ALL these chats open (loaded)."""
    res = list_tabs(root, include_stale=False, limit=500, refresh_now=True, fetch=fetch, now_s=now_s)
    local = next((s["host"] for s in res["refresh"] if s.get("ok")), None)
    if not local:
        return None, f"local HYDRA bridge not readable: {bridge_why((res['refresh'] or [{}])[0].get('error'))}"
    by_chat = {c["address"]: c for c in res["chats"]}
    common: set[str] | None = None
    for cid in conv_ids:
        chat = by_chat.get(browser_refs.address(cid))
        if not chat:
            return None, f"chat {cid} is not open in any browser that reported in the last 10 minutes"
        here = {p["client_id"] for p in chat["presences"] if p["host"] == local and not p["discarded"] and not p["stale"]}
        if not here:
            return None, f"chat {cid} is open only in an unloaded (discarded) tab or on another machine"
        common = here if common is None else common & here
    if not common:
        return None, "the chats are open in different browser profiles; «Узда» needs them in one browser profile"
    if len(common) != 1:
        return None, "AMBIGUOUS_BROWSER_PROFILE: the chat is open in multiple fresh profiles; keep one target profile open"
    cid = sorted(common)[0]
    return {"client_id": cid, "host": local}, ""


def _await(delivery_id: str, call, wait_s: float, sleep=None) -> dict[str, Any]:
    import time as _t
    sleep = sleep or _t.sleep
    deadline = _t.monotonic() + max(0.0, min(float(wait_s), WAIT_MAX_S))
    while True:
        st = call("GET", DELIVER_URL + "?id=" + delivery_id)
        d = st.get("delivery") if st.get("ok") else None
        if d and d.get("status") != "PENDING":
            return {"ok": d.get("status") == "DONE", "status": d.get("status"), "outcome": d.get("outcome"),
                    "message": d.get("message"), "result": d.get("result"), "delivery_id": delivery_id,
                    "handed_at": d.get("handedAt")}
        if _t.monotonic() >= deadline:
            if d and d.get("handedAt"):
                return {"ok": False, "status": "PENDING", "delivery_id": delivery_id,
                        "handed_at": d["handedAt"],
                        "note": "Browser received the command. Await the result without resending."}
            return {"ok": False, "status": "PENDING", "delivery_id": delivery_id,
                    "note": "browser pickup has not been confirmed; "
                            "ask again with executor_uzda_result(delivery_id)"}
        sleep(1.0)


def _uzda_enqueue(client_id: str, op: str, args: dict[str, Any], call) -> dict[str, Any]:
    """Put ONE command into the browser queue. The answer (the delivery id) comes back here, before the wait."""
    return call("POST", DELIVER_URL, {"clientId": client_id, "kind": "uzda", "op": op, "args": args})


def _uzda(root: Path, client_id: str, op: str, args: dict[str, Any], call, wait_s: float, sleep=None) -> dict[str, Any]:
    q = _uzda_enqueue(client_id, op, args, call)
    if not q.get("ok"):
        return {"ok": False, "error": f"bridge refused: {bridge_why(q.get('error'))}"}
    return _await(q["deliveryId"], call, wait_s, sleep)


def chat_read(root: Path, chat: str, turns: int = 10, wait_s: float = WAIT_DEFAULT_S, fetch=fetch_local,
              call=_bridge_call, now_s: float | None = None, sleep=None, archive="default") -> dict[str, Any]:
    """Read a chat by its link. Open in a browser here -> its page through HYDRA; otherwise the Nisaba archive.
    Neither needs the read chat's «Автопилот» or the hub-intake switch (owner 2026-11-27). archive=None: tab only."""
    if archive == "default":
        archive = archive_read
    cid = parse_chat(chat)
    if not cid:
        return {"ok": False, "error": "give the chat as its link https://chatgpt.com/c/<id> (or chatgpt:<id>)"}
    address = browser_refs.address(cid)
    if browser_refs.target(cid)[0] != "chatgpt":
        archive = None  # Nisaba archives ChatGPT; never reinterpret another provider's ID there.
    # 1) the chat is open in a browser here: read its page through HYDRA (live, no provider traffic, no switch needed).
    prof, why = _profile_for(root, [cid], fetch, now_s)
    if prof:
        r = _uzda(root, prof["client_id"], "read", {**browser_refs.wire(cid), "turns": max(1, min(int(turns), 40))},
                  call, wait_s, sleep)
        res = r.get("result") or {}
        if r.get("status") == "DONE" and res.get("ok"):
            if browser_refs.target(cid)[0] == "gemini":
                import gemini_tabs_usage      # display-only token estimate for the panel
                gemini_tabs_usage.record_reply(root, address, res.get("turns") or [], res.get("busy"))
            return {"ok": True, "chat": address, "source": "tab", "title": res.get("title"), "busy": res.get("busy"),
                    "total_turns": res.get("totalTurns"), "turns": res.get("turns"),
                    "note": "Read from the open tab's page; 'busy' = the chat is still answering, its last turn may be partial."}
        if r.get("status") == "PENDING" or not archive:
            return {**r, "error": r.get("message") or r.get("outcome") or r.get("note")}
        why = r.get("message") or r.get("outcome") or "the tab could not be read"
    elif not archive:
        return {"ok": False, "error": why}
    # 2) not open (or the tab read failed): the Nisaba archive copy, refreshed for just this chat when older than 5 min.
    a = archive(cid, turns)
    if a.get("ok"):
        return {"ok": True, "chat": f"chatgpt:{cid}", "source": "archive", "title": a.get("title"),
                "total_turns": a.get("total_turns"), "turns": a.get("turns"), "age_seconds": a.get("age_seconds"),
                "refreshed": a.get("refreshed"), "tab_note": why, "note": a.get("note")}
    return {"ok": False, "error": f"{why}; archive: {a.get('error')}", "archive": a}


HYDRA_ROOT = Path(os.environ.get("HYDRA_ROOT", r"D:\projects\projecth"))
# nisaba_vault_run.py imports curl_cffi, installed only in the canonical Nisaba Python.
# The hub's own sys.executable (a venv) may lack it, so pin the child Python here.
NISABA_PYTHON = Path(os.environ.get("NISABA_PYTHON")
                     or r"C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe")


def archive_read(cid: str, turns: int = 10, timeout_s: int = 900) -> dict[str, Any]:
    """Read a chat from the Nisaba archive via projecth/tools/chat_read_archive.py (targeted refresh when stale)."""
    import subprocess
    import sys
    script = HYDRA_ROOT / "tools" / "chat_read_archive.py"
    if not script.is_file():
        return {"ok": False, "error": f"ARCHIVE_READER_MISSING: {script}"}
    py = str(NISABA_PYTHON) if NISABA_PYTHON.is_file() else sys.executable
    try:
        p = subprocess.run([py, str(script), cid, "--turns", str(max(1, min(int(turns), 60)))],
                           capture_output=True, timeout=timeout_s + 30, creationflags=0x08000000 if os.name == "nt" else 0)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ARCHIVE_READ_TIMEOUT"}
    try:
        return json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": "ARCHIVE_READER_BAD_OUTPUT", "stderr": p.stderr.decode("utf-8", "replace")[-200:]}


MAX_SEND_TEXT = 60000
SLOT_RETRY_S = 20         # pause before the hub's one own retry after SEND_SLOT_WAIT
SEND_WAIT_S = 90          # pickup by the browser (~30 s sync) + the tab's own wait for the message to appear (<= 30 s)
# Delivery levels, lowest to highest. The caller learns the HIGHEST level that was actually observed.
#   HUB_ACCEPTED (hub took the command) < BROWSER_PICKED (the browser acked) < RUN_STARTED (a run exists, nothing typed yet)
#   < TEXT_INSERTED < SEND_READY (the app enabled Send) < SEND_ACTION_DONE (clicked) < SENT_CONFIRMED (the text is a NEW
#   user turn in that chat) < ANSWERED (a finished reply).  COMMAND_REFUSED = the tab refused before typing anything.
# `sent` is True only at SENT_CONFIRMED or above; False when nothing was sent; "UNKNOWN" when a click happened but the message was
# not seen. STARTED, DONE and a click are never proof of sending.
SEND_STAGES = ("HUB_ACCEPTED", "BROWSER_PICKED", "RUN_STARTED", "TEXT_INSERTED", "SEND_READY", "SEND_ACTION_DONE",
               "SENT_CONFIRMED", "ANSWERING", "ANSWERED")
_NOT_RETRYABLE = {"UNKNOWN"}


def _trace_dir(root: Path) -> Path:
    return Path(root) / "chat-send-trace"


def _hub_version() -> str:
    try:
        import subprocess
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=3)
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _trace(root: Path, rec: dict[str, Any]) -> None:
    """One compact JSON line per send attempt: ids, stage, reason, the tab's own event list. Never the text, a token or a cookie."""
    try:
        import hashlib
        d = _trace_dir(root)
        d.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z", "hub": _hub_version(), **rec}
        with (d / (time.strftime("%Y-%m-%d", time.gmtime()) + ".jsonl")).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - a trace must never break a send
        pass


def _bridge_deliveries_file() -> Path:
    """Where the HYDRA bridge keeps its own delivery queue (read-only; used for recovery only)."""
    return Path(TOKEN_FILE).parent / "tab-deliveries.v1.json"


def _recover_delivery_id(key: str) -> str | None:
    """Find our own command in the bridge's queue (read-only).

    Only used when the hub lost the answer between the queue and its own record: the command may already be in
    the browser queue, and a second command would be a second user turn."""
    try:
        data = json.loads(_bridge_deliveries_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    best: dict[str, Any] | None = None
    for d in data.get("deliveries") or []:
        if not isinstance(d, dict) or d.get("kind") != "uzda" or d.get("op") != "send":
            continue
        args = d.get("args") if isinstance(d.get("args"), dict) else {}
        if args.get("opKey") != key:
            continue
        if best is None or (d.get("createdAt") or 0) >= (best.get("createdAt") or 0):
            best = d
    return (best or {}).get("deliveryId")


def _delivery(call, delivery_id: str) -> tuple[dict[str, Any], str]:
    """The delivery's current state from the bridge, and why it is empty when it is."""
    out = call("GET", DELIVER_URL + "?id=" + delivery_id)
    if out.get("ok") and isinstance(out.get("delivery"), dict):
        return out["delivery"], ""
    return {}, str(out.get("error") or "DELIVERY_UNKNOWN")


def _turn_receipt_match(turn: dict[str, Any], delivery_id: str, run_id: str, turn_id: str) -> bool:
    """Direct extension correlation only; equal prose is deliberately not a receipt."""
    containers = [turn] + [turn.get(k) for k in ("receipt", "delivery", "metadata") if isinstance(turn.get(k), dict)]
    for item in containers:
        if delivery_id and delivery_id in {item.get("deliveryId"), item.get("delivery_id"), item.get("sendDeliveryId")}:
            return True
        if run_id and run_id in {item.get("runId"), item.get("run_id"), item.get("sendRunId")}:
            return True
        if turn_id and turn_id in {item.get("id"), item.get("turnId"), item.get("turn_id"), item.get("messageId")}:
            return True
    return False


def _capture_turn_baseline(root: Path, cid: str, client_id: str, tsha: str, call,
                           wait_s: float, sleep) -> dict[str, Any]:
    """Snapshot only a count before enqueue; no chat text is persisted in the operation receipt."""
    r = _uzda(root, client_id, "read", {**browser_refs.wire(cid), "turns": 5}, call, wait_s, sleep)
    res = r.get("result") or {}
    total = res.get("totalTurns")
    if r.get("status") == "DONE" and res.get("ok") and isinstance(total, int) and total >= 0:
        turns = [t for t in (res.get("turns") or []) if isinstance(t, dict)]
        matches = sum(1 for t in turns if t.get("role") == "user"
                      and send_ops.text_sha(str(t.get("text") or "")) == tsha)
        return {"captured": True, "total_turns": total, "matching_user_turns": matches}
    return {"captured": False, "reason": "TURN_BASELINE_UNAVAILABLE"}


def _observe_turn(root: Path, cid: str, tsha: str, fetch, call, wait_s: float, sleep,
                  baseline: dict[str, Any] | None = None, delivery_id: str = "", run_id: str = "",
                  turn_id: str = "") -> dict[str, Any]:
    """Confirm only a new turn after our baseline, or a turn explicitly correlated to this receipt."""
    prof, why = _profile_for(root, [cid], fetch, None)
    if not prof:
        return {"observed": False, "why": why}
    r = _uzda(root, prof["client_id"], "read", {**browser_refs.wire(cid), "turns": 5}, call, wait_s, sleep)
    res = r.get("result") or {}
    if r.get("status") != "DONE" or not res.get("ok"):
        return {"observed": False, "why": r.get("message") or r.get("outcome") or r.get("note") or "the chat could not be read"}
    turns = [t for t in (res.get("turns") or []) if isinstance(t, dict)]
    total = res.get("totalTurns")
    before = (baseline or {}).get("total_turns") if (baseline or {}).get("captured") else None
    matches = [turn for turn in turns if turn.get("role") == "user"
               and send_ops.text_sha(str(turn.get("text") or "")) == tsha]
    for turn in matches:
        correlated = _turn_receipt_match(turn, delivery_id, run_id, turn_id)
        if correlated:
            return {"observed": True, "turns_seen": len(turns), "role": "user",
                    "correlation": "receipt"}
    baseline_matches = (baseline or {}).get("matching_user_turns")
    new_match = (isinstance(before, int) and isinstance(total, int) and total > before
                 and isinstance(baseline_matches, int) and len(matches) > baseline_matches)
    if new_match:
        return {"observed": True, "turns_seen": len(turns), "role": "user",
                "correlation": "new_turn_after_baseline"}
    old_match = bool(matches)
    why = ("matching user text exists, but it predates this operation and has no matching receipt"
           if old_match else "the text is not among the new or receipt-correlated turns")
    return {"observed": False, "turns_seen": len(turns), "why": why}


def _op_summary(out: dict[str, Any]) -> dict[str, Any]:
    """What the record keeps of an answer: the level and the codes. Never the text."""
    return {k: out.get(k) for k in ("ok", "sent", "stage", "confirmed", "error", "queued", "expired",
                                    "duplicate_suppressed") if k in out}


def _send_reply(root: Path, r: dict[str, Any], common: dict[str, Any], log: dict[str, Any]) -> dict[str, Any]:
    """The delivery's answer in the caller's words: the real level, never 'sent' from STARTED/DONE."""
    res = r.get("result") or {}
    if r.get("status") == "PENDING":
        # The browser has not answered yet: it has not picked the command up, the chat is busy (answering, another run), or
        # the tab is still sending. Nothing is claimed. The command stays queued (up to 30 min); ask executor_uzda_result.
        _trace(root, {**log, "stage": "HUB_ACCEPTED", "sent": None, "error": "PENDING"})
        return {"ok": True, "queued": True, "sent": None, "stage": "HUB_ACCEPTED", **common,
                "note": "Not decided yet: waiting for the browser or for that chat to be free (up to 30 min). "
                        "Do not resend; check with executor_uzda_result(delivery_id)."}
    if r.get("status") == "EXPIRED":
        # EXPIRED proves no send only while the queue never handed the command to a browser. Once handed, timeout says
        # merely that the acknowledgement was lost; the browser may already have pressed Send.
        err = r.get("outcome") or "NOT_PICKED_UP"
        handed = bool(r.get("handed_at"))
        sent = "UNKNOWN" if handed else False
        stage = "BROWSER_PICKED" if handed else "DELIVERY_EXPIRED"
        _trace(root, {**log, "stage": stage, "sent": sent, "error": err})
        if handed:
            return {"ok": False, "sent": "UNKNOWN", "stage": stage, "error": err, "expired": True,
                    "retryable": False, **common,
                    "note": "The delivery expired after it was handed to the browser. That does not prove whether Send "
                            "happened; correlate a new user turn or receipt before any new send."}
        return {"ok": False, "sent": False, "stage": "DELIVERY_EXPIRED", "error": err, "expired": True,
                "retryable": True, **common,
                "note": "The browser did not pick the command up in time (the queue's own TTL): nothing was sent. "
                        "The delivery id and this outcome are kept."}
    if r.get("status") == "DONE" and res.get("ok"):
        sent = res.get("sent")
        stage = res.get("stage") or "RUN_STARTED"
        if res.get("status") == "LEFT_IN_COMPOSER":
            # «Х» on that chat's HYDRA capsule is red (owner 2026-12-26): a hub result waits in the input box for the owner's Send.
            _trace(root, {**log, "stage": stage, "sent": False, "left_in_composer": True})
            return {"ok": True, "sent": False, "stage": stage, "confirmed": False, "left_in_composer": True, **common,
                    "note": "Delivered into the chat's input box and left there unsent: the owner switched «Х» to red. Do not resend."}
        if sent is True:
            _trace(root, {**log, "stage": stage, "sent": True})
            return {"ok": True, "sent": True, "stage": stage, "confirmed": True, **common,
                    "note": "Confirmed: the text appeared as a new user turn in that chat. Read the answer later with "
                            "executor_chat_read ('busy' means it is still answering)."}
        # An older HYDRA build answers DONE as soon as the run exists (sent:false) and never says more.
        _trace(root, {**log, "stage": stage, "sent": "UNKNOWN", "error": "LEGACY_EXTENSION_NO_CONFIRMATION"})
        return {"ok": True, "sent": "UNKNOWN", "stage": "RUN_STARTED", "confirmed": False, **common,
                "error": "LEGACY_EXTENSION_NO_CONFIRMATION",
                "note": "The browser started the send but this HYDRA build does not report whether it happened. "
                        "Verify with executor_chat_read; do not resend blindly."}
    err = res.get("error") or r.get("message") or r.get("outcome") or r.get("note") or "SEND_FAILED"
    sent = res.get("sent", False)
    stage = res.get("stage") or "BROWSER_PICKED"
    if err == "DUPLICATE_RECENT_SEND" and sent is True:        # idempotent repeat of a send that already landed
        _trace(root, {**log, "stage": stage, "sent": True, "error": err})
        return {"ok": True, "sent": True, "stage": stage, "confirmed": True, "duplicate_suppressed": True, **common}
    _trace(root, {**log, "stage": stage, "sent": sent, "error": err})
    out = {**{k: v for k, v in r.items() if k in ("status", "outcome", "message")}, "ok": False, "sent": sent, "stage": stage,
           "error": err, "retryable": sent not in _NOT_RETRYABLE and err not in ("DUPLICATE_RECENT_SEND", "OWNER_DRAFT_PRESENT"), **common}
    if err == "SEND_SLOT_WAIT" and sent is False:     # the owner is typing / another send holds the slot: nothing was typed, ask again later
        out.update(retryable=True, retry_after_s=60, resumable=True,
                   note="Not sent: the send slot is busy (the owner is typing in that chat or another send is running). Nothing was typed; "
                        "repeat the same call after retry_after_s. chat_follow wake-ups repeat it by themselves every 10 minutes.")
    elif sent in _NOT_RETRYABLE:
        out["note"] = "The send may have happened. Verify with executor_chat_read before sending again."
    return out


def _op_replay(root: Path, key: str, prev: dict[str, Any], base: dict[str, Any], fetch, call,
               wait_s: float, sleep, now: float) -> dict[str, Any]:
    """A repeat of a known operation: the SAME delivery, its current state, no new command.

    The same key with another chat or another text is a conflict: nothing is sent, the old operation keeps
    its delivery."""
    if prev.get("chat") != base["chat"] or prev.get("text_sha") != base["text_sha"]:
        _trace(root, {**base, "stage": "HUB_ACCEPTED", "sent": False, "error": "OP_KEY_CONFLICT", "op_key": key})
        return {"ok": False, "sent": False, "stage": "HUB_ACCEPTED", "error": "OP_KEY_CONFLICT",
                "op_key": key, "op_status": send_ops.STATUS_CONFLICT, "delivery_id": prev.get("delivery_id"),
                "conflict": {"chat": {"recorded": prev.get("chat"), "given": base["chat"]},
                             "text_sha": {"recorded": prev.get("text_sha"), "given": base["text_sha"]}},
                "note": "This op_key already names another operation (another chat or another text): nothing was sent. "
                        "Use a new op_key for a new operation; the old one keeps its delivery."}
    delivery_id = prev.get("delivery_id")
    if not delivery_id:
        delivery_id = _recover_delivery_id(key)
        if delivery_id:
            prev = send_ops.with_delivery(prev, delivery_id, prev.get("client_id") or "")
            send_ops.save(root, prev)
        else:
            _trace(root, {**base, "stage": "HUB_ACCEPTED", "sent": None, "error": "OP_DELIVERY_ID_UNKNOWN", "op_key": key})
            return {"ok": False, "sent": None, "stage": "HUB_ACCEPTED", "error": "OP_DELIVERY_ID_UNKNOWN",
                    "op_key": key, "op_status": send_ops.STATUS_REPLAY,
                    "note": "The command may already be in the browser queue, but its delivery id was never recorded: "
                            "nothing was sent now. Check the chat (executor_chat_read) before sending anything again."}
    d, why = _delivery(call, delivery_id)
    res = d.get("result") or {}
    log = {**base, "delivery_id": delivery_id, "client_id": prev.get("client_id"), "browser_status": d.get("status"),
           "wait_s": 0, "ext": res.get("trace") or [], "ext_build": res.get("build"), "replay": True, "op_key": key}
    if not d:
        # The bridge does not know this delivery any more (its queue keeps the last 200). The recorded outcome is kept.
        rec = prev.get("result") or {}
        err = rec.get("error") or "DELIVERY_UNKNOWN"
        _trace(root, {**log, "stage": rec.get("stage") or "HUB_ACCEPTED", "sent": rec.get("sent"), "error": err})
        out = {"ok": bool(rec.get("ok")), "sent": rec.get("sent", "UNKNOWN"), "stage": rec.get("stage") or "HUB_ACCEPTED",
               "confirmed": bool(rec.get("confirmed")), "error": err, "delivery_id": delivery_id, "run_id": None,
               "trace": [], "op_key": key, "op_status": send_ops.STATUS_REPLAY, "replay": True,
               "note": f"The browser queue does not know this delivery any more ({why}); the recorded outcome and the "
                       "delivery id are kept. Nothing was sent now."}
        send_ops.save(root, send_ops.with_result(prev, _op_summary(out)))
        return out
    r = {"ok": d.get("status") == "DONE", "status": d.get("status"), "outcome": d.get("outcome"),
         "message": d.get("message"), "result": res, "delivery_id": delivery_id,
         "handed_at": d.get("handedAt")}
    if r["status"] == "PENDING" and send_ops.expired(prev, now):
        # The queue's own TTL passed while the browser never took the command: the id and the outcome are kept.
        r["status"] = "EXPIRED"
        r["outcome"] = "NOT_PICKED_UP"
        r["message"] = d.get("message") or ""
    common = {"chat": base["chat"], "delivery_id": delivery_id, "run_id": res.get("runId"), "trace": res.get("trace") or []}
    out = _send_reply(root, r, common, log)
    out["op_key"] = key
    out["op_status"] = send_ops.STATUS_REPLAY
    out["replay"] = True
    if out.get("sent") == "UNKNOWN":
        # The outcome is unknown: before anything is sent again, compare the visible turn with the receipt.
        receipt_turn_id = str(res.get("userTurnId") or res.get("turnId") or res.get("messageId") or "")
        obs = _observe_turn(root, parse_chat(base["chat"]) or "", base["text_sha"], fetch, call, wait_s, sleep,
                            baseline=prev.get("turn_baseline"), delivery_id=delivery_id,
                            run_id=str(res.get("runId") or ""), turn_id=receipt_turn_id)
        out["observed"] = obs
        if obs.get("observed"):
            out.update({"ok": True, "sent": True, "confirmed": True, "stage": "SENT_CONFIRMED",
                        "note": "The text is visible in the chat as a user turn: the send did happen. Nothing was sent again."})
    if out.get("expired"):
        out["retryable"] = False
        out["note"] = (out.get("note", "") + " The operation is over: a new send needs a NEW op_key.").strip()
    suffix = "Replay of the same operation: the same delivery, nothing new was queued."
    out["note"] = (out.get("note", "") + " " + suffix).strip() if out.get("note") else suffix
    if not (out.get("error") == "SEND_SLOT_WAIT" and out.get("sent") is False):
        send_ops.save(root, send_ops.with_result(prev, _op_summary(out)))
    return out


def chat_send(root: Path, chat: str, text: str, wait_s: float = SEND_WAIT_S, fetch=fetch_local,
              call=_bridge_call, now_s: float | None = None, sleep=None, op_key: str = "",
              attachments: list[dict[str, Any]] | None = None, _slot_retry: bool = False,
              hub_result: bool = False) -> dict[str, Any]:
    """Send `text` into one open chat and press Send (no owner confirmation), through «Узда»'s sender.
    The result says what actually happened: `sent` (True / False / "UNKNOWN"), `stage` (see SEND_STAGES), `error` (machine code), `trace`.
    ok=True means the message is CONFIRMED in the chat, or (queued=True) the command is waiting and not yet decided.

    op_key (optional): ONE stable key per operation. With it the hub remembers the operation before the command is
    queued: a repeat with the same key returns the SAME delivery_id and the current state of that delivery and
    never queues a second command (one command, at most one new user turn). The same key with another chat or
    another text is a conflict (OP_KEY_CONFLICT): nothing is sent. Without a key nothing is remembered."""
    # hub_result: this text is the hub's own answer to work the chat ordered; only such a text obeys the chat's «Х» switch.
    import hashlib
    cid = parse_chat(chat)
    if not cid:
        return {"ok": False, "sent": False, "error": "give the chat as its link https://chatgpt.com/c/<id> (or chatgpt:<id>)"}
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_SEND_TEXT:
        return {"ok": False, "sent": False, "error": f"text must be non-empty and at most {MAX_SEND_TEXT} characters"}
    try:
        files, files_sha = browser_attachments.prepare(attachments)
    except ValueError as error:
        return {"ok": False, "sent": False, "error": str(error)}
    if files and browser_refs.target(cid)[0] != "gemini":
        return {"ok": False, "sent": False, "error": "ATTACHMENTS_UNSUPPORTED_PROVIDER"}
    payload_args = {**browser_refs.wire(cid), "text": text, **({"attachments": files} if files else {}),
                    **({"hubResult": True} if hub_result else {})}
    if files and len(json.dumps(payload_args).encode("utf-8")) > 96 * 1024 - 256:
        return {"ok": False, "sent": False, "error": "SEND_PAYLOAD_TOO_LARGE"}
    # Attachment identity participates in the operation key. Neither file bytes nor names enter the trace.
    fingerprint = text if not files else text + "\x00attachments:" + files_sha
    base = {"chat": browser_refs.address(cid), "text_len": len(text), "text_sha": hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]}
    now = time.time() if now_s is None else float(now_s)
    key = (op_key or "").strip()
    if key and not send_ops.key_ok(key):
        return {"ok": False, "sent": False, "error": "op_key: 1-120 chars of A-Z a-z 0-9 . _ : -"}
    if key:
        prev = send_ops.load(root, key)
        if prev:
            replay = _op_replay(root, key, prev, base, fetch, call, wait_s, sleep, now)
            if not (replay.get("status") == "FAILED" and replay.get("stage") == "COMMAND_REFUSED"
                    and replay.get("error") == "SEND_SLOT_WAIT" and replay.get("sent") is False
                    and send_ops.release_refused(root, key, replay.get("delivery_id"))):
                return replay
    prof, why = _profile_for(root, [cid], fetch, now_s)
    if not prof:
        _trace(root, {**base, "stage": "HUB_ACCEPTED", "sent": False, "error": "NO_TARGET_TAB", "detail": why})
        return {"ok": False, "sent": False, "stage": "HUB_ACCEPTED", "error": why}
    rec = None
    delivery_wait_s = wait_s
    if key:
        send_ops.prune(root, now)
        try:
            rec, created = send_ops.begin_once(root, key, base["chat"], base["text_sha"], base["text_len"], now)
        except TimeoutError:
            return {"ok": False, "sent": None, "stage": "HUB_ACCEPTED", "error": "OP_KEY_LOCK_TIMEOUT",
                    "op_key": key, "note": "The key is being claimed by another caller; retry the same operation key."}
        if not created:
            return _op_replay(root, key, rec, base, fetch, call, wait_s, sleep, now)
        baseline_started = time.monotonic()
        rec["turn_baseline"] = _capture_turn_baseline(root, cid, prof["client_id"], base["text_sha"], call,
                                                       min(wait_s, 3.0), sleep)
        delivery_wait_s = max(0.0, wait_s - (time.monotonic() - baseline_started))
        send_ops.save(root, rec)
    args: dict[str, Any] = payload_args
    if key:
        args["opKey"] = key      # the browser ignores it; it lets the hub find the delivery if it lost the id
    q = _uzda_enqueue(prof["client_id"], "send", args, call)
    if not q.get("ok"):
        err = q.get("error")
        refused = send_ops.is_refusal(err)
        if rec and refused:
            send_ops.drop(root, key)          # the queue refused the command: the operation never started
        if key:
            sent = False if refused else "UNKNOWN"
            _trace(root, {**base, "stage": "HUB_ACCEPTED", "sent": sent, "error": err, "op_key": key})
            return {"ok": False, "sent": sent, "stage": "HUB_ACCEPTED",
                    "error": f"bridge refused: {bridge_why(err)}" if refused else f"bridge delivery unconfirmed: {bridge_why(err)}",
                    "retryable": refused,
                    "op_key": key, "op_status": send_ops.STATUS_NEW,
                    "note": ("The queue refused the command: nothing was queued; the same op_key can be used again."
                             if refused else
                             "The queue may have taken the command before the answer was lost: repeat with the same "
                             "op_key (it returns the same delivery_id) instead of sending again.")}
        r = {"ok": False, "error": f"bridge refused: {bridge_why(err)}"}
    else:
        delivery_id = q.get("deliveryId")
        if rec:
            rec = send_ops.with_delivery(rec, delivery_id, prof["client_id"])
            send_ops.save(root, rec)
        r = _await(delivery_id, call, delivery_wait_s, sleep)
    res = r.get("result") or {}
    common = {"chat": base["chat"], "delivery_id": r.get("delivery_id"), "run_id": res.get("runId"), "trace": res.get("trace") or []}
    log = {**base, "delivery_id": r.get("delivery_id"), "run_id": res.get("runId"), "client_id": prof["client_id"],
           "browser_status": r.get("status"), "wait_s": delivery_wait_s,
           "ext": res.get("trace") or [], "ext_build": res.get("build")}
    out = _send_reply(root, r, common, log)
    if out.get("sent") is True and browser_refs.target(cid)[0] == "gemini":
        import gemini_tabs_usage      # display-only token estimate for the panel (never blocks or limits)
        gemini_tabs_usage.record_send(root, base["chat"], text)
    # SEND_SLOT_WAIT with sent=False is a definite non-send (bug-01MAC0JC9S): the operation never started. Its key must stay usable, or "repeat the same
    # call" (the note's own advice) would replay this very refusal forever; the hub also tries once more by itself after a short pause.
    slot_wait = out.get("error") == "SEND_SLOT_WAIT" and out.get("sent") is False
    # A hub result that met text in the input box was not typed either: its key must survive until the box is free.
    draft_wait = hub_result and out.get("error") == "OWNER_DRAFT_PRESENT" and out.get("sent") is False
    if (slot_wait or draft_wait) and key:
        send_ops.drop(root, key)
    if slot_wait and not _slot_retry:
        (sleep or time.sleep)(SLOT_RETRY_S)
        return chat_send(root, chat, text, wait_s, fetch, call, now_s, sleep, op_key, attachments, _slot_retry=True,
                         hub_result=hub_result)
    if key:
        out["op_key"] = key
        out["op_status"] = send_ops.STATUS_NEW
        if not (slot_wait or draft_wait):
            send_ops.save(root, send_ops.with_result(rec, _op_summary(out)))
    return out


def chat_control(root: Path, chat: str, op: str, wait_s: float = WAIT_DEFAULT_S, fetch=fetch_local,
                 call=_bridge_call, now_s: float | None = None, sleep=None) -> dict[str, Any]:
    """Inspect/stop one browser chat, independently of a multi-chat Uzda session."""
    cid = parse_chat(chat)
    if not cid or op not in ("status", "stop"):
        return {"ok": False, "error": "INVALID_BROWSER_CHAT_CONTROL"}
    prof, why = _profile_for(root, [cid], fetch, now_s)
    if not prof:
        return {"ok": False, "error": why}
    result = _uzda(root, prof["client_id"], op, browser_refs.wire(cid), call, wait_s, sleep)
    if result.get("status") == "DONE" and not (result.get("result") or {}).get("ok"):
        return {**result, "ok": False, "chat": browser_refs.address(cid),
                "error": (result.get("result") or {}).get("error") or "BROWSER_CONTROL_FAILED"}
    return {**result, "chat": browser_refs.address(cid)}


def uzda_start(root: Path, mode: str, workers: list[str], lead: str = "", task: str = "", max_turns: int = 6,
               wait_s: float = WAIT_DEFAULT_S, fetch=fetch_local, call=_bridge_call, now_s: float | None = None,
               sleep=None) -> dict[str, Any]:
    if mode not in ("zero", "conducted"):
        return {"ok": False, "error": "mode is 'zero' (two chats talk to each other) or 'conducted' (lead chat commands workers)"}
    w_ids = [parse_chat(w) for w in (workers or [])]
    if not w_ids or None in w_ids:
        return {"ok": False, "error": "workers: chat links https://chatgpt.com/c/<id>"}
    lead_id = parse_chat(lead) if lead else None
    if mode == "zero":
        if len(w_ids) != 2 or lead or task:
            return {"ok": False, "error": "zero: exactly two workers, no lead, no task (they talk to each other as is)"}
    else:
        if not lead_id or not task.strip() or not 1 <= len(w_ids) <= 4:
            return {"ok": False, "error": "conducted: lead chat link, task text and 1-4 worker chats"}
    if not 1 <= int(max_turns) <= 200:
        return {"ok": False, "error": "max_turns must be 1..200"}
    ids = ([lead_id] if lead_id else []) + w_ids
    if len(set(ids)) != len(ids):
        return {"ok": False, "error": "all chats must differ"}
    prof, why = _profile_for(root, ids, fetch, now_s)
    if not prof:
        return {"ok": False, "error": why}
    args: dict[str, Any] = {"mode": mode, "workers": w_ids, "maxTurns": int(max_turns)}
    if mode == "conducted":
        args.update({"lead": lead_id, "task": task})
    r = _uzda(root, prof["client_id"], "start", args, call, wait_s, sleep)
    res = r.get("result") or {}
    if r.get("status") == "DONE" and res.get("ok"):
        sess = res.get("session") or {}
        f = _sessions_file(root)
        f.parent.mkdir(parents=True, exist_ok=True)
        try:
            known = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            known = {}
        known["_last"] = prof["client_id"]
        if sess.get("id"):
            known[sess["id"]] = prof["client_id"]
        f.write_text(json.dumps(known), encoding="utf-8")
        return {"ok": True, "session": sess,
                "note": "«Узда» runs in the browser now: it sends real messages (Send) between the chats until the turn "
                        "limit, a loop, an a429 block or STOP. Watch with executor_uzda_status, stop with executor_uzda_stop."}
    return {**r, "error": r.get("message") or r.get("outcome") or r.get("note")}


def _session_client(root: Path, session_id: str) -> str | None:
    try:
        known = json.loads(_sessions_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return known.get(session_id) if session_id else known.get("_last")


def uzda_control(root: Path, op: str, session_id: str = "", wait_s: float = WAIT_DEFAULT_S, call=_bridge_call,
                 sleep=None) -> dict[str, Any]:
    client = _session_client(root, session_id)
    if not client:
        return {"ok": False, "error": "no «Узда» session started from the hub" + (f" with id {session_id}" if session_id else "")}
    r = _uzda(root, client, op, {}, call, wait_s, sleep)
    res = r.get("result") or {}
    if r.get("status") == "DONE" and res.get("ok"):
        return {"ok": True, "session": res.get("session")}
    return {**r, "error": r.get("message") or r.get("outcome") or r.get("note")}


def uzda_result(delivery_id: str, call=_bridge_call, op_key: str = "", root: Path | None = None) -> dict[str, Any]:
    """The outcome of a delivery. With op_key the delivery id is taken from the hub's own record, so a caller
    that lost the answer does not have to remember the id."""
    key = (op_key or "").strip()
    if key:
        if not send_ops.key_ok(key):
            return {"ok": False, "error": "op_key: 1-120 chars of A-Z a-z 0-9 . _ : -"}
        if root is None:
            return {"ok": False, "error": "op_key needs the hub root"}
        rec = send_ops.load(root, key)
        if not rec:
            return {"ok": False, "error": "no operation with this op_key", "op_key": key}
        delivery_id = rec.get("delivery_id") or _recover_delivery_id(key) or ""
        if not delivery_id:
            return {"ok": False, "error": "OP_DELIVERY_ID_UNKNOWN", "op_key": key,
                    "note": "the command may already be in the browser queue, but its delivery id was never recorded; "
                            "check the chat (executor_chat_read) before sending anything again"}
        if not rec.get("delivery_id"):
            rec = send_ops.with_delivery(rec, delivery_id, rec.get("client_id") or "")
            send_ops.save(root, rec)
    elif not isinstance(delivery_id, str) or not DELIVERY_ID_RE.match(delivery_id):
        return {"ok": False, "error": "delivery_id must look like dl_<24 hex>"}
    out = _await(delivery_id, call, 0)
    res = out.get("result") if isinstance(out.get("result"), dict) else {}
    if "sent" in res or "stage" in res:        # a send: surface its real outcome, not just the delivery status
        out = {**out, "sent": res.get("sent"), "stage": res.get("stage"), "run_id": res.get("runId"), "trace": res.get("trace") or [],
               "error": res.get("error") or out.get("error")}
        if res.get("sent") is not True:
            out["ok"] = False if out.get("status") == "DONE" and not res.get("ok") else out.get("ok")
    elif key and out.get("status") == "EXPIRED":
        handed = bool(out.get("handed_at"))
        out.update({"sent": "UNKNOWN" if handed else False,
                    "stage": "BROWSER_PICKED" if handed else "DELIVERY_EXPIRED",
                    "retryable": False if handed else True})
        out["note"] = ("The delivery expired after browser handoff; this does not prove whether Send happened."
                       if handed else "The delivery expired before browser handoff; no Send occurred.")
    if key:
        out["op_key"] = key
    return out


def table(res: dict[str, Any]) -> str:
    lines = []
    for s in res.get("refresh") or []:
        if not s.get("ok"):
            lines.append(f"! {s['host']}: {s.get('error')}")
    c = res["counts"]
    lines.append(f"chats {c['chats']} (shown {c['returned']}), windows {c['windows']}, tabs without a chat id {c['unaddressed_tabs']}")
    for chat in res["chats"]:
        p = chat["presences"][0]
        where = f"{p['host']}/{p['browser']}/" + (p["window_name"] or f"без имени {p['window_key']}")
        more = f" +{len(chat['presences']) - 1}" if len(chat["presences"]) > 1 else ""
        flag = " [несвежо]" if chat["stale"] else ""
        lines.append(f"{chat['address']}  {chat['title'][:60]!s:<60}  {where}{more}{flag}")
    return "\n".join(lines)
