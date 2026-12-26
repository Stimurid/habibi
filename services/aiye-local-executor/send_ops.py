"""One stable key per delivery operation (HUB-RELAY-DELIVERY-001, handoff of 13.12.2026).

A send is an OPERATION, not a message. The caller (usually a chat that lost the reply) may repeat the same
command after the browser queue has already taken it. The repeat must return the receipt of the FIRST attempt
and must not queue a second command: one command, at most one new user turn.

The hub keeps one small record per operation key under a collision-free SHA-256 filename in
``<root>/chat-send-ops/``::

    {schema, op_key, chat, text_sha, text_len, state, delivery_id, result, created_at, expires_at, keep_until}

The text itself is never stored - only its length and a short sha of it. The record is written BEFORE the
command goes to the browser queue, so a crash between the queue and the answer leaves a record that says
"the command may be in the queue" instead of a silent second send.

Three outcomes, told apart explicitly:

  * a NEW operation      - the record did not exist, the command is queued (status NEW);
  * a REPLAY of an old one - the same delivery_id and the current state of that delivery (status REPLAYED),
    no second command;
  * a CONFLICT           - the same key with another chat or another text: nothing is sent (status CONFLICT).

The browser queue keeps a delivery 30 min (the bridge's own TTL); the receipt is kept a day, so a late repeat
still finds the original id and outcome.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

SCHEMA = "hydra.hub.chat_send_op.v1"
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,120}")
TTL_S = 30 * 60            # the browser queue keeps a delivery 30 min (the bridge's own TTL)
KEEP_S = 24 * 3600         # the receipt is kept a day, so a late repeat still finds the old id and outcome
STATE_INTENT = "ENQUEUING"   # written before the command is queued; the delivery id is not known yet
STATE_QUEUED = "QUEUED"      # the queue took the command; the delivery id is known
STATE_DONE = "DONE"          # the outcome is known and final
STATUS_NEW = "NEW"
STATUS_REPLAY = "REPLAYED"
STATUS_CONFLICT = "CONFLICT"
# Bridge refusals: the command was NOT taken, so the key may be used again. A transport failure is not a
# refusal (the queue may have taken the command before the answer was lost) - the record stays.
REFUSALS = frozenset({"UZDA_OP", "UZDA_ARGS_TOO_LARGE", "CLIENT_ID", "DELIVERY_INVALID", "TOO_MANY_PENDING",
                       "TAB_CONVERSATION_ID", "DELIVERY_UNAVAILABLE", "RESULT_TOO_LARGE", "JSON_INVALID"})


def key_ok(key: str) -> bool:
    """The key is one token: 1-120 chars of A-Z a-z 0-9 . _ : - (the same shape file_edit uses)."""
    return bool(KEY_RE.fullmatch(key or ""))


def text_sha(text: str) -> str:
    """A short fingerprint of the text: enough to recognise the same message, too short to read it."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def ops_dir(root: Path) -> Path:
    return Path(root) / "chat-send-ops"


def _key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def path_for(root: Path, key: str) -> Path:
    """Collision-free on-disk name; the key itself remains inside the receipt for verification."""
    return ops_dir(root) / ("op-" + _key_digest(key) + ".json")


def _legacy_path_for(root: Path, key: str) -> Path:
    """Path used by the first candidate. Read only when its embedded key is an exact match."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", key)
    return ops_dir(root) / (safe + ".json")


def _read_exact(path: Path, key: str) -> dict[str, Any] | None:
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return (rec if isinstance(rec, dict) and rec.get("schema") == SCHEMA
            and rec.get("op_key") == key else None)


def load(root: Path, key: str) -> dict[str, Any] | None:
    """The record of this operation, or None (unknown key, unreadable file, foreign schema)."""
    if not key:
        return None
    return _read_exact(path_for(root, key), key) or _read_exact(_legacy_path_for(root, key), key)


def _save_unlocked(root: Path, rec: dict[str, Any]) -> None:
    d = ops_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    p = path_for(root, str(rec.get("op_key") or ""))
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def save(root: Path, rec: dict[str, Any]) -> None:
    key = str(rec.get("op_key") or "")
    lock = _acquire_key_lock(root, key)
    try:
        _save_unlocked(root, rec)
    finally:
        try:
            lock.rmdir()
        except OSError:
            pass


def release_refused(root: Path, key: str, delivery: str) -> bool:
    """Retire only the observed delivery, never a newer concurrent claim."""
    lock = _acquire_key_lock(root, key)
    try:
        current = load(root, key)
        if not current or not delivery or current.get("delivery_id") != delivery:
            return False
        drop(root, key)
        return not load(root, key)
    finally:
        lock.rmdir()


def drop(root: Path, key: str) -> None:
    """Forget the operation (only when the queue refused it: it never started)."""
    if not key:
        return
    for p in (path_for(root, key), _legacy_path_for(root, key)):
        try:
            if p == path_for(root, key) or _read_exact(p, key):
                p.unlink()
        except OSError:
            pass


def _lock_path(root: Path, key: str) -> Path:
    return ops_dir(root) / (".lock-" + _key_digest(key))


def _acquire_key_lock(root: Path, key: str, timeout_s: float = 10.0) -> Path:
    """Atomic across threads and processes. Locks are held only for one receipt read/write."""
    d = ops_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    lock = _lock_path(root, key)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            lock.mkdir()
            return lock
        except PermissionError:
            # Windows: mkdir of a directory another thread is deleting right now raises WinError 5, not FileExistsError
            # (seen in test_chat_send_levels under load, 2026-12-20). It is contention: wait and retry.
            if time.monotonic() >= deadline:
                raise TimeoutError(f"operation key lock timed out: {key}")
            time.sleep(0.01)
            continue
        except FileExistsError:
            try:
                stale = time.time() - lock.stat().st_mtime > 30.0
            except OSError:
                stale = False
            if stale:
                try:
                    lock.rmdir()
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"operation key lock timed out: {key}")
            time.sleep(0.01)


def begin_once(root: Path, key: str, chat: str, tsha: str, tlen: int,
               now: float) -> tuple[dict[str, Any], bool]:
    """Atomically claim ``key``. Returns (record, created_by_this_call)."""
    lock = _acquire_key_lock(root, key)
    try:
        previous = load(root, key)
        if previous:
            return previous, False
        rec = _new_record(key, chat, tsha, tlen, now)
        _save_unlocked(root, rec)
        return rec, True
    finally:
        try:
            lock.rmdir()
        except OSError:
            pass


def _new_record(key: str, chat: str, tsha: str, tlen: int, now: float) -> dict[str, Any]:
    return {"schema": SCHEMA, "op_key": key, "chat": chat, "text_sha": tsha, "text_len": int(tlen),
           "state": STATE_INTENT, "delivery_id": None, "result": None, "client_id": None,
           "created_at": float(now), "expires_at": float(now) + TTL_S, "keep_until": float(now) + KEEP_S}


def begin(root: Path, key: str, chat: str, tsha: str, tlen: int, now: float) -> dict[str, Any]:
    """Write the INTENT before the command is queued: a crash between the two leaves a record without an id."""
    rec = _new_record(key, chat, tsha, tlen, now)
    save(root, rec)
    return rec


def with_delivery(rec: dict[str, Any], delivery_id: str, client_id: str = "") -> dict[str, Any]:
    out = dict(rec)
    out["delivery_id"] = delivery_id
    out["state"] = STATE_QUEUED
    if client_id:
        out["client_id"] = client_id
    return out


def with_result(rec: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    out["result"] = result
    out["state"] = STATE_DONE
    return out


def expired(rec: dict[str, Any], now: float) -> bool:
    """Past the queue's own TTL: the delivery is over, but its id and outcome are kept."""
    return float(now) > float(rec.get("expires_at") or 0)


def is_refusal(code: Any) -> bool:
    """True when the bridge refused the command (it was NOT taken): the key may be used again."""
    c = str(code or "")
    return c in REFUSALS or c.startswith("BRIDGE_HTTP_4")


def prune(root: Path, now: float) -> int:
    """Delete receipts past their keep time. Returns how many were removed."""
    d = ops_dir(root)
    if not d.is_dir():
        return 0
    n = 0
    for p in d.glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if float(now) > float(rec.get("keep_until") or 0):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    return n
