"""chat.transcript: the FULL text of one ChatGPT conversation from Nisaba's file archive -> a Google Doc, link on stdout.

Source choice (2026-12-14): the archive files `<root>/conversations/<uuid>/conversation.json` are the authoritative full body
(Nisaba writes the whole message tree there). Thoth's catalog only points at them (most sessions are POINTER/PARTIAL), so reading
the files is the only path that cannot lose or summarise a reply. Nothing here modifies the archive (read-only).

What is rendered: the branch that ends in `current_node` (what the chat shows), roles user + assistant, text and multimodal text.
Tool calls/outputs, thoughts, hidden system turns and alternative branches are COUNTED in the header, never silently dropped.

Output lines (machine readable, the hub's acceptance looks at them):
  STATUS: COMPLETE | INCOMPLETE_ARCHIVE      (INCOMPLETE_ARCHIVE = the Doc is written but the archive may lack replies, reasons follow)
  REASON: <why>                              (zero or more)
  DOC_URL: https://docs.google.com/...       (one per part when the text exceeds one Doc)
  MESSAGES: <n>  LAST_MESSAGE_NO: <n>
Errors: exit 2 with `ERROR: NOT_FOUND|NOT_ARCHIVED_YET|BAD_CHAT|DRIVE_WRITE_FAILED ...` and a hint. The live-tab path (HYDRA) is NOT implemented.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MSK = timezone(timedelta(hours=3))
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
DEFAULT_ROOTS = {
    "gpt-primary": r"C:\Users\<user>\Downloads\ChatGPT_Archive_2026-09-30",
    "gpt-second": r"C:\Users\<user>\Downloads\ChatGPT_Archive_account2",
}
ACCOUNT_ALIASES = {"primary": "gpt-primary", "gpt-primary": "gpt-primary", "account-a": "gpt-primary",
                   "secondary": "gpt-second", "gpt-second": "gpt-second", "account-b": "gpt-second", "account-b2": "gpt-second"}
DOC_PART_CHARS = 700_000          # Doc holds ~1M chars; markdown->html adds nothing visible, keep a wide margin
FOLDER_NAME = "ChatGPT-transcripts"
ACTIVE_AT_SNAPSHOT = timedelta(hours=1)
LISTING_SKEW = timedelta(seconds=60)


class ChatError(Exception):
    def __init__(self, code: str, detail: str, hint: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.hint = code, detail, hint


def roots() -> dict[str, Path]:
    out = {k: Path(v) for k, v in DEFAULT_ROOTS.items()}
    extra = os.environ.get("CHAT_TRANSCRIPT_ROOTS", "")        # tests / other hosts: name=path;name=path
    if extra:
        out = {}
        for item in extra.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                out[k.strip()] = Path(v.strip())
    return out


def parse_chat(value: str) -> str:
    m = UUID_RE.search(value or "")
    if not m:
        raise ChatError("BAD_CHAT", f"no conversation id in {value!r}", "pass https://chatgpt.com/c/<uuid> or the bare uuid")
    return m.group(0).lower()


def parse_time(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(float(v), timezone.utc)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def fmt_time(dt: datetime | None) -> str:
    return dt.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S МСК") if dt else "неизвестно"


# ------------------------------------------------------------------ archive lookup

def find_in_archive(uuid: str, account: str, rts: dict[str, Path]) -> dict[str, Any]:
    names = list(rts)
    if account:
        key = ACCOUNT_ALIASES.get(account.strip().lower(), account.strip())
        if key not in rts:
            raise ChatError("BAD_ACCOUNT", f"unknown account {account!r}", "use gpt-primary or gpt-second, or leave empty")
        names = [key]
    listed_somewhere = []
    for name in names:
        root = rts[name]
        cdir = root / "conversations" / uuid
        listing = None
        lj = root / "conversations.jsonl"
        if lj.exists():
            with lj.open(encoding="utf-8") as fh:
                for line in fh:
                    if uuid in line:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if str(row.get("conversation_id", "")).lower() == uuid:
                            listing = row
                            break
        if cdir.is_dir():
            body = cdir / "conversation.json"
            pending = cdir / "conversation.pending.json"
            if body.exists() or pending.exists():
                meta = {}
                if (cdir / "metadata.json").exists():
                    meta = json.loads((cdir / "metadata.json").read_text(encoding="utf-8"))
                return {"account": name, "root": root, "dir": cdir, "body": body if body.exists() else None,
                        "pending": pending if pending.exists() else None, "listing": listing, "meta": meta}
        if listing is not None or cdir.is_dir():
            listed_somewhere.append(name)
    if listed_somewhere:
        raise ChatError("NOT_ARCHIVED_YET", f"{uuid} is in the archive inventory of {', '.join(listed_somewhere)} but its body was not downloaded",
                        "the daily Nisaba pass will fetch it; try again later (live-tab path is not implemented yet)")
    raise ChatError("NOT_FOUND", f"{uuid} is not in the archive of {', '.join(names)}",
                    "wrong address, other account, or the conversation is newer than the last archive pass (live-tab path is not implemented yet)")


# ------------------------------------------------------------------ rendering

PUA = {"\ue200": "⟦", "\ue201": "⟧", "\ue202": "|"}


def clean(text: str) -> str:
    for k, v in PUA.items():
        text = text.replace(k, v)
    return text


def part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        ct = part.get("content_type", "")
        if "image" in ct:
            return f"[изображение: {part.get('asset_pointer', '')}]"
        if "audio" in ct:
            return "[аудио]"
        return f"[вложенный объект {ct or 'unknown'}]"
    return str(part)


def message_text(msg: dict[str, Any]) -> str | None:
    """Visible text of a user/assistant message, None when it is not a visible dialogue turn."""
    content = msg.get("content") or {}
    if content.get("content_type") not in ("text", "multimodal_text"):
        return None
    text = "\n".join(part_text(p) for p in content.get("parts") or [])
    atts = (msg.get("metadata") or {}).get("attachments") or []
    names = [a.get("name") for a in atts if isinstance(a, dict) and a.get("name")]
    if names:
        text = (text + "\n\n" if text.strip() else "") + "Вложения: " + ", ".join(names)
    return clean(text) if text.strip() else None


def main_branch(mapping: dict[str, Any], current: str | None) -> list[str]:
    """Node ids root -> current_node (the branch the chat shows). Falls back to the longest-latest leaf."""
    if not current or current not in mapping:
        leaves = [k for k, n in mapping.items() if not n.get("children")]
        current = max(leaves, key=lambda k: ((mapping[k].get("message") or {}).get("create_time") or 0)) if leaves else None
    path, seen = [], set()
    while current and current in mapping and current not in seen:
        seen.add(current)
        path.append(current)
        current = mapping[current].get("parent")
    path.reverse()
    return path


def extract(conv: dict[str, Any]) -> dict[str, Any]:
    mapping = conv.get("mapping") or {}
    path = main_branch(mapping, conv.get("current_node"))
    on_path = set(path)
    turns, skipped = [], {}
    for nid in path:
        msg = mapping[nid].get("message")
        if not msg:
            continue
        role = (msg.get("author") or {}).get("role")
        meta = msg.get("metadata") or {}
        text = message_text(msg) if role in ("user", "assistant") else None
        hidden = bool(meta.get("is_visually_hidden_from_conversation"))
        if text is None or hidden:
            key = f"{role}/{(msg.get('content') or {}).get('content_type')}" + ("/hidden" if hidden else "")
            skipped[key] = skipped.get(key, 0) + 1
            continue
        turns.append({"role": role, "time": parse_time(msg.get("create_time")), "text": text, "id": nid})
    off_path = sum(1 for k, n in mapping.items() if k not in on_path and n.get("message"))
    return {"turns": turns, "skipped": skipped, "off_path": off_path}


def demote_headings(text: str) -> str:
    out, fence = [], False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            fence = not fence
        elif not fence:
            m = re.match(r"(#{1,3})(\s+)", line)
            if m:
                line = "####" + line[len(m.group(1)):]
        out.append(line)
    return "\n".join(out)


ROLE_RU = {"user": "Пользователь", "assistant": "ChatGPT"}


def assess(found: dict[str, Any], conv: dict[str, Any], turns: list[dict[str, Any]], now: datetime) -> tuple[str, list[str], dict[str, Any]]:
    reasons: list[str] = []
    meta = found["meta"]
    snap = parse_time(meta.get("source_acquired_at"))
    if snap is None and found["body"]:
        snap = datetime.fromtimestamp(found["body"].stat().st_mtime, timezone.utc)
    body_upd = parse_time(conv.get("update_time"))
    list_upd = parse_time((found["listing"] or {}).get("update_time"))
    cls = meta.get("classification")
    if not turns:
        reasons.append("в сохранённом теле нет ни одной текстовой реплики пользователя или ассистента (пустые тексты или только служебные сообщения); "
                       "реплики могут быть недоступны в архиве")
    if found["body"] is None:
        reasons.append("в архиве есть только conversation.pending.json: тело не подтверждено как актуальное (PARTIAL)")
    if found["pending"] is not None and found["body"] is not None:
        reasons.append("рядом лежит conversation.pending.json (сервер сообщил более новую версию, чем сохранённое тело; freshness_gap)")
    if cls and cls != "COMPLETE":
        reasons.append(f"классификация беседы в архиве: {cls}, не COMPLETE")
    if list_upd and body_upd and list_upd > body_upd + LISTING_SKEW:
        reasons.append(f"опись сервера новее тела: update_time описи {fmt_time(list_upd)} > тела {fmt_time(body_upd)}")
    last = turns[-1]["time"] if turns else body_upd
    if snap and last and (snap - last) < ACTIVE_AT_SNAPSHOT and (now - snap) > ACTIVE_AT_SNAPSHOT:
        reasons.append("беседа была активна в момент снимка архива, после него могли добавиться реплики")
    info = {"snapshot": snap, "body_update": body_upd, "listing_update": list_upd, "last": last, "classification": cls}
    return ("INCOMPLETE_ARCHIVE" if reasons else "COMPLETE"), reasons, info


def build_markdown(found: dict[str, Any], uuid: str, conv: dict[str, Any], ex: dict[str, Any], status: str, reasons: list[str],
                   info: dict[str, Any], now: datetime) -> tuple[str, list[str]]:
    """(header_md, [one markdown block per message])."""
    title = conv.get("title") or "(без названия)"
    turns = ex["turns"]
    h = [f"# {title}", "",
         f"- Адрес: https://chatgpt.com/c/{uuid}",
         f"- Беседа создана: {fmt_time(parse_time(conv.get('create_time')))}; изменена: {fmt_time(info['body_update'])}",
         f"- Источник: архив Нисабы, аккаунт {found['account']} (conversations/{uuid}/{'conversation.json' if found['body'] else 'conversation.pending.json'}), без пересказа",
         f"- Снимок архива (source_acquired_at): {fmt_time(info['snapshot'])}",
         f"- Последняя архивированная реплика: {fmt_time(info['last'])}",
         f"- Реплик в документе: {len(turns)}; номер последней: {len(turns)}",
         f"- Выгрузка документа: {fmt_time(now)}"]
    if ex["skipped"]:
        h.append("- Не включено как не диалог (вызовы и результаты инструментов, размышления, скрытые служебные сообщения): "
                 + ", ".join(f"{k} ×{v}" for k, v in sorted(ex["skipped"].items())))
    if ex["off_path"]:
        h.append(f"- Сообщений в альтернативных ветках (правки/перегенерации), не показанных в чате и не включённых: {ex['off_path']}")
    h.append(f"- **Статус: {status}**")
    for r in reasons:
        h.append(f"  - ВНИМАНИЕ: {r}")
    if status == "COMPLETE":
        h.append("  - Все реплики, которые есть в архиве на момент снимка, включены; реплики, появившиеся после снимка, в архиве отсутствуют.")
    h.append("")
    blocks = []
    for i, t in enumerate(turns, 1):
        blocks.append(f"## {i}. {ROLE_RU.get(t['role'], t['role'])} · {fmt_time(t['time'])}\n\n{demote_headings(t['text'])}\n")
    return "\n".join(h), blocks


def split_parts(header: str, blocks: list[str], limit: int = DOC_PART_CHARS) -> list[str]:
    parts, cur, size = [], [header], len(header)
    for b in blocks:
        if size + len(b) > limit and len(cur) > 1:
            parts.append("\n".join(cur))
            cur, size = [], 0
        if len(b) > limit:                                   # one huge reply: cut on line borders, keep every byte
            lines, chunk, n = b.split("\n"), [], 0
            for ln in lines:
                if n + len(ln) > limit and chunk:
                    cur.append("\n".join(chunk))
                    parts.append("\n".join(cur))
                    cur, chunk, n, size = [], [], 0, 0
                chunk.append(ln)
                n += len(ln) + 1
            cur.append("\n".join(chunk))
            size += n
            continue
        cur.append(b)
        size += len(b)
    if cur:
        parts.append("\n".join(cur))
    return parts


# ------------------------------------------------------------------ drive

def drive_target(folder: str) -> tuple[Any, str]:
    """(write-capable drive service, folder id). Uses the hub's existing drive_mcp write token and drive-upload's AORUS-uploads root."""
    sys.path.insert(0, str(HERE.parent / "drive-fetch"))
    sys.path.insert(0, str(HERE.parent / "drive-upload"))
    import drive_mcp
    # The hub runs a procedure from a throw-away git copy, where the git-ignored token files do not exist: point at the live ones.
    live = Path(os.environ.get("CHAT_TRANSCRIPT_LIVE_DRIVE_FETCH", r"C:\projects\aorus-ecosystem-live\services\drive-fetch"))
    for attr in ("TOKEN_FILE", "WRITE_TOKEN_FILE"):
        cur = getattr(drive_mcp, attr)
        if not cur.exists() and (live / cur.name).exists():
            setattr(drive_mcp, attr, live / cur.name)
    drive = drive_mcp.google().writer("drive", "v3")
    if folder:
        return drive, drive_mcp.drive_id(folder)
    # The AORUS-uploads root id is plain config (not a secret); the subfolder is made with the SAME write token as the Doc
    # (drive-upload's own narrow token is not needed and may be expired).
    cfg = Path(os.environ.get("DRIVE_UPLOAD_HOME", r"C:\Users\<user>\.secrets\drive-upload")) / "config.json"
    root = ""
    if cfg.exists():
        root = json.loads(cfg.read_text(encoding="utf-8")).get("root_folder_id") or ""
    if not root:
        raise ChatError("DRIVE_WRITE_FAILED", "AORUS-uploads root folder id is not configured", "pass folder=<Drive folder id>")
    q = (f"name = '{FOLDER_NAME}' and '{root}' in parents and trashed = false "
         "and mimeType = 'application/vnd.google-apps.folder'")
    found = drive.files().list(q=q, pageSize=1, fields="files(id)", supportsAllDrives=True, includeItemsFromAllDrives=True).execute().get("files") or []
    if found:
        return drive, found[0]["id"]
    made = drive.files().create(body={"name": FOLDER_NAME, "mimeType": "application/vnd.google-apps.folder", "parents": [root]},
                                fields="id", supportsAllDrives=True).execute()
    return drive, made["id"]


def write_docs(parts: list[str], title: str, uuid: str, folder: str, drive_factory=drive_target) -> list[dict[str, Any]]:
    sys.path.insert(0, str(HERE.parent / "drive-fetch"))
    import doc_write
    drive, folder_id = drive_factory(folder)
    out = []
    for i, body in enumerate(parts, 1):
        t = f"{title} [chat {uuid[:8]}]" + (f" часть {i}/{len(parts)}" if len(parts) > 1 else "")
        try:
            res = doc_write.create_doc(drive, t, body, "markdown", folder_id)
        except doc_write.DocWriteError as e:
            raise ChatError("DRIVE_WRITE_FAILED", f"{e.code}: {e.detail}", e.next_action)
        if not res.get("url"):
            raise ChatError("DRIVE_WRITE_FAILED", json.dumps({k: res.get(k) for k in ("error_code", "next_action")}, ensure_ascii=False))
        out.append(res)
    return out


# ------------------------------------------------------------------ main

def run(chat: str, account: str = "", title: str = "", folder: str = "", dry_run: bool = False,
        rts: dict[str, Path] | None = None, drive_factory=drive_target, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    uuid = parse_chat(chat)
    found = find_in_archive(uuid, account, rts or roots())
    src = found["body"] or found["pending"]
    conv = json.loads(src.read_text(encoding="utf-8"))
    ex = extract(conv)
    status, reasons, info = assess(found, conv, ex["turns"], now)
    header, blocks = build_markdown(found, uuid, conv, ex, status, reasons, info, now)
    parts = split_parts(header, blocks)
    res = {"status": status, "reasons": reasons, "messages": len(ex["turns"]), "last_no": len(ex["turns"]), "parts": len(parts),
           "uuid": uuid, "account": found["account"], "title": conv.get("title") or "", "turns": ex["turns"], "markdown_parts": parts,
           "snapshot": info["snapshot"], "last_time": info["last"], "docs": []}
    if not dry_run:
        res["docs"] = write_docs(parts, title or res["title"] or "ChatGPT", uuid, folder, drive_factory)
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--chat", required=True)
    ap.add_argument("--account", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--folder", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    try:
        r = run(a.chat, a.account, a.title, a.folder, a.dry_run)
    except ChatError as e:
        print(f"ERROR: {e.code} {e.detail}")
        if e.hint:
            print(f"HINT: {e.hint}")
        return 2
    print(f"STATUS: {r['status']}")
    for x in r["reasons"]:
        print(f"REASON: {x}")
    print(f"CHAT: https://chatgpt.com/c/{r['uuid']}  ACCOUNT: {r['account']}  TITLE: {r['title']}")
    print(f"MESSAGES: {r['messages']}  LAST_MESSAGE_NO: {r['last_no']}  SNAPSHOT: {fmt_time(r['snapshot'])}  LAST_MESSAGE_AT: {fmt_time(r['last_time'])}")
    for d in r["docs"]:
        print(f"DOC_URL: {d['url']}" + ("  (уже был, переиспользован)" if d.get("duplicate_reused") else ""))
    if a.dry_run:
        print(f"DRY_RUN: parts={r['parts']} chars={sum(len(p) for p in r['markdown_parts'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
