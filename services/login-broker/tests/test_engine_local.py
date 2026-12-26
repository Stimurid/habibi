"""End-to-end checks against a local fixture, using the real Credential Manager path.

Run:
    python -X utf8 tests/test_engine_local.py

The test creates two throw-away generic credentials with cmdkey, drives the
broker through form / basic / bearer / two-step / wrong-password shapes, and
deletes the entries afterwards. Nothing here needs the owner's secrets.
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_server import make_server  # noqa: E402
from login_broker import credentials  # noqa: E402
from login_broker.engine import LoginBroker, _data_dir, _profile_dir  # noqa: E402

USER = "fixture-bot"
PREFIX = "Proteus/secret/web/127.0.0.1"
GOOD = f"{PREFIX}.{USER}"
BAD = f"{PREFIX}.wrongpass"
RESULTS: list[dict] = []


def set_credential(target: str, password: str) -> None:
    subprocess.run(
        ["cmdkey", f"/generic:{target}", "/user:proteus", f"/pass:{password}"],
        check=True,
        capture_output=True,
    )


def drop_credential(target: str) -> None:
    subprocess.run(["cmdkey", f"/delete:{target}"], capture_output=True)


def check(name: str, condition: bool, detail) -> None:
    RESULTS.append({"check": name, "ok": bool(condition), "detail": detail})
    print(json.dumps({"check": name, "ok": bool(condition), "detail": detail}, ensure_ascii=False))


def main() -> int:
    password = secrets.token_urlsafe(12)
    token = secrets.token_hex(16)
    set_credential(GOOD, password)
    set_credential(BAD, "not-the-password")
    server, port, state = make_server(USER, password, token)
    base = f"http://127.0.0.1:{port}"
    broker = LoginBroker(headless=True, timeout_ms=15000)
    profile = f"lbtest-{secrets.token_hex(4)}"
    stray = f"lbtest-{secrets.token_hex(4)}"
    profiles_root = _data_dir() / "profiles"
    try:
        form = broker.open_authenticated(f"{base}/login", action="read", max_chars=400)
        check(
            "form_login",
            form.get("status") == "ok" and "Authenticated area" in json.dumps(form.get("result"), ensure_ascii=False),
            {k: form.get(k) for k in ("status", "method", "credential", "verification", "http_status")},
        )

        basic = broker.open_authenticated(f"{base}/basic", action="read", max_chars=200)
        check(
            "basic_auth",
            basic.get("status") == "ok" and basic.get("method") == "basic",
            {k: basic.get(k) for k in ("status", "method", "http_status", "login_attempts")},
        )

        two_step = broker.open_authenticated(f"{base}/2fa", action="read")
        check(
            "second_factor_stops",
            two_step.get("status") == "human_step_required"
            and (two_step.get("human_step") or {}).get("kind") == "one_time_code",
            {k: two_step.get(k) for k in ("status", "human_step")},
        )

        wrong = broker.open_authenticated(f"{base}/login", action="read", credential=f"secret://web/127.0.0.1.wrongpass")
        check(
            "wrong_password_reported",
            wrong.get("status") in ("login_rejected", "login_not_confirmed"),
            {k: wrong.get(k) for k in ("status", "credential")},
        )

        missing = broker.open_authenticated(f"http://localhost:{port}/login", action="read")
        check(
            "no_credentials_message",
            missing.get("status") == "no_credentials" and "login_broker store" in (missing.get("message") or ""),
            {k: missing.get(k) for k in ("status", "message")},
        )

        # -- username-first login and persistent profile ----------------------
        stepped = broker.open_authenticated(f"{base}/step", action="read", max_chars=400, profile=profile)
        check(
            "two_step_login",
            stepped.get("status") == "ok"
            and stepped.get("method") == "form"
            and stepped.get("profile") == profile
            and "Authenticated area" in json.dumps(stepped.get("result"), ensure_ascii=False),
            {k: stepped.get(k) for k in ("status", "method", "profile", "verification", "message", "failed_attempts")},
        )

        # The entry is gone: only the profile's saved session can open the panel now.
        drop_credential(GOOD)
        again = broker.open_authenticated(f"{base}/panel", action="read", max_chars=400, profile=profile)
        check(
            "profile_keeps_session_without_password",
            again.get("status") == "ok"
            and again.get("method") == "session"
            and again.get("credential") is None
            and "Authenticated area" in json.dumps(again.get("result"), ensure_ascii=False),
            {k: again.get(k) for k in ("status", "method", "credential", "login_required", "message")},
        )

        fresh = broker.open_authenticated(f"{base}/panel", action="read", max_chars=400, profile=stray)
        check(
            "other_profile_has_no_session",
            fresh.get("status") != "ok" and fresh.get("method") != "session",
            {k: fresh.get(k) for k in ("status", "method")},
        )

        set_credential(GOOD, password)
        bad_account = broker.open_authenticated(
            f"{base}/step", action="read", credential="secret://web/127.0.0.1.wrongpass",
            profile=f"{stray}-b",
        )
        check(
            "unknown_account_stops_at_username_step",
            bad_account.get("status") in ("login_rejected", "login_not_confirmed")
            and "шаге с именем" in (bad_account.get("message") or ""),
            {k: bad_account.get(k) for k in ("status", "message", "failed_attempts")},
        )

        escaped = _profile_dir("../../evil").resolve()
        check(
            "profile_name_cannot_escape",
            profiles_root.resolve() in escaped.parents and escaped.name == "evil",
            str(escaped),
        )

        leaked = [r for r in (form, basic, two_step, wrong, missing, stepped, again, fresh, bad_account)
                  if password in json.dumps(r, ensure_ascii=False) or token in json.dumps(r, ensure_ascii=False)]
        check("no_secret_in_output", not leaked, {"leaked_reports": len(leaked)})
    finally:
        server.shutdown()
        drop_credential(GOOD)
        drop_credential(BAD)
        for name in (profile, stray, f"{stray}-b", "evil"):
            shutil.rmtree(_data_dir() / "profiles" / name, ignore_errors=True)
        print("cleanup:", "Proteus/secret/web/127.0.0.1.*" not in credentials.enumerate_targets())

    failed = [r for r in RESULTS if not r["ok"]]
    print(json.dumps({"total": len(RESULTS), "failed": len(failed)}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
