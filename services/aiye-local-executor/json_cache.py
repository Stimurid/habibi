"""Parsed files remembered while they stay unchanged (2026-12-25).

The supervisor loop and the dashboard snapshot read the same job, order and plan files over and over: with 588 job folders and 1063 orders
that alone kept more than half a core busy. A file is parsed again only when its id, mtime or size changes; every caller gets its own copy,
so changing the result never leaks into anybody else's.
"""
from __future__ import annotations

import contextlib
import json
import os
import pickle
import threading
import time
import zlib
from typing import Any, Callable, Iterator

MAX_TOTAL_BYTES = 96 * 1024 * 1024
MAX_ENTRY_BYTES = 2 * 1024 * 1024
RACY_NS = 200_000_000          # a file written this recently may change again within the same clock tick: read it, do not remember it

_entries: dict[tuple[str, str], list] = {}      # (kind, path) -> [signature, pickled value, last use]
_total = 0
_lock = threading.Lock()
_held = threading.local()      # .seen: {path: signature or None} while this thread is inside snapshot()

RECHECK_PASSES = 20


@contextlib.contextmanager
def snapshot() -> Iterator[None]:
    """Inside the block this thread looks at each file once: several views built from the same job files agree, and a file is not stat'ed by each
    of them (2026-12-25: a stat cost ~0.2 ms on the busy laptop, a dashboard snapshot made ~20 thousand). Do not write and re-read files inside."""
    if getattr(_held, "seen", None) is not None:
        yield
        return
    _held.seen = {}
    try:
        yield
    finally:
        _held.seen = None


def recheck_turn(name: str, pass_no: int) -> bool:
    """For long-settled items: True on one pass out of RECHECK_PASSES, spread evenly by name."""
    return zlib.crc32(name.encode("utf-8")) % RECHECK_PASSES == pass_no % RECHECK_PASSES


def _signature(path: str) -> tuple[int, int, int]:
    seen = getattr(_held, "seen", None)
    if seen is not None and path in seen:
        if seen[path] is None:
            raise FileNotFoundError(path)
        return seen[path]
    try:
        st = os.stat(path)
    except FileNotFoundError:
        if seen is not None:
            seen[path] = None
        raise
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    if seen is not None:
        seen[path] = sig
    return sig


def _forget(key: tuple[str, str]) -> None:
    global _total
    with _lock:
        old = _entries.pop(key, None)
        if old:
            _total -= len(old[1])


def _remember(key: tuple[str, str], sig: tuple[int, int, int], blob: bytes) -> None:
    global _total
    with _lock:
        old = _entries.pop(key, None)
        if old:
            _total -= len(old[1])
        _entries[key] = [sig, blob, time.monotonic()]
        _total += len(blob)
        if _total > MAX_TOTAL_BYTES:            # drop the longest unused until a quarter is free
            for k in sorted(_entries, key=lambda k: _entries[k][2]):
                if _total <= MAX_TOTAL_BYTES * 3 // 4:
                    break
                _total -= len(_entries.pop(k)[1])


def derived(path: Any, kind: str, parse: Callable[[bytes], Any]) -> Any:
    """parse(content of the file), remembered under `kind` until the file changes. Errors go to the caller and are not remembered."""
    key = (kind, os.fspath(path))
    try:
        sig = _signature(key[1])                # before the read: a write in between shows up on the next call
    except OSError:
        _forget(key)
        raise
    hit = _entries.get(key)
    if hit is not None and hit[0] == sig:
        hit[2] = time.monotonic()
        return pickle.loads(hit[1])
    with open(key[1], "rb") as handle:
        value = parse(handle.read())
    if time.time_ns() - sig[1] > RACY_NS:
        blob = pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
        if len(blob) <= MAX_ENTRY_BYTES:
            _remember(key, sig, blob)
    return value


def _parse_json(data: bytes) -> Any:
    # utf-8-sig: callers on Windows PowerShell 5.1 write JSON with a BOM (see executor.json_read)
    return json.loads(data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"))


def read(path: Any) -> Any:
    """The parsed JSON file; raises what reading and parsing it raises."""
    return derived(path, "json", _parse_json)
