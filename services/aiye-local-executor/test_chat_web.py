"""deepseek_web / qwen_web: client of the chat_dom DeepSeek and Qwen endpoints. Synthetic only: a fake local HTTP server, no browser, no network beyond 127.0.0.1."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import chat_web
import direct
import direct_run
import executor

AGENTS = ["deepseek_web", "qwen_web", "zai_web"]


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

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", seen


def _ok(text="PONG", usage=True):
    d = {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}], "x_chat_dom": {"continues": 0}}
    if usage:
        d["usage"] = {"prompt_tokens": 3, "completion_tokens": 2}
    return d


def _err(kind):
    return {"error": {"type": kind, "message": "m"}}


@pytest.mark.parametrize("agent", AGENTS)
def test_ask_new_chat_and_provider_model(agent):
    srv, url, seen = _serve(200, _ok("  hi  "))
    try:
        r = chat_web.ask(agent, "say hi", url=url)
    finally:
        srv.shutdown()
    assert r["text"] == "hi" and r["prompt_tokens"] == 3 and r["completion_tokens"] == 2
    assert seen[0]["model"] == "chat-dom/" + chat_web.AGENTS[agent]["provider"]
    assert seen[0]["messages"] == [{"role": "user", "content": "say hi"}]


def test_missing_usage_is_estimated_by_chars():
    srv, url, _ = _serve(200, _ok("a" * 40, usage=False))
    try:
        r = chat_web.ask("qwen_web", "b" * 9, url=url)
    finally:
        srv.shutdown()
    assert r["prompt_tokens"] == 3 and r["completion_tokens"] == 10


def test_ports_are_the_chat_dom_defaults():
    assert chat_web.default_url("deepseek_web").endswith(":47311") and chat_web.default_url("qwen_web").endswith(":47312")
    assert chat_web.default_url("zai_web").endswith(":47314")


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("status,kind", [(429, "rate_limited"), (503, "provider_tripped"), (503, "login_required"), (503, "killed")])
def test_refusals_are_human_stops_not_retries(agent, status, kind):
    srv, url, seen = _serve(status, _err(kind), {"Retry-After": "900"})
    try:
        with pytest.raises(chat_web.HumanStop) as ei:
            chat_web.ask(agent, "x", url=url)
    finally:
        srv.shutdown()
    assert str(ei.value).startswith(f"HUMAN: {agent} {kind}")
    assert len(seen) == 1


def test_engine_error_is_runtime_and_dead_endpoint_is_human():
    srv, url, _ = _serve(502, _err("engine_error"))
    try:
        with pytest.raises(RuntimeError):
            chat_web.ask("deepseek_web", "x", url=url)
    finally:
        srv.shutdown()
    with pytest.raises(chat_web.HumanStop) as ei:
        chat_web.ask("qwen_web", "x", url="http://127.0.0.1:9")
    assert str(ei.value).startswith("HUMAN: qwen_web endpoint_down")


def test_receipt_has_hash_and_lengths_but_no_text(tmp_path):
    chat_web.write_receipt(tmp_path, "qwen_web", "jx-1", "secret prompt", {"text": "secret answer", "x": {}}, 2.0, "ok")
    raw = (tmp_path / chat_web.RECEIPTS).read_text(encoding="utf-8")
    row = json.loads(raw)
    assert row["agent"] == "qwen_web" and row["estimated"] is True and len(row["answer_sha256"]) == 64 and "secret" not in raw


@pytest.mark.parametrize("agent", AGENTS)
def test_direct_run_success_and_human_stop(monkeypatch, tmp_path, agent):
    monkeypatch.setattr(direct_run, "ROOT", tmp_path)
    srv, url, _ = _serve(200, _ok("ANSWER"))
    monkeypatch.setenv(chat_web.url_env(agent), url)
    try:
        text, usage = direct_run.run_agent(agent, chat_web.AGENTS[agent]["model"], "q")
    finally:
        srv.shutdown()
    assert text == "ANSWER" and usage["input"] == 3 and usage["output"] == 2
    srv, url, _ = _serve(429, _err("rate_limited"))
    monkeypatch.setenv(chat_web.url_env(agent), url)
    try:
        with pytest.raises(SystemExit) as ei:
            direct_run.run_agent(agent, chat_web.AGENTS[agent]["model"], "q")
    finally:
        srv.shutdown()
    assert str(ei.value).startswith(f"HUMAN: {agent} rate_limited")


@pytest.mark.parametrize("agent", AGENTS)
def test_eligibility_answer_only_never_sensitive(agent):
    ok = {"kind": "reasoning"}
    assert direct.eligible(agent, "audit", ok, 1000)
    assert not direct.eligible(agent, "audit", {**ok, "sensitive": True}, 1000)
    assert not direct.eligible(agent, "audit", {"kind": "code"}, 1000)
    assert not direct.eligible(agent, "audit", {**ok, "repo": "x"}, 1000)
    assert not direct.eligible(agent, "audit", ok, 30001)


@pytest.mark.parametrize("agent", AGENTS)
def test_registered_in_hub_and_in_no_routing_rule(agent):
    assert agent in executor.PROVIDERS and agent in executor.FREE_ANSWER_AGENTS and agent in executor.EXTERNAL_SERVER_AGENTS
    rules = json.loads((executor.HERE / "routing_rules.json").read_text(encoding="utf-8")) if hasattr(executor, "HERE") else {}
    assert agent not in json.dumps(rules)


@pytest.mark.parametrize("agent", AGENTS + ["gemini_web"])
def test_human_stop_is_never_retried_by_the_hub(tmp_path, agent):
    spec = {"agent": agent, "attempt": 1}
    (tmp_path / "stderr.log").write_text(f"HUMAN: {agent} provider_tripped: captcha\n", encoding="utf-8")
    assert executor.web_chat_human_stop(tmp_path, spec)
    assert executor.autorepair(tmp_path, "jx-1", tmp_path, spec, {"class": "agent_error", "autorepair": "retry_same"}) is None
    (tmp_path / "stderr.log").write_text("endpoint HTTP 502", encoding="utf-8")
    assert not executor.web_chat_human_stop(tmp_path, spec)
