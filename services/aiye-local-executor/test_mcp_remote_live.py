"""Live smoke for mcp_remote.py (needs it running on AIYE_REMOTE_PORT with AIYE_REMOTE_STATE set).

Walks the same path ChatGPT does: DCR -> /authorize (PKCE) -> /consent (passphrase) -> /token -> MCP calls -> refresh.
Run: python test_mcp_remote_live.py [base_url] [state_dir]
"""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import base64
import hashlib
import json
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8766").rstrip("/")
STATE = Path(sys.argv[2] if len(sys.argv) > 2 else r"C:\AI\llm\aiye-executor\remote-test")
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def mcp_call(c: httpx.Client, token: str | None, method: str, params: dict | None = None, rid: int = 1, sid: str | None = None):
    h = dict(HDR)
    if token:
        h["Authorization"] = f"Bearer {token}"
    if sid:
        h["mcp-session-id"] = sid
    r = c.post(f"{BASE}/mcp", headers=h, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    return r


def body(r: httpx.Response) -> dict:
    text = r.text
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        for line in text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:])
    return json.loads(text) if text.strip() else {}


def main() -> None:
    ok = True

    def check(name: str, cond: bool, extra: str = "") -> None:
        nonlocal ok
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))

    with httpx.Client(follow_redirects=False, timeout=30) as c:
        check("no token -> 401", mcp_call(c, None, "tools/list").status_code == 401)
        bad = c.post(f"{BASE}/register", json={"redirect_uris": ["https://evil.example/cb"], "client_name": "x",
                                               "token_endpoint_auth_method": "none"})
        check("foreign redirect host refused at registration", bad.status_code >= 400, str(bad.status_code))
        reg = c.post(f"{BASE}/register", json={"redirect_uris": [REDIRECT], "client_name": "smoke",
                                               "token_endpoint_auth_method": "none",
                                               "grant_types": ["authorization_code", "refresh_token"]})
        check("registration ok", reg.status_code in (200, 201), f"status={reg.status_code}")
        client_id = reg.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "code_challenge": challenge,
             "code_challenge_method": "S256", "state": "st1", "scope": "hub", "resource": f"{BASE}/mcp"}
        a = c.get(f"{BASE}/authorize", params=q)
        check("authorize redirects to consent", a.status_code in (302, 307) and "/consent" in a.headers.get("location", ""),
              a.headers.get("location", "")[:80])
        consent_url = a.headers["location"]
        pid = parse_qs(urlparse(consent_url).query)["pid"][0]
        wrong = c.post(f"{BASE}/consent", data={"pid": pid, "passphrase": "nope"})
        check("wrong passphrase refused", wrong.status_code == 403)
        passphrase = (STATE / "OWNER_PASSPHRASE.txt").read_text("utf-8").strip()
        good = c.post(f"{BASE}/consent", data={"pid": pid, "passphrase": passphrase})
        loc = good.headers.get("location", "")
        check("right passphrase redirects to the chat with code+state", good.status_code == 302 and loc.startswith(REDIRECT)
              and "code=" in loc and "state=st1" in loc)
        code = parse_qs(urlparse(loc).query)["code"][0]
        tok = c.post(f"{BASE}/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                            "client_id": client_id, "code_verifier": verifier, "resource": f"{BASE}/mcp"})
        check("token exchange", tok.status_code == 200 and "refresh_token" in tok.json(), f"status={tok.status_code}")
        t = tok.json()
        replay = c.post(f"{BASE}/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                               "client_id": client_id, "code_verifier": verifier})
        check("code is single use", replay.status_code >= 400)

        init = mcp_call(c, t["access_token"], "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                             "clientInfo": {"name": "smoke", "version": "1"}})
        sid = init.headers.get("mcp-session-id")
        check("initialize with token", init.status_code == 200, str(init.status_code))
        c.post(f"{BASE}/mcp", headers={**HDR, "Authorization": f"Bearer {t['access_token']}", **({"mcp-session-id": sid} if sid else {})},
               json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        tl = mcp_call(c, t["access_token"], "tools/list", rid=2, sid=sid)
        names = [x["name"] for x in body(tl).get("result", {}).get("tools", [])]
        check("tools/list = the stable facade tools", sorted(names) == sorted([
            "hub_catalog", "hub_call", "hub_read",
            "hub_doc_review_batch", "hub_doc_review_batch_status", "hub_doc_review_state", "hub_doc_review_projection", "hub_doc_insert", "hub_doc_create", "hub_doc_patch_text",
            "hub_host_exec", "hub_host_run", "hub_process_action", "hub_job_deliver",
        ]), str(names))
        cat = mcp_call(c, t["access_token"], "tools/call", {"name": "hub_catalog", "arguments": {}}, rid=3, sid=sid)
        cat_txt = json.dumps(body(cat))
        check("hub_catalog lists executor_* tools", "executor_order" in cat_txt and "executor_submit" in cat_txt, f"{len(cat_txt)} bytes")
        st = mcp_call(c, t["access_token"], "tools/call", {"name": "hub_call", "arguments": {
            "tool": "executor_list", "arguments": {"active_only": True, "limit": 3}}}, rid=4, sid=sid)
        check("hub_call executor_list", st.status_code == 200 and '\\"ok\\": true' in json.dumps(body(st)) or '"ok": true' in json.dumps(body(st)), json.dumps(body(st))[:120])
        bad = mcp_call(c, t["access_token"], "tools/call", {"name": "hub_call", "arguments": {"tool": "rm_rf", "arguments": {}}}, rid=5, sid=sid)
        check("non-executor tool name refused", "unknown tool" in json.dumps(body(bad)))

        rf = c.post(f"{BASE}/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": client_id})
        check("refresh token works and stays stable", rf.status_code == 200 and rf.json()["refresh_token"] == t["refresh_token"])
        again = c.post(f"{BASE}/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": client_id})
        check("concurrent refresh reuse does not revoke connector", again.status_code == 200)
    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
