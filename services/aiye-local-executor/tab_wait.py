"""Wait for a reply in ANY open chat tab and carry it back to the chat that sent the message.

Case (owner 2026-12-21): a ChatGPT chat hands work to another tab (a Gemini tab, another ChatGPT chat) with
executor_chat_send and would otherwise schedule «check every hour». Here the hub waits instead:

  1. executor_chat_send registers a wait (target tab, reply chat, how many turns the target had BEFORE the send);
  2. a worker polls the target through executor_chat_read's own path (tab_registry.chat_read, tab only, no archive),
     every POLL_FAST_S for the first FAST_WINDOW_S, then every POLL_SLOW_S, for at most MAX_WAIT_S;
  3. the reply counts when the tab says it is not generating (`busy` false), has at least two new turns since the baseline
     (our message and an answer), the last turn is the assistant's and non-empty, and the text is identical on two polls in a row;
  4. the answer (cut to ANSWER_MAX chars, the full text saved in <root>/tab-wait/answers/) is written into the reply chat
     with tab_registry.chat_send - the same delivery HYDRA gives chat_follow, with the same guards.

Limit, said plainly: a tab only tells "busy" through its page; a provider whose page does not expose it would make the
two-equal-polls rule the only signal. A reply that pauses longer than one poll interval mid-generation can be taken for
final; the next poll then sees a changed text and the wait is already DONE, so the hub never re-sends. Gemini/ChatGPT
tabs are read through HYDRA's `read`, which reports `busy` for both.

Guards (same numbers as chat_follow): one message per reply chat per pass (several finished waits go in ONE message), at
least chat_follow.MIN_GAP_S between two messages to one chat, chat_follow.DAILY_CAP a day (shared counter by chat+day
here), MAX_ATTEMPTS send attempts per delivery, RETRY_S between attempts, global stop file/env of chat_follow.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

POLL_FAST_S = 60
POLL_SLOW_S = 300
FAST_WINDOW_S = 10 * 60
MAX_WAIT_S = 24 * 3600
ANSWER_MAX = 2000
KEEP_DONE_S = 3 * 24 * 3600
RETRY_S = 10 * 60
MAX_ATTEMPTS = 6

HINT = ("Хаб сам дождётся ответа во вкладке-получателе и напишет его в этот чат одним сообщением "
        "(опрос 60 с, затем 300 с, до 24 ч): ход можно закончить, «автопроверку каждый час» ставить не нужно.")


def _dir(root: Path) -> Path:
    d = Path(root) / "tab-wait"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _file(root: Path) -> Path:
    return _dir(root) / "waits.json"


def _load(root: Path) -> dict[str, Any]:
    try:
        data = json.loads(_file(root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("waits"), dict) else {"waits": {}, "sent_by_day": {}}
    except (OSError, ValueError):
        return {"waits": {}, "sent_by_day": {}}


def _save(root: Path, data: dict[str, Any]) -> None:
    p = _file(root)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _ts(iso: Any) -> float | None:
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _addr(ref: Any) -> str | None:
    """Provider-qualified address of a chat: chatgpt:<uuid> or gemini:<hex>."""
    import browser_chat_refs as browser_refs
    import tab_registry
    if str(ref or "").strip().lower().startswith("antigravity:"):
        try:
            import antigravity_chat
            return "antigravity:" + antigravity_chat.parse_address(str(ref))
        except ValueError:
            return None
    cid = tab_registry.parse_chat(str(ref or ""))
    return browser_refs.address(cid) if cid else None


def reply_chat_of_caller(root: Path) -> str | None:
    """The ChatGPT chat making THIS hub call: the chat= it gave, else the chat bound to its OpenAI session."""
    import chat_follow
    chat = os.environ.get("AIYE_CALLER_CHAT", "")
    if chat:
        return chat_follow.address(chat)
    sess = os.environ.get("AIYE_CALLER_SESSIONHASH", "")
    return chat_follow.chat_for_session(root, sess) if sess else None


def register(root: Path, target: str, reply_chat: str, baseline_total: int | None, op_key: str = "",
             delivery_id: str = "", now: float | None = None, sent_sha: str = "") -> dict[str, Any]:
    """Remember that `reply_chat` wants the next answer of tab `target`. One active wait per (op_key | target+reply)."""
    t, r = _addr(target), _addr(reply_chat)
    if not t or not r:
        return {"ok": False, "error": "target and reply chat must be chat links/addresses"}
    if t == r:
        return {"ok": False, "error": "target is the reply chat itself"}
    now = time.time() if now is None else now
    wid = "tw-" + hashlib.sha256((op_key or f"{t}|{r}|{now}").encode()).hexdigest()[:12]
    data = _load(root)
    if wid in data["waits"]:
        return {"ok": True, "wait": data["waits"][wid], "existing": True}
    w = {"id": wid, "target": t, "reply": r, "status": "WAITING", "created_at": _iso(now), "op_key": op_key or None,
         "delivery_id": delivery_id or None, "baseline_total": baseline_total, "sent_sha": sent_sha or None, "next_poll_at": _iso(now + POLL_FAST_S),
         "polls": 0, "last_fp": None, "last_error": None, "attempts": 0, "next_try_at": None}
    data["waits"][wid] = w
    _save(root, data)
    return {"ok": True, "wait": w}


def _fp(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def judge(w: dict[str, Any], res: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """('ready', {text}) | ('wait', {why}). Pure: decides from one chat_read result and the wait's memory."""
    if not res.get("ok"):
        return "wait", {"why": f"read failed: {str(res.get('error') or res)[:160]}"}
    if res.get("busy"):
        return "wait", {"why": "tab is still generating", "fp": None}
    turns = [t for t in (res.get("turns") or []) if isinstance(t, dict)]
    total = res.get("total_turns")
    base = w.get("baseline_total")
    if isinstance(base, int) and isinstance(total, int) and total < base + 2:
        return "wait", {"why": f"no new answer yet (turns {total}, before send {base})", "fp": None}
    if not turns:
        return "wait", {"why": "no turns read", "fp": None}
    if turns[-1].get("role") != "assistant":
        # Live 2026-12-21: the ChatGPT page reader labels every turn "user", so the role alone must not block a ChatGPT target.
        # Accept a "user"-labelled last turn only when the tab has two new turns and the last is not our own message.
        import send_ops
        same_as_sent = bool(w.get("sent_sha")) and send_ops.text_sha(str(turns[-1].get("text") or "")) == w["sent_sha"]
        if not (isinstance(base, int) and isinstance(total, int) and total >= base + 2) or same_as_sent:
            return "wait", {"why": "last turn is not an assistant answer", "fp": None}
    text = str(turns[-1].get("text") or "").strip()
    if not text:
        return "wait", {"why": "answer is empty", "fp": None}
    fp = _fp(text)
    if w.get("last_fp") != fp:
        return "wait", {"why": "answer text changed since the last poll", "fp": fp}
    return "ready", {"text": text, "fp": fp}


def compose(rows: list[dict[str, Any]]) -> str:
    lines = [f"[Хаб AIYE → этот чат] Ответ получен из {'вкладки' if len(rows) == 1 else 'вкладок'} ({len(rows)}):"]
    for i, r in enumerate(rows, 1):
        text = r["text"]
        cut = len(text) > ANSWER_MAX
        shown = text[:ANSWER_MAX].rstrip() + ("…" if cut else "")
        lines.append(f"\n{i}) {r['target']}" + (f" · «{r['title']}»" if r.get("title") else "") + f":\n{shown}")
        if cut:
            lines.append(f"(полный текст {len(text)} симв. сохранён: {r['path']}; прочитать целиком: executor_chat_read(chat=\"{r['target']}\"))")
    lines.append("\nСделай следующий шаг по своему плану. Если нужно решение владельца — скажи и остановись.")
    return "\n".join(lines)


def tick(root: Path, now: float | None = None, read: Callable[..., dict[str, Any]] | None = None,
         send: Callable[..., dict[str, Any]] | None = None, emit: Callable[..., None] | None = None) -> dict[str, Any]:
    import chat_follow
    now = time.time() if now is None else now
    emit = emit or (lambda kind, **f: None)
    why_off = chat_follow.stopped_globally(root)
    if why_off:
        return {"ok": True, "skipped": why_off, "sent": []}
    if read is None:
        import tab_registry

        def read(chat):
            if str(chat).startswith("antigravity:"):
                import antigravity_chat
                return antigravity_chat.read(chat, 4, root=Path(root))
            return tab_registry.chat_read(Path(root), chat, turns=4, wait_s=10, archive=None)
    if send is None:
        import tab_registry
        send = lambda chat, text, op_key: tab_registry.chat_send(Path(root), chat, text, wait_s=20, op_key=op_key, hub_result=True)  # noqa: E731
    data = _load(root)
    waits = data["waits"]
    ready: dict[str, list[dict[str, Any]]] = {}
    answers = _dir(root) / "answers"
    answers.mkdir(parents=True, exist_ok=True)
    for wid, w in waits.items():
        if w["status"] == "WAITING":
            age = now - (_ts(w["created_at"]) or now)
            if age > MAX_WAIT_S:
                w["status"] = "EXPIRING"
                emit("TAB_WAIT_EXPIRED", wait=wid, target=w["target"])
            elif now >= (_ts(w.get("next_poll_at")) or 0):
                try:
                    res = read(w["target"])
                except Exception as exc:  # noqa: BLE001 - one unreadable tab must not stop the others
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                w["polls"] += 1
                verdict, info = judge(w, res)
                w["last_fp"] = info.get("fp")
                w["last_error"] = None if res.get("ok") else str(res.get("error") or res)[:200]
                w["last_note"] = info.get("why")
                w["next_poll_at"] = _iso(now + (POLL_FAST_S if age < FAST_WINDOW_S else POLL_SLOW_S))
                if verdict == "ready":
                    w["status"], w["ready_at"], w["title"] = "READY", _iso(now), res.get("title")
                    (answers / f"{wid}.txt").write_text(info["text"], encoding="utf-8")
        if w["status"] in ("READY", "EXPIRING"):
            if w["status"] == "READY":
                try:
                    text = (answers / f"{wid}.txt").read_text(encoding="utf-8")
                except OSError:
                    text = ""
            else:
                text = (f"За {MAX_WAIT_S // 3600} ч вкладка не дала законченного ответа (последнее: "
                        f"{w.get('last_note') or w.get('last_error') or 'нет данных'}). Прочитай её сам: executor_chat_read.")
            ready.setdefault(w["reply"], []).append({"w": w, "target": w["target"], "text": text, "title": w.get("title"),
                                                     "path": str(answers / f"{wid}.txt") if w["status"] == "READY" else ""})
    sent = []
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    for reply, rows in ready.items():
        sentby = data.setdefault("sent_by_day", {}).setdefault(reply, {})
        if (sentby.get(today) or 0) >= chat_follow.DAILY_CAP:
            continue
        due = [r for r in rows if not _ts(r["w"].get("next_try_at")) or now >= _ts(r["w"]["next_try_at"])]
        if not due:
            continue
        if now - max((_ts(x.get("last_sent_at")) or 0 for x in waits.values() if x["reply"] == reply), default=0) < chat_follow.MIN_GAP_S:
            continue
        text = compose(due)
        key = "tw-" + hashlib.sha256(",".join(sorted(r["w"]["id"] for r in due)).encode()).hexdigest()[:20]
        try:
            res = send(reply, text, key)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        for r in due:
            wt = r["w"]
            if res.get("ok"):
                wt["status"] = "DELIVERED" if wt["status"] == "READY" else "EXPIRED"
                wt["last_sent_at"] = _iso(now)
                wt["delivery"] = {"delivery_id": res.get("delivery_id"), "queued": bool(res.get("queued"))}
            elif res.get("error") in chat_follow.WAIT_ERRORS and res.get("sent") is False:
                wt["last_send_error"], wt["next_try_at"] = res["error"], _iso(now + chat_follow.SLOT_WAIT_RETRY_S)
            else:
                wt["attempts"] = (wt.get("attempts") or 0) + 1
                wt["last_send_error"] = str(res.get("error") or res)[:200]
                wt["next_try_at"] = _iso(now + RETRY_S)
                if wt["attempts"] >= MAX_ATTEMPTS:
                    wt["status"], wt["stop_reason"] = "GAVE_UP", wt["last_send_error"]
        if res.get("ok"):
            sentby[today] = (sentby.get(today) or 0) + 1
            sent.append({"reply": reply, "waits": [r["w"]["id"] for r in due]})
            emit("TAB_WAIT_DELIVERED", reply=reply, count=len(due))
    for wid in [k for k, w in waits.items() if w["status"] in ("DELIVERED", "EXPIRED", "GAVE_UP")
                and now - (_ts(w.get("last_sent_at") or w.get("ready_at") or w["created_at"]) or now) > KEEP_DONE_S]:
        waits.pop(wid)
    _save(root, data)
    return {"ok": True, "sent": sent}


def worker(root: Path, stop_event: Any, emit: Callable[..., None], check_every: float = 30.0) -> None:
    while not stop_event.is_set():
        try:
            tick(root, emit=emit)
        except Exception as exc:  # noqa: BLE001
            emit("TAB_WAIT_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        stop_event.wait(check_every)


def list_waits(root: Path) -> dict[str, Any]:
    return {"ok": True, "waits": sorted(_load(root)["waits"].values(), key=lambda w: w["created_at"], reverse=True)}


def new_key() -> str:
    return "tw-" + uuid.uuid4().hex[:16]


def send_and_wait(root: Path, target_ref: str, send: Callable[..., dict[str, Any]], op_key: str = "",
                  reply_to: str = "", wait_reply: bool = True, text: str = "") -> dict[str, Any]:
    """Wrap executor_chat_send: `send(op_key=...)` does the send; when a reply chat is known and the send went through
    (or is queued), register the wait and tell the caller. Never changes the send's own result fields."""
    reply = None
    if wait_reply:
        try:
            reply = _addr(reply_to) if reply_to else reply_chat_of_caller(root)
        except Exception:  # noqa: BLE001 - the wait is a convenience; the send must not depend on it
            reply = None
    if reply and not op_key:
        op_key = new_key()
    out = send(op_key=op_key)
    if not reply:
        return out
    if not (out.get("ok") and out.get("sent") is not False) and not out.get("queued"):
        return out
    base = None
    try:
        import send_ops
        rec = send_ops.load(root, op_key) or {}
        tb = rec.get("turn_baseline") or {}
        base = tb.get("total_turns") if tb.get("captured") else None
    except Exception:  # noqa: BLE001
        pass
    sha = ""
    try:
        import send_ops
        sha = send_ops.text_sha(text) if text else ""
    except Exception:  # noqa: BLE001
        pass
    r = register(root, target_ref, reply, base, op_key, str(out.get("delivery_id") or ""), sent_sha=sha)
    if r.get("ok"):
        out = {**out, "reply_wait": {"id": r["wait"]["id"], "target": r["wait"]["target"], "reply_chat": reply,
                                      "baseline_known": base is not None},
               "caller_hint": HINT}
    else:
        out = {**out, "reply_wait": {"registered": False, "why": r.get("error")}}
    return out
