"""Local fixture: three login shapes the broker must handle without any site code.

    /login    HTML form (username + password) -> cookie session
    /panel    behind the cookie
    /2fa      password accepted, then a second step asking for a one-time code
    /step     username-first login (account screen, then password screen, scripted)
    /basic    HTTP Basic challenge
    /token    Bearer token challenge

Only used by tests; the password and token are generated per run.
"""

from __future__ import annotations

import base64
import html
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

LOGIN_PAGE = """<!doctype html><html><head><title>Fixture panel</title></head><body>
<h1>Authorization Required</h1>
<form method="post" action="/login">
  <label>Username <input type="text" name="username" autocomplete="username"></label>
  <label>Password <input type="password" name="password" autocomplete="current-password"></label>
  <button type="submit">Sign in</button>
</form></body></html>"""

FAIL_PAGE = """<!doctype html><html><head><title>Fixture panel</title></head><body>
<h1>Authorization Required</h1>
<p class="error">Invalid username or password</p>
<form method="post" action="/login">
  <label>Username <input type="text" name="username"></label>
  <label>Password <input type="password" name="password"></label>
  <button type="submit">Sign in</button>
</form></body></html>"""

PANEL_PAGE = """<!doctype html><html><head><title>Fixture panel</title></head><body>
<h1>Panel</h1><p>Authenticated area of the fixture.</p>
<p>Uptime 42 days</p><a href="/logout">Sign out</a></body></html>"""

OTP_PAGE = """<!doctype html><html><head><title>Two-step verification</title></head><body>
<h1>Two-step verification</h1>
<p>Enter the verification code from your authenticator app.</p>
<form method="post" action="/2fa/verify">
  <input type="text" name="otp_code" autocomplete="one-time-code" placeholder="verification code">
  <button type="submit">Continue</button>
</form></body></html>"""


# Username-first login in the style of Google/Microsoft: the account on one screen,
# the password on the next, a script swaps the screens, buttons are type=button.
STEP_PAGE = """<!doctype html><html><head><title>Sign in</title></head><body>
<h1>Sign in</h1>
<div id="box">
<form id="f1" onsubmit="return next(event)">
  <input type="email" name="identifier" id="identifierId" autocomplete="username">
  <button type="button" onclick="next(event)">Next</button>
</form>
<p id="err"></p>
</div>
<script>
let who = '';
async function next(e) {
  e.preventDefault();
  who = document.getElementById('identifierId').value;
  const r = await fetch('/step/user', {method: 'POST', body: who});
  if (!r.ok) { document.getElementById('err').textContent = "Couldn't find your account"; return false; }
  setTimeout(() => {
    document.getElementById('box').innerHTML = '<form id="f2" onsubmit="return pass(event)">'
      + '<input type="pass' + 'word" name="Passwd"><button type="button" onclick="pass(event)">Next</button></form>'
      + '<p id="err"></p>';
  }, 400);
  return false;
}
async function pass(e) {
  e.preventDefault();
  const v = document.querySelector('input[name=Passwd]').value;
  const r = await fetch('/step/pass', {method: 'POST', body: JSON.stringify({u: who, p: v})});
  if (r.ok) { location.href = '/panel'; } else { document.getElementById('err').textContent = 'Wrong password'; }
  return false;
}
</script></body></html>"""


class FixtureState:
    def __init__(self, username: str, password: str, token: str) -> None:
        self.username = username
        self.password = password
        self.token = token
        self.sessions: set[str] = set()
        self.second_step: set[str] = set()


def make_server(username: str = "fixture-bot", password: str = "", token: str = ""):
    state = FixtureState(username, password, token or uuid.uuid4().hex)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the test output clean
            return

        def _send(self, status: int, body: str, headers: dict | None = None) -> None:
            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)

        def _cookie_ok(self) -> bool:
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "sid" and value in state.sessions:
                    return True
            return False

        def do_GET(self):  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/login":
                return self._send(200, LOGIN_PAGE)
            if path == "/panel":
                if self._cookie_ok():
                    return self._send(200, PANEL_PAGE)
                return self._send(302, "", {"Location": "/login"})
            if path == "/2fa":
                return self._send(200, LOGIN_PAGE.replace('action="/login"', 'action="/2fa"'))
            if path == "/step":
                return self._send(200, STEP_PAGE)
            if path == "/basic":
                header = self.headers.get("Authorization") or ""
                if header.startswith("Basic "):
                    raw = base64.b64decode(header[6:]).decode("utf-8", "ignore")
                    user, _, secret = raw.partition(":")
                    if user == state.username and secret == state.password:
                        return self._send(200, PANEL_PAGE)
                return self._send(401, "auth required", {"WWW-Authenticate": 'Basic realm="fixture"'})
            if path == "/token":
                if (self.headers.get("Authorization") or "") == f"Bearer {state.token}":
                    return self._send(200, PANEL_PAGE)
                return self._send(401, "auth required")
            return self._send(404, "not found")

        def do_POST(self):  # noqa: N802
            path = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8", "ignore")
            form = parse_qs(body)
            # Max-Age: a session-only cookie would not survive closing a persistent profile.
            cookie_tail = "; Path=/; HttpOnly; Max-Age=3600"
            if path == "/step/user":
                return self._send(200 if body == state.username else 404, "ok" if body == state.username else "no such account")
            if path == "/step/pass":
                try:
                    given = json.loads(body)
                except ValueError:
                    given = {}
                if given.get("u") == state.username and given.get("p") == state.password:
                    sid = uuid.uuid4().hex
                    state.sessions.add(sid)
                    return self._send(200, "ok", {"Set-Cookie": f"sid={sid}{cookie_tail}"})
                return self._send(401, "wrong password")
            if path == "/login":
                user = html.unescape((form.get("username") or [""])[0])
                secret = (form.get("password") or [""])[0]
                if user == state.username and secret == state.password:
                    sid = uuid.uuid4().hex
                    state.sessions.add(sid)
                    return self._send(302, "", {"Location": "/panel", "Set-Cookie": f"sid={sid}{cookie_tail}"})
                return self._send(200, FAIL_PAGE)
            if path == "/2fa":
                secret = (form.get("password") or [""])[0]
                if secret == state.password:
                    return self._send(200, OTP_PAGE)
                return self._send(200, FAIL_PAGE)
            return self._send(404, "not found")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1], state
