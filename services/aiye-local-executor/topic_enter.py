"""Bounded, read-only re-entry bundle for a topic.  No models or background work."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

import thoth_code

ROOT = HERE.parents[1]
WORLD = Path(os.environ.get("PROTEUS_WORLD", r"C:\Users\<user>\.aiye\world")) / "entities"
DOC_ID_RE = re.compile(r"(?:document|spreadsheets|presentation)/(?:u/\d+/)?d/([\w-]+)")
MAX_COMMENTED = 3
MAX_REFERENCED = 16
MAX_TOPIC_MAPS = 3  # topic-named docs whose explicit document links are followed
BUDGET_S = 12.0  # the ChatGPT facade stops waiting at 14 s
LINE_TOPIC = "work-line"  # claim topic prefix: one row of the work-line registry
LINE_KINDS = ("entity.project.", "entity.subject.")
REGISTRY_BYTES = 20_000
PROJECT_ROOTS = (r"C:\projects", r"D:\projects")
REPO_RE = re.compile(r"[CD]:\\{1,2}projects\\{1,2}([\w.-]+)")
PREFIX_RE = re.compile(r"^\s*(?:(?:продолжаем|продолжим|по\s+теме|работу\s+над)\s+)+", re.I)


def _terms(topic: str, aliases: list[str] | None) -> list[str]:
    topic = PREFIX_RE.sub("", topic).strip()
    out = [topic, *(aliases or [])]
    if len(topic.split()) > 1:
        out.extend(topic.split())
    return list(dict.fromkeys(x.strip() for x in out if x and x.strip()))


def _drive_module():
    local = ROOT / "services" / "drive-fetch"
    canonical = Path(r"C:\projects\aorus-ecosystem-live\services\drive-fetch")
    # Delegated worktrees intentionally do not copy OAuth material. The live
    # canonical service directory is the stable token home used by drive_mcp.
    p = local if (local / "token.json").is_file() else canonical
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
    import drive_mcp
    return drive_mcp


def _drive_query(term: str) -> str:
    return "trashed=false and fullText contains '" + term.replace("'", "\\'") + "'"


def _read_doc(dm, file_id: str, max_chars: int = 4000, client=None) -> str:
    client = client or dm.google()
    meta = client.meta(file_id)
    buf = io.BytesIO()
    client.download_to(file_id, dm.TEXT_EXPORT.get(meta.get("mimeType")), buf)
    return buf.getvalue().decode("utf-8", errors="replace")[:max_chars]


def collect_anchor(terms: list[str]) -> dict:
    dm, found = _drive_module(), {}
    safe = [term.replace("'", "\\'") for term in terms]
    either = " or ".join(f"fullText contains '{t}' or name contains '{t}'" for t in safe)
    for f in dm.google().list(f"trashed=false and name contains '00_CURRENT' and ({either})", 30, "modifiedTime desc"):
        found[f["id"]] = f
    def anchor_key(f):
        name = (f.get("name") or "").lower()
        # A topic-named CURRENT document beats a newer generic CURRENT that
        # happens to mention the topic in a task list.
        return (sum(1 for t in terms if t.lower() in name), f.get("modifiedTime", ""))
    anchors = sorted(found.values(), key=anchor_key, reverse=True)
    others = lambda rows: [{"id": x["id"], "name": x.get("name"), "link": x.get("webViewLink")} for x in rows[:4]]
    # A CURRENT document that only mentions the topic belongs to another line: its date must not cut the history.
    if not anchors or not anchor_key(anchors[0])[0]:
        return {"current": None, "others": others(anchors)}
    f = anchors[0]
    body = _read_doc(dm, f["id"], 4000)
    reentry = next((ln.strip() for ln in body.splitlines() if "REENTRY" in ln.upper()), "")
    item = {"id": f["id"], "name": f.get("name"), "link": f.get("webViewLink") or f"https://docs.google.com/document/d/{f['id']}",
            "modifiedTime": f.get("modifiedTime"), "text": body[:1200], "reentry": reentry[:500]}
    return {"current": item, "others": others(anchors[1:])}


def _iter_claims():
    if not WORLD.is_dir():
        raise FileNotFoundError(WORLD)
    for ent in WORLD.iterdir():
        f = ent / "claims.jsonl"
        if not f.is_file():
            continue
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                yield ent.name, json.loads(line)
            except (ValueError, OSError):
                pass


def _proteus_entities_and_aliases(terms: list[str]) -> tuple[list[str], list[str]]:
    wanted = {t.casefold() for t in terms}
    entities, aliases = [], []
    if not WORLD.is_dir():
        return entities, aliases
    for ent in WORLD.iterdir():
        identity = ent / "identity.json"
        if not identity.is_file():
            continue
        try:
            data = json.loads(identity.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        names = [data.get("display_name"), data.get("name"), *(data.get("aliases") or [])]
        if any(isinstance(n, str) and n.casefold() in wanted for n in names):
            entities.append(data.get("entity_id") or ent.name)
            aliases.extend(n for n in names if isinstance(n, str) and n.strip())
    return entities, aliases


def collect_claims(terms: list[str]) -> dict:
    low = [x.lower() for x in terms]
    hits, entities, repos = [], [], set()
    for ent, c in _iter_claims():
        raw_blob = str(c.get("topic", "")) + " " + str(c.get("text", ""))
        blob = raw_blob.lower()
        if any(t in blob for t in low):
            hits.append({"entity": ent, "claim_id": c.get("claim_id"), "status": c.get("status", "current"),
                         "recorded_utc": c.get("recorded_utc"), "text": re.sub(r"\s+", " ", str(c.get("text", "")))[:350]})
            hits[-1]["_refs"] = DOC_ID_RE.findall(raw_blob)
            entities.append(ent)
            repos.update(REPO_RE.findall(raw_blob))
    hits.sort(key=lambda x: x.get("recorded_utc") or "", reverse=True)
    selected = hits[:8]
    references = sorted({ref for hit in selected for ref in hit.pop("_refs", [])})
    return {"entities": list(dict.fromkeys(entities))[:20], "items": selected, "referenced_document_ids": references, "named_repos": sorted(repos)}


def collect_chats(terms: list[str], since: str, data_dir=None) -> dict:
    thoth_code.use()
    from thoth.chat_memory import search
    out = search.grouped_chats(terms, since, data_dir=data_dir)
    status = search.status(data_dir)
    out["stale"] = status["stale"]
    return out


def collect_documents(terms: list[str], since: str, referenced: set[str] | None = None) -> dict:
    dm, files = _drive_module(), {}
    safe = [term.replace("'", "\\'") for term in terms]
    queries = ["trashed=false and (" + " or ".join(f"fullText contains '{t}'" for t in safe) + ")",
               f"trashed=false and name contains '{safe[0]}'"]
    for qi, q in enumerate(queries):
        for f in dm.google().list(q, 40, "modifiedTime desc"):
            if (f.get("modifiedTime") or "") >= since:
                old = files.get(f["id"], {})
                files[f["id"]] = {**f, "referenced_by": old.get("referenced_by", []),
                                  "name_match": old.get("name_match", False) or qi == 1}
    # Topic-named documents are small in number and often serve as concept maps.
    # Follow their explicit Google-document links so a manuscript without the
    # topic token in its own body is still surfaced.
    discovered = set(referenced or set())
    topic_maps = sorted((f for f in files.values() if f.get("mimeType") == "application/vnd.google-apps.document"
                         and any(t.casefold() in (f.get("name") or "").casefold() for t in terms)
                         and "00_current" not in (f.get("name") or "").lower()),
                        key=lambda f: f.get("modifiedTime", ""), reverse=True)[:MAX_TOPIC_MAPS]
    local = threading.local()

    def client():
        if not hasattr(local, "g"):
            local.g = dm.Google() if hasattr(dm, "Google") else dm.google()
        return local.g

    def links(f):
        try:
            return DOC_ID_RE.findall(_read_doc(dm, f["id"], 12000, client()))
        except Exception:
            return []

    def meta(fid):
        try:
            return client().meta(fid)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        from_maps = {fid for ids in pool.map(links, topic_maps) for fid in ids}
        wanted = list(from_maps) + [x for x in discovered if x not in from_maps][:MAX_REFERENCED]
        for fid, f in zip(wanted, pool.map(meta, wanted)):
            if not f or (f.get("modifiedTime") or "") < since:
                continue
            row = files.setdefault(fid, {**f, "referenced_by": [], "name_match": False})
            row["referenced_by"].append("topic-doc" if fid in from_maps else "anchor/claims/chats")
    for f in files.values():
        f["name_match"] = any(t.casefold() in (f.get("name") or "").casefold() for t in terms)
    # documents the topic's own maps point to and topic-named documents first; then other references
    rows = sorted((f for f in files.values() if (f.get("name") or "").rsplit(".", 1)[-1].lower() not in ("png", "svg", "html", "json")),
                  key=lambda f: ("topic-doc" in (f.get("referenced_by") or []) or f["name_match"], f.get("modifiedTime", "")),
                  reverse=True)[:12]
    items = [{"name": f.get("name"), "id": f["id"], "link": f"https://drive.google.com/open?id={f['id']}",
                       "modifiedTime": f.get("modifiedTime"), "referenced_by": f.get("referenced_by") or None} for f in rows]
    docs = [i for i, f in zip(items, rows) if f.get("mimeType") == "application/vnd.google-apps.document"][:MAX_COMMENTED]
    with ThreadPoolExecutor(max_workers=MAX_COMMENTED) as pool:
        for item, found in zip(docs, pool.map(lambda i: _open_comments(client, i["id"], since), docs)):
            if found:
                item["comments"] = found
    return {"items": items}


def _open_comments(client, file_id: str, since: str) -> dict | None:
    """Open comment threads touched after `since`: who waits for an answer in the document itself."""
    try:
        api, threads, token = client().drive(), [], None
        for _ in range(5):
            page = api.comments().list(fileId=file_id, pageSize=100, pageToken=token, startModifiedTime=since,
                                       fields="nextPageToken,comments(author/displayName,modifiedTime,resolved,deleted,"
                                              "content,replies(author/displayName,deleted))").execute()
            threads += page.get("comments") or []
            token = page.get("nextPageToken")
            if not token:
                break
    except Exception as e:  # noqa: BLE001 - said aloud, not hidden: "no comments" and "could not read" differ
        return {"error": type(e).__name__}
    live = [c for c in threads if not c.get("resolved") and not c.get("deleted")]
    if not live:
        return None
    by: dict[str, dict] = {}
    for c in live:
        row = by.setdefault((c.get("author") or {}).get("displayName") or "?", {"open": 0, "unanswered": 0, "latest": ""})
        row["open"] += 1
        row["unanswered"] += not any(not r.get("deleted") for r in c.get("replies") or [])
        row["latest"] = max(row["latest"], c.get("modifiedTime") or "")
    last = sorted(live, key=lambda c: c.get("modifiedTime") or "", reverse=True)[:3]
    return {"open_since": since[:10], "by_author": by, "latest": [re.sub(r"\s+", " ", c.get("content") or "")[:160] for c in last]}


def collect_repos(terms: list[str], since: str, named: set[str] | None = None) -> dict:
    roots, seen, candidates = [Path(x) for x in PROJECT_ROOTS], set(), []
    for base in roots:
        if not base.is_dir():
            continue
        for repo in base.iterdir():
            try:
                real = str(repo.resolve()).lower()
            except OSError:
                continue
            if real in seen or not (repo / ".git").exists():
                continue
            seen.add(real)
            candidates.append(repo)
    # whole words: "J3" must not match inside an identifier or a path fragment like "abj3x"
    word = re.compile("|".join(rf"(?<![\w]){re.escape(t)}(?![\w])" for t in terms), re.I)
    named = {n.casefold() for n in (named or set())}

    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=3).stdout

    def inspect(repo):
        try:
            out = git(repo, "log", f"--since={since}", "--date=short", "--pretty=%x00%h %ad %s", "--name-only", "-n", "100")
            hits = [c.splitlines()[0][:160] for c in out.split("\x00")[1:] if word.search(c)]
            in_claims = repo.name.casefold() in named
            if not hits and not in_claims and not word.search(repo.name):
                return None
            return {"repo": str(repo), "branch": git(repo, "branch", "--show-current").strip(),
                    "dirty": bool(git(repo, "status", "--porcelain")), "matching_commits": len(hits),
                    "named_in_claims": in_claims, "commits": hits[:3]}
        except (OSError, subprocess.TimeoutExpired):
            return None

    with ThreadPoolExecutor(max_workers=16) as pool:
        rows = [row for row in pool.map(inspect, candidates) if row]
    rows.sort(key=lambda r: (bool(word.search(Path(r["repo"]).name)),
                             r["named_in_claims"] and r["matching_commits"] > 0, r["matching_commits"]), reverse=True)
    return {"items": rows[:6]}


def _line_fields(text: str) -> dict:
    """Parse `название | темы | о чём | состояние | где | дата` from a work-line claim."""
    keys = {"название": "name", "темы": "topics", "о чём": "about", "о чем": "about",
            "состояние": "state", "где": "where", "дата": "date"}
    out: dict[str, str] = {}
    for part in str(text).split("|"):
        key, sep, value = part.partition(":")
        key, value = keys.get(key.strip().casefold()), re.sub(r"\s+", " ", value).strip()
        if sep and key and value:
            out[key] = value
    return out


def registry_lines() -> list[dict]:
    """Work lines from Proteus: every project/subject entity plus any entity carrying a `work-line` claim."""
    if not WORLD.is_dir():
        raise FileNotFoundError(WORLD)
    rows = []
    for ent in WORLD.iterdir():
        try:
            identity = json.loads((ent / "identity.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        display = str(identity.get("display_name") or identity.get("name") or ent.name)
        if display.startswith("SUPERSEDED"):
            continue
        described, moved = [], ""
        try:
            lines = (ent / "claims.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                claim = json.loads(line)
                recorded = str(claim.get("recorded_utc") or "")
                if str(claim.get("topic") or "").startswith(LINE_TOPIC):
                    if claim.get("status") not in ("superseded", "historical"):
                        described.append((recorded, str(claim.get("text") or "")))
                else:  # writing the registry row itself is not movement of the line
                    moved = max(moved, recorded[:10])
            except (ValueError, AttributeError):
                continue
        if not described and not ent.name.startswith(LINE_KINDS):
            continue
        fields = _line_fields(max(described)[1]) if described else {}
        fields.setdefault("name", re.split(r" — | \(", display)[0].strip())
        fields["date"] = max(moved, fields.get("date", ""))
        rows.append(fields)
    return sorted(rows, key=lambda r: (r["date"], r["name"]), reverse=True)


def _render_line(row: dict, about_chars: int, with_where: bool, with_date: bool = True) -> str:
    about = row.get("about", "")
    if not about_chars:
        about = ""
    elif len(about) > about_chars:
        about = about[:about_chars - 1].rstrip() + "…"
    topics = row.get("topics", "")
    text = (row["name"] + (f" — {about}" if about else "")
            + (f" [темы: {topics}]" if topics else ""))
    extra = [row.get("where") if with_where else "", row.get("date", "")[5:] if with_date else ""]
    return " · ".join([text, *(x for x in extra if x)])


def _registry_result(base: dict) -> dict:
    try:
        rows = registry_lines()
    except Exception as e:  # noqa: BLE001 - an unreadable world is said aloud, never an empty registry
        return {**base, "ok": False, "error": f"registry: {type(e).__name__}: {e}"}
    result = {**base, "totals": {"lines": len(rows), "without_about": sum(not r.get("about") for r in rows)},
              "format": "название — о чём [темы: …] · где · когда двигалась (ММ-ДД); что не влезло в потолок, опущено",
              "next": "Просмотри ВЕСЬ список. Назови главные подходящие линии (обычно 3-7), затем отдельной короткой "
                      "строкой «ещё касаются» перечисли все остальные подходящие. Проверяй каждую строку; сомневаешься — включай в «ещё касаются». Спроси, куда идти. До выбора не "
                      "читай чаты и документы. Выбранную открой: executor_topic_enter(topic=<название>, mode=narrow)."}
    # Lines and topics are immutable. To fit the wire budget, discard location,
    # then date, and only then shorten the description.
    for about_chars, with_where, with_date in (
            (90, True, True), (90, False, True), (90, False, False),
            (60, False, False), (40, False, False), (0, False, False)):
        result["lines"] = [_render_line(r, about_chars, with_where, with_date) for r in rows]
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= REGISTRY_BYTES:
            return result
    # still over: drop the last (narrowest) topics, never a line
    for keep in range(7, 0, -1):
        result["lines"] = [_render_line({**r, "topics": ", ".join(r.get("topics", "").split(", ")[:keep])},
                                        0, False, False) for r in rows]
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= REGISTRY_BYTES:
            return result
    result["gaps"] = result["gaps"] + ["registry is over its size cap"]
    return result


def _known_line(topic: str) -> str:
    """Why `topic` names one concrete work (narrow entry); empty when it may be a broad theme."""
    if _proteus_entities_and_aliases([topic])[0]:
        return "topic is the name or alias of a Proteus entity"
    wanted = topic.casefold()
    for row in registry_lines() if WORLD.is_dir() else []:
        if wanted in (part.strip() for part in row["name"].casefold().split("/")):
            return "topic is the name of a registry line"
    if not re.search(r'[\\/:*?"<>|.]', topic) and any((Path(base) / topic / ".git").exists() for base in PROJECT_ROOTS):
        return "topic is a repository folder"
    return ""


def _refs(*values: Any) -> set[str]:
    return set(DOC_ID_RE.findall(json.dumps(values, ensure_ascii=False)))


def _fit(result: dict, max_chars: int) -> dict:
    cut = []
    while len(json.dumps(result, ensure_ascii=False)) > max_chars:
        changed = False
        for section, key in (("chats", "mentions"), ("claims", "items"), ("repos", "items"),
                             ("chats", "chats"), ("documents", "items")):
            seq = result.get(section, {}).get(key)
            if isinstance(seq, list) and len(seq) > 1:
                if section == "chats" and key == "chats":
                    item = next((x for x in reversed(seq) if any((x.get("tail") or {}).values())), None)
                    if item:
                        item["tail"] = {"user": "", "assistant": ""}
                        cut.append("chats.chats.tail"); changed = True; break
                    continue
                if section == "claims" and len(seq) <= 4:
                    continue
                seq.pop(); cut.append(f"{section}.{key}"); changed = True; break
        if not changed:
            current = result.get("anchor", {}).get("current")
            if isinstance(current, dict) and "text" in current:
                current.pop("text", None); cut.append("anchor.current.text"); continue
            # Last-resort bounded representation: preserve section errors and the
            # most useful item, but never violate the public serialized limit.
            for section in ("claims", "chats", "documents", "repos"):
                value = result.get(section)
                if isinstance(value, dict):
                    for key, val in list(value.items()):
                        if isinstance(val, list) and val:
                            value[key] = val[:1]
            if len(json.dumps(result, ensure_ascii=False)) > max_chars:
                result["gaps"] = result.get("gaps", []) + ["output fields shortened to max_chars"]
                for section in ("claims", "chats", "documents", "repos"):
                    if isinstance(result.get(section), dict) and "error" not in result[section]:
                        result[section] = {"truncated": True}
            break
    if cut:
        result["truncated"] = sorted(set(cut))
    return result


def _narrow_topic_enter(topic: str, aliases: list[str] | None = None, since: str = "", max_chars: int = 22000,
                        *, collectors: dict[str, Any] | None = None, mode_reason: str = "explicit mode=narrow",
                        deadline: float | None = None) -> dict:
    if not topic or not topic.strip():
        return {"ok": False, "error": "topic must be non-empty"}
    deadline = deadline or time.monotonic() + BUDGET_S
    terms, gaps = _terms(topic, aliases), []
    resolved_entities, proteus_aliases = _proteus_entities_and_aliases(terms)
    terms = list(dict.fromkeys([*terms, *proteus_aliases]))
    out: dict[str, Any] = {"ok": True, "topic": PREFIX_RE.sub("", topic).strip(), "terms": terms, "gaps": gaps,
                           "mode": "narrow", "mode_reason": mode_reason}
    custom = collectors or {}
    # Anchor establishes the implicit date. Doing it first avoids querying the
    # expensive chat/repository sources twice (once for 30 days, then again for
    # the anchor date).
    try:
        out["anchor"] = custom.get("anchor", lambda: collect_anchor(terms))()
    except Exception as e:
        out["anchor"] = {"error": f"{type(e).__name__}: {e}"}; gaps.append(f"anchor: {type(e).__name__}")
    anchor_time = ((out.get("anchor") or {}).get("current") or {}).get("modifiedTime")
    effective_since = since or anchor_time or (datetime.now(timezone.utc)-timedelta(days=30)).date().isoformat()
    out["since"] = {"value": effective_since, "source": "argument" if since else ("anchor.modifiedTime" if anchor_time else "default_30_days")}
    funcs = {"claims": lambda: collect_claims(terms), "chats": lambda: collect_chats(terms, effective_since),
             "repos": lambda: collect_repos(terms, effective_since, set(claims_future.result().get("named_repos") or []))}
    funcs.update({k: v for k, v in custom.items() if k in funcs})
    pool = ThreadPoolExecutor(max_workers=4)

    def take(name, fut):
        try:
            out[name] = fut.result(timeout=max(0.2, deadline - time.monotonic()))
        except TimeoutError:
            out[name] = {"error": "section timeout"}; gaps.append(f"{name}: timeout")
        except Exception as e:
            out[name] = {"error": f"{type(e).__name__}: {e}"}; gaps.append(f"{name}: {type(e).__name__}")

    try:
        claims_future = pool.submit(funcs["claims"])  # repos waits for it: claims name the topic's repositories
        chats_future = pool.submit(funcs["chats"])
        repos_future = pool.submit(funcs["repos"])
        take("claims", claims_future)
        take("chats", chats_future)
        referenced = _refs(out.get("anchor"), out.get("claims"), out.get("chats"))
        collect = custom.get("documents", lambda: collect_documents(terms, effective_since, referenced))
        docs_future = pool.submit(collect)  # does not wait for repos: the whole call must fit the facade's budget
        take("documents", docs_future)
        take("repos", repos_future)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if isinstance(out.get("claims"), dict):
        out["claims"].pop("named_repos", None)
        out["claims"]["entities"] = list(dict.fromkeys([*resolved_entities, *(out["claims"].get("entities") or [])]))
    chats = (out.get("chats") or {}).get("chats") or []
    docs = (out.get("documents") or {}).get("items") or []
    out["where_stopped"] = {"work_lines": [{"title": c.get("title"), "tail": c.get("tail"), "get": c.get("get")} for c in chats[:3]],
                            "latest_document": docs[0] if docs else None,
                            "next": "Read the listed chat tails with executor_chat_get, then inspect the latest document state."}
    return _fit(out, max(2000, min(int(max_chars), 50000)))


def topic_enter(topic: str, aliases: list[str] | None = None, since: str = "", max_chars: int = 22000,
                mode: str = "auto", *, collectors: dict[str, Any] | None = None) -> dict:
    if not topic or not topic.strip():
        return {"ok": False, "error": "topic must be non-empty", "mode": mode, "mode_reason": "invalid empty topic"}
    if mode not in ("auto", "narrow", "registry", "map"):
        return {"ok": False, "error": "mode must be auto, narrow or registry", "mode": mode,
                "mode_reason": "invalid mode argument"}
    if mode == "narrow":
        return _narrow_topic_enter(topic, aliases, since, max_chars, collectors=collectors)
    clean = PREFIX_RE.sub("", topic).strip()
    base = {"ok": True, "topic": clean, "mode": "registry", "mode_reason": f"explicit mode={mode}", "gaps": []}
    if mode != "auto":
        return _registry_result(base)
    deadline = time.monotonic() + BUDGET_S
    custom = dict(collectors or {})
    reason = _known_line(clean)
    if not reason:
        # a CURRENT document named after the topic is the other sign of one concrete work
        terms = _terms(topic, aliases)
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            anchor = pool.submit(custom.get("anchor", lambda: collect_anchor(terms))).result(timeout=BUDGET_S)
        except Exception as e:  # noqa: BLE001
            anchor, base["gaps"] = {}, [f"anchor: {type(e).__name__}"]
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if anchor.get("current"):
            reason, custom["anchor"] = "00_CURRENT title matches", lambda: anchor
    if reason:
        return _narrow_topic_enter(topic, aliases, since, max_chars, collectors=custom, mode_reason=reason,
                                   deadline=deadline)
    base["mode_reason"] = "topic names no line, repository or 00_CURRENT document"
    return _registry_result(base)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    p = argparse.ArgumentParser(); p.add_argument("topic"); p.add_argument("--alias", action="append", default=[])
    p.add_argument("--since", default=""); p.add_argument("--max-chars", type=int, default=22000)
    p.add_argument("--mode", choices=("auto", "narrow", "registry", "map"), default="auto")
    a = p.parse_args(); print(json.dumps(topic_enter(a.topic, a.alias, a.since, a.max_chars, a.mode), ensure_ascii=False,
                                        separators=(",", ":"))); return 0


if __name__ == "__main__":
    raise SystemExit(main())
