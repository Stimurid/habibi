"""gemini_web: client of the chat_dom Gemini endpoint. Synthetic only: a fake local HTTP server, no browser, no Google, no network beyond 127.0.0.1."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import direct
import direct_run
import executor
import gemini_web


@pytest.fixture(autouse=True)
def _hermetic_test_env():
    # Pytest function tests do not use unittest.TestCase.run.
    with test_support.hermetic_env():
        yield


def _serve(status: int, payload: dict, headers: dict | None = None):
    seen: list[dict] = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("content-length") or 0)
            seen.append(json.loads(self.rfile.read(n)))
            self.send_response(status)
            self.send_header("content-type", "application/json")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            body = json.dumps(payload).encode()
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # silence
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", seen


def _ok(text="PONG"):
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            "x_chat_dom": {"continues": 0, "truncated": False, "timings": {"first_s": 1.0}}}


def _err(kind, msg="m"):
    return {"error": {"type": kind, "message": msg}}


def test_ask_success_new_chat_no_session_header():
    srv, url, seen = _serve(200, _ok("  hello  "))
    try:
        r = gemini_web.ask("say hi", url=url)
    finally:
        srv.shutdown()
    assert r["text"] == "hello" and r["prompt_tokens"] == 3 and r["completion_tokens"] == 2
    assert seen[0]["messages"] == [{"role": "user", "content": "say hi"}]


@pytest.mark.parametrize("status,kind", [(429, "rate_limited"), (503, "provider_tripped"), (503, "login_required"), (503, "killed")])
def test_refusals_are_human_stops_not_retries(status, kind):
    srv, url, seen = _serve(status, _err(kind), {"Retry-After": "900"})
    try:
        with pytest.raises(gemini_web.HumanStop) as ei:
            gemini_web.ask("x", url=url)
    finally:
        srv.shutdown()
    assert str(ei.value).startswith("HUMAN: gemini_web " + kind)
    assert len(seen) == 1, "no retry on a refusal"


def test_engine_error_is_not_human_and_timeout_is_runtime():
    srv, url, _ = _serve(502, _err("engine_error", "DOM drift"))
    try:
        with pytest.raises(RuntimeError):
            gemini_web.ask("x", url=url)
    finally:
        srv.shutdown()


def test_endpoint_down_is_human_stop(monkeypatch):
    def refused(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("synthetic endpoint down"))

    # Never assume an arbitrary real local port is unused.
    monkeypatch.setattr(gemini_web.urllib.request, "urlopen", refused)
    with pytest.raises(gemini_web.HumanStop) as ei:
        gemini_web.ask("x", url="http://127.0.0.1:9")
    assert str(ei.value).startswith("HUMAN: gemini_web endpoint_down")


def test_receipt_has_hash_and_lengths_but_no_text(tmp_path):
    gemini_web.write_receipt(tmp_path, "jx-1", "secret prompt", {"text": "secret answer", "x": {"continues": 0}}, 2.0, "ok")
    raw = (tmp_path / gemini_web.RECEIPTS).read_text(encoding="utf-8")
    row = json.loads(raw)
    assert row["prompt_chars"] == 13 and row["answer_chars"] == 13 and len(row["answer_sha256"]) == 64 and row["new_chat"] is True
    assert "secret" not in raw


def test_direct_run_human_stop_exits_with_human_line(monkeypatch, tmp_path, capsys):
    srv, url, _ = _serve(429, _err("rate_limited"), {"Retry-After": "60"})
    monkeypatch.setenv(gemini_web.URL_ENV, url)
    monkeypatch.setattr(direct_run, "ROOT", tmp_path)
    try:
        with pytest.raises(SystemExit) as ei:
            direct_run.run_agent("gemini_web", gemini_web.MODEL, "q")
    finally:
        srv.shutdown()
    assert str(ei.value).startswith("HUMAN: gemini_web rate_limited")
    assert json.loads((tmp_path / gemini_web.RECEIPTS).read_text(encoding="utf-8"))["outcome"] == "human:rate_limited"


def test_direct_run_success_returns_usage(monkeypatch, tmp_path):
    srv, url, _ = _serve(200, _ok("ANSWER"))
    monkeypatch.setenv(gemini_web.URL_ENV, url)
    monkeypatch.setattr(direct_run, "ROOT", tmp_path)
    try:
        text, usage = direct_run.run_agent("gemini_web", gemini_web.MODEL, "q")
    finally:
        srv.shutdown()
    assert text == "ANSWER" and usage["input"] == 3 and usage["output"] == 2


def test_eligibility_is_answer_only_and_never_sensitive():
    ok = {"kind": "reasoning"}
    assert direct.eligible("gemini_web", "audit", ok, 1000)
    assert not direct.eligible("gemini_web", "audit", {**ok, "sensitive": True}, 1000)
    assert not direct.eligible("gemini_web", "audit", {"kind": "code"}, 1000)
    assert not direct.eligible("gemini_web", "audit", {**ok, "repo": "x"}, 1000)
    assert not direct.eligible("gemini_web", "code", ok, 1000)
    assert not direct.eligible("gemini_web", "audit", ok, direct.GEMINI_WEB_MAX_PROMPT_CHARS + 1)
    assert not direct.eligible("gemini_web", "audit", {**ok, "structured": True}, 1000)


def test_registered_everywhere_without_a_paid_path():
    rules = json.loads(executor.ROUTING_RULES.read_text(encoding="utf-8"))
    tiers = json.loads(executor.MODEL_TIERS.read_text(encoding="utf-8"))
    assert "gemini_web" in executor.PROVIDERS and "gemini_web" in executor.FREE_ANSWER_AGENTS and "gemini_web" in executor.EXTERNAL_SERVER_AGENTS
    s = rules["sampling"]["gemini_web"]
    assert s["model"] == gemini_web.MODEL and s["only_if_slot_free"] and s["skip_top"] and set(s["kinds"]) <= set(direct.MAI_KINDS)
    assert tiers["tiers"]["gemini_web"]["standard"] == gemini_web.MODEL
    assert tiers["prices_usd_per_mtok"]["gemini_web"][gemini_web.MODEL]["in"] == 0.0
    assert tiers["coding_ceiling"]["gemini_web"]["models"] == []
    for r in rules["rules"] + [{"pick": rules.get("default", [])}]:
        assert all(c["agent"] != "gemini_web" for c in r["pick"]), "gemini_web must not be a rule fallback (sampling/explicit only)"


def test_endpoint_probe_registered():
    import reachability
    assert "gemini_web" in reachability.endpoints()
