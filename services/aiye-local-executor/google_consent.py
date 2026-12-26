"""Google write-consent for the owner widget («Вход Google (запись Drive)», owner 2026-12-25).

token-write.json (services/drive-fetch, scopes documents+drive) is the Docs/Drive WRITE token. When Google answers its refresh with
invalid_grant the owner has to consent again (`python drive_mcp.py --consent-write`: browser, the owner picks the account and presses Allow).
This module (a) checks the token read-only (refresh in memory, the file is never written), (b) starts that command on request and follows it,
(c) derives the widget card. Passwords and codes never pass here; a captcha / «unverified app» page is the owner's, nothing is bypassed.
The old token file is replaced only by drive_mcp.consent_write, after a successful consent, through a temp file + os.replace.
State: <root>/google_consent.json = {state: idle|waiting|done|refused, started, finished, note}.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CARD_ID = "login:google-write"
CHECK_EVERY_S = 600            # read-only refresh at most this often
CONSENT_TIMEOUT_S = 300        # the owner has 5 minutes in the browser
DONE_SHOW_S = 120              # «готово» stays on the card this long
DRIVE_FETCH = Path(__file__).resolve().parent.parent / "drive-fetch"
SCOPES = ["https://www.googleapis.com/auth/documents", "https://www.googleapis.com/auth/drive"]
HINT = ("Откроется браузер: выбери аккаунт и нажми «Разрешить». Если приложение Google в режиме Testing, токен живёт 7 дней; "
        "статус «In production» проверяет владелец в Cloud Console.")

CLAIM_TEXT = ("Токен записи Drive/Docs (token-write.json) выдан заново через виджет: владелец прошёл согласие, refresh проверен. "
              "Если приложение Google в режиме Testing, токен живёт 7 дней (статус публикации проверяет владелец в Cloud Console).")
_lock = threading.Lock()
_proc: dict[str, Any] = {"p": None}
_check: dict[str, Any] = {"at": 0.0, "status": "unknown", "busy": False}


def _file(root: Path) -> Path:
    return Path(root) / "google_consent.json"


def _read(root: Path) -> dict[str, Any]:
    try:
        v = json.loads(_file(root).read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(root: Path, rec: dict[str, Any]) -> None:
    f = _file(root)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, f)


def _now() -> float:
    return time.time()


def _iso(t: float | None = None) -> str:
    return datetime.fromtimestamp(t or _now(), timezone.utc).isoformat(timespec="seconds")


def probe_token(token_file: Path | None = None) -> str:
    """Read-only: refresh in memory. ok | invalid (invalid_grant / no refresh token) | missing | unknown (network, library: no card)."""
    f = token_file or (DRIVE_FETCH / "token-write.json")
    if not f.exists():
        return "missing"
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        creds = Credentials.from_authorized_user_file(str(f), SCOPES)
        if not creds.refresh_token:
            return "invalid"
        try:
            creds.refresh(Request())
        except RefreshError as exc:
            return "invalid" if "invalid_grant" in str(exc) else "unknown"
        return "ok"
    except Exception:  # noqa: BLE001
        return "unknown"


def token_status(force: bool = False) -> str:
    """Cached. force=True checks now (after a consent); otherwise the refresh runs in a background thread so a card read never waits on Google."""
    if force:
        st = probe_token()
        with _lock:
            _check.update(at=_now(), status=st, busy=False)
        return st
    with _lock:
        if _now() - _check["at"] >= CHECK_EVERY_S and not _check["busy"]:
            _check["busy"] = True

            def work() -> None:
                st = probe_token()
                with _lock:
                    _check.update(at=_now(), status=st, busy=False)
            threading.Thread(target=work, daemon=True).start()
        return _check["status"]


def _claim(note: str) -> None:
    exe = shutil.which("claim")
    if not exe:
        return
    day = datetime.now().strftime("%Y%m%d")
    try:
        subprocess.run([exe, "--entity", "entity.service.aiye_local_executor", "--topic", f"drive-write-token-reissued-{day}", "--text", note,
                        "--source", "owner widget (google_consent.py)", "--observer", "aiye-hub"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


def start(root: Path, cmd: list[str] | None = None) -> dict[str, Any]:
    """Launch the consent command (browser opens for the owner). One at a time."""
    root = Path(root)
    with _lock:
        p = _proc["p"]
        if p is not None and p.poll() is None:
            return {"state": "waiting"}
        argv = cmd or [sys.executable, str(DRIVE_FETCH / "drive_mcp.py"), "--consent-write"]
        env = {**os.environ, "PYTHONUTF8": "1"}
        try:
            _proc["p"] = subprocess.Popen(argv, cwd=str(DRIVE_FETCH), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            rec = {"state": "refused", "started": _iso(), "finished": _iso(), "note": f"не удалось запустить: {exc}"[:160]}
            _write(root, rec)
            return rec
        rec = {"state": "waiting", "started": _iso(), "finished": "", "note": ""}
        _write(root, rec)
        return rec


def cancel(root: Path) -> dict[str, Any]:
    with _lock:
        p = _proc["p"]
        if p is not None and p.poll() is None:
            p.terminate()
        _proc["p"] = None
    rec = {"state": "refused", "started": _read(root).get("started", ""), "finished": _iso(), "note": "отменено; старый токен не тронут"}
    _write(root, rec)
    return rec


def state(root: Path, verify=None) -> dict[str, Any]:
    """Follow a running consent; settle it when the process ends or the time is up. verify() -> token status after success (tests inject)."""
    root = Path(root)
    rec = _read(root) or {"state": "idle"}
    if rec.get("state") != "waiting":
        return rec
    with _lock:
        p = _proc["p"]
    started = _parse_ts(rec.get("started"))
    if p is None:                                   # hub restarted while waiting: the process handle is gone, but the consent may have finished meanwhile
        tf = DRIVE_FETCH / "token-write.json"
        fresh = started is not None and tf.exists() and tf.stat().st_mtime >= started
        if fresh and (verify or (lambda: token_status(force=True)))() == "ok":
            rec = {**rec, "state": "done", "finished": _iso(), "note": "новый токен проверен обновлением (хаб перезапускался во время согласия)"}
            _write(root, rec)
            _claim(CLAIM_TEXT)
            return rec
        rec = {**rec, "state": "refused", "finished": _iso(), "note": "связь с окном согласия потеряна (хаб перезапускался); старый токен не тронут"}
        _write(root, rec)
        return rec
    rc = p.poll()
    if rc is None:
        if started and _now() - started > CONSENT_TIMEOUT_S:
            p.terminate()
            rec = {**rec, "state": "refused", "finished": _iso(), "note": "время вышло (5 мин); старый токен не тронут"}
            _write(root, rec)
        return rec
    with _lock:
        _proc["p"] = None
    if rc != 0:
        rec = {**rec, "state": "refused", "finished": _iso(), "note": "согласие не получено (окно закрыто или доступ не разрешён); старый токен не тронут"}
        _write(root, rec)
        return rec
    ok = (verify or (lambda: token_status(force=True)))() == "ok"
    if ok:
        rec = {**rec, "state": "done", "finished": _iso(), "note": "новый токен проверен обновлением"}
        _claim(CLAIM_TEXT)
    else:
        rec = {**rec, "state": "refused", "finished": _iso(), "note": "согласие прошло, но обновление токена не удалось; проверь приложение в Cloud Console"}
    _write(root, rec)
    return rec


def _parse_ts(s: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return None


def card(root: Path) -> dict[str, Any] | None:
    """The widget card or None. Order: waiting > done (2 min) > refused (until the token is fine) > needs login (token invalid)."""
    rec = state(root)
    base = {"id": CARD_ID, "kind": "login", "source": "google-write", "title": "Google: запись Drive", "since": "",
            "open": {"type": "none", "match": "", "url": ""}}
    st = rec.get("state")
    if st == "waiting":
        return {**base, "do": "Жду согласия в браузере…", "why": "Выбери аккаунт и нажми «Разрешить». Закроешь окно: старый токен останется как был.",
                "severity": "blocks_work", "consent": "waiting"}
    fin = _parse_ts(rec.get("finished"))
    if st == "done" and fin and _now() - fin < DONE_SHOW_S:
        return {**base, "do": "Готово: запись Drive снова работает", "why": (rec.get("note") or "") + ". Если приложение в режиме Testing, токен живёт 7 дней.",
                "severity": "info", "consent": "done"}
    status = token_status()
    if status in ("invalid", "missing"):
        if st == "refused":
            return {**base, "do": "Согласие не получено", "why": rec.get("note") or "", "severity": "blocks_work", "consent": "refused"}
        return {**base, "do": "Войди в Google (разрешение на запись)", "why": "Запись в Docs/Drive не работает: токен истёк. " + HINT,
                "severity": "blocks_work", "consent": "need"}
    return None
