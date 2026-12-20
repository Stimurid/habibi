"""Kimi Pro subscription quota (GET {base}/coding/v1/usages, OAuth scope kimi-code).

Source: the Kimi Code desktop app / CLI keeps an OAuth refresh token in
~/.kimi-code/credentials/kimi-code-env-*.json; the short-lived access token
(15 min) is renewed here with the standard refresh grant against auth.kimi.ai.
Both endpoints sit behind Cloudflare, so every call goes through curl with a
browser User-Agent (urllib gets a 1010 block).

The /usages payload reports request-quota ratios, not tokens: limit_5h is the
rolling 5-hour window, limit_month_total / limit_month_code the monthly quota
(new plans: no weekly window). The ratios are recorded as budget observations
under the provider key opencode_kimi, so the dashboard row shows the real
remainder. Nothing here prints or stores a credential beyond the app's own
credentials file (updated in place, same shape the app writes).
"""
from __future__ import annotations

import json
import glob
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from aorus_llm import budget

PROVIDER = "opencode_kimi"
AUTH_HOST = "https://auth.kimi.ai"
API_BASES = ("https://api.kimi.ai/coding/v1", "https://api.kimi.com/coding/v1")
CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"  # public id from the Kimi Code CLI bundle
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


def _credentials_file() -> Path:
    files = glob.glob(str(Path.home() / ".kimi-code" / "credentials" / "kimi-code-env-*.json"))
    if not files:
        raise RuntimeError("no ~/.kimi-code/credentials/kimi-code-env-*.json: run /login in Kimi Code")
    return Path(max(files, key=lambda f: Path(f).stat().st_mtime))


def _curl(url: str, extra: list[str]) -> tuple[int, str]:
    r = subprocess.run(["curl", "-s", "-m", "25", *extra, "-H", "User-Agent: " + UA, url],
                       capture_output=True, encoding="utf-8")
    return (0 if r.returncode == 0 and r.stdout else r.returncode or 1), r.stdout


def _refresh(cred: dict, path: Path) -> dict:
    body = cred
    if not body.get("refresh_token"):
        raise RuntimeError("credentials have no refresh_token: run /login in Kimi Code")
    form = ["-X", "POST", AUTH_HOST + "/api/oauth/token",
            "-H", "Content-Type: application/x-www-form-urlencoded",
            "--data-urlencode", "grant_type=refresh_token",
            "--data-urlencode", "client_id=" + CLIENT_ID,
            "--data-urlencode", "refresh_token=" + body["refresh_token"]]
    status, out = _curl(AUTH_HOST, form)
    try:
        tok, _ = json.JSONDecoder().raw_decode(out.lstrip())   # curl may append stray lines after the JSON object
    except ValueError:
        raise RuntimeError(f"refresh: unreadable answer ({len(out)} bytes)") from None
    if tok.get("error") == "invalid_grant":
        raise RuntimeError("kimi refresh token is dead (invalid_grant): sign in again with /login in Kimi Code")
    if "access_token" not in tok:
        raise RuntimeError(f"refresh refused: {out[:120]}")
    body.update({"access_token": tok["access_token"],
                 "refresh_token": tok.get("refresh_token", body["refresh_token"]),
                 "token_type": tok.get("token_type", "Bearer")})
    if tok.get("expires_in"):
        body["expires_in"] = tok["expires_in"]
        body["expires_at"] = int(time.time()) + int(tok["expires_in"])
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    return body


def _access_token(path: Path) -> str:
    body = json.loads(path.read_text(encoding="utf-8"))
    exp = body.get("expires_at")
    try:
        exp = float(exp)
    except (TypeError, ValueError):
        exp = 0
    if time.time() > exp - 60:
        body = _refresh(body, path)
    return body["access_token"]


def collect() -> dict:
    path = _credentials_file()
    token = _access_token(path)
    last_err = ""
    for base in API_BASES:
        status, out = _curl(base + "/usages", ["-H", "Authorization: Bearer " + token,
                                               "-H", "Accept: application/json"])
        try:
            data = json.loads(out)
        except ValueError:
            last_err = f"HTTP {status}: {out[:120]}"
            continue
        usages = data.get("usages") or {}
        if not usages:
            last_err = f"no usages in payload: {out[:120]}"
            continue
        out_obs = []
        five = usages.get("limit_5h") or {}
        if five.get("used_ratio") is not None:
            out_obs.append(budget.record_observation(PROVIDER, float(five["used_ratio"]), 300,
                                                     five.get("reset_time"), "kimi /usages limit_5h"))
        month = usages.get("limit_month_total") or {}
        if month.get("used_ratio") is not None:
            out_obs.append(budget.record_observation(PROVIDER, float(month["used_ratio"]), 43200,
                                                     month.get("reset_time"), "kimi /usages limit_month_total"))
        code = usages.get("limit_month_code") or {}
        detail = {"five_h_ratio": five.get("used_ratio"), "five_h_reset": five.get("reset_time"),
                  "month_ratio": month.get("used_ratio"), "month_reset": month.get("reset_time"),
                  "month_code_ratio": code.get("used_ratio")}
        return {"ok": True, "observations": len(out_obs), **detail}
    raise RuntimeError("kimi /usages failed on both bases: " + last_err)


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False))
