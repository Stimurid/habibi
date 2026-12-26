"""HTTP routing uses stub assessments and never consults the live ledger or gates."""

import json
from pathlib import Path

import pytest

from aorus_llm import budget, core, gates, policy, profiles
from aorus_llm.contract import RunRequest


@pytest.fixture
def route_env(tmp_path, monkeypatch):
    data = {"profiles": {"chain": {
        "primary": {"provider": "first"},
        "fallback": [{"provider": "second"}],
    }}, "remote_providers": {
        "first": {"litellm_model": "openai/first", "base_url": "http://first.test/v1"},
        "second": {"litellm_model": "openai/second", "base_url": "http://second.test/v1"},
    }}
    states = {"first": budget.Assessment("first", budget.GREEN, "observed", .1),
              "second": budget.Assessment("second", budget.GREEN, "observed", .2)}
    monkeypatch.setattr(profiles, "load_profiles", lambda: data)
    monkeypatch.setattr(budget, "assess", lambda key: states[key])
    monkeypatch.setattr(core, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(gates, "GATES_FILE", tmp_path / "gates.json")
    monkeypatch.delenv("AIYE_HTTP_BUDGET_ROUTING", raising=False)
    return data, states


def test_exhausted_primary_is_skipped(route_env):
    _, states = route_env
    states["first"] = budget.Assessment("first", budget.EXHAUSTED, "observed", .93,
                                         window_minutes=300)
    calls, routing = profiles.resolve_profile_route("chain")
    assert [c.provider_family for c in calls] == ["second"]
    assert routing == {"chosen": "second", "skipped": [
        {"provider": "first", "reason": "budget exhausted: provider first window 300m at 93%"}],
        "mode": "ordered"}


def test_pressure_changes_order_only_when_interchangeable(route_env):
    data, states = route_env
    states["first"] = budget.Assessment("first", budget.RED, "observed", .9)
    assert [c.provider_family for c in profiles.resolve_profile_route("chain")[0]] == ["first", "second"]
    data["profiles"]["chain"]["interchangeable"] = True
    calls, routing = profiles.resolve_profile_route("chain")
    assert [c.provider_family for c in calls] == ["second", "first"]
    assert routing["mode"] == "pressure"


def test_unknown_budget_preserves_profile_order(route_env):
    data, states = route_env
    data["profiles"]["chain"]["interchangeable"] = True
    states["first"] = budget.Assessment("first", budget.UNKNOWN, "unknown")
    states["second"] = budget.Assessment("second", budget.RED, "observed", .9)
    calls, routing = profiles.resolve_profile_route("chain")
    assert [c.provider_family for c in calls] == ["first", "second"]
    assert routing["mode"] == "unknown_budget_ordered"


def test_closed_owner_gate_is_never_candidate(route_env):
    data, states = route_env
    data["remote_providers"]["gated"] = {"litellm_model": "gigachat/GigaChat-2-Max"}
    data["profiles"]["chain"]["primary"] = {"provider": "gated"}
    states["gated"] = budget.Assessment("gated", budget.GREEN, "observed", .0)
    calls, routing = profiles.resolve_profile_route("chain")
    assert [c.provider_family for c in calls] == ["second"]
    assert routing["skipped"][0]["provider"] == "gated"
    assert routing["skipped"][0]["reason"].startswith("policy:")
    assert not gates.GATES_FILE.exists()


def test_receipt_records_chosen_provider_and_reason(route_env, monkeypatch):
    _, states = route_env
    states["first"] = budget.Assessment("first", budget.EXHAUSTED, "observed", .94,
                                         window_minutes=300)
    seen = []
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: (
        seen.append(kwargs["model"]) or {"choices": [{"message": {"content": "ok"}}],
                                      "usage": {"total_tokens": 3}}))
    result = core.run(RunRequest(profile="chain", prompt="hello", max_output_tokens=8,
                                 timeout_seconds=3))
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert seen == ["openai/second"]
    assert result.routing == record["routing"]
    assert record["routing"]["chosen"] == result.provider_family == "second"
    assert record["routing"]["skipped"] == [{"provider": "first",
        "reason": "budget exhausted: provider first window 300m at 94%"}]


def test_only_exhausted_candidate_writes_refusal(route_env, monkeypatch):
    data, states = route_env
    data["profiles"]["chain"]["fallback"] = []
    states["first"] = budget.Assessment("first", budget.EXHAUSTED, "observed", .95,
                                         window_minutes=10080)
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: pytest.fail("provider called"))
    result = core.run(RunRequest(profile="chain", prompt="private prompt", max_output_tokens=8,
                                 timeout_seconds=3))
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert result.verdict == record["verdict"] == "FAIL"
    assert result.error == "budget exhausted: provider first window 10080m at 95%"
    assert record["routing"]["skipped"] == [{"provider": "first", "reason": result.error}]
    assert "private prompt" not in json.dumps(record)


@pytest.mark.parametrize("model,url,key", [
    ("openai/qwen3.8", "http://192.0.2.50:8088/v1", "tyumgu"),
    ("gigachat/GigaChat-2-Max", None, "gigachat"),
    ("gigachat/GigaChat-3-Ultra", None, "gigachat_ultra"),
    ("anthropic/claude-sonnet-5-5", "https://api.anthropic.com", "anthropic_api"),
])
def test_override_uses_real_budget_key(route_env, isolated_gates, monkeypatch,
                                       model, url, key):
    isolated_gates.open_gate("gigachat" if key == "gigachat_ultra" else key,
                             1, "hermetic test", "pytest")
    seen = []
    monkeypatch.setattr(budget, "assess", lambda candidate: (
        seen.append(candidate) or budget.Assessment(candidate, budget.EXHAUSTED,
                                                    "observed", .97, window_minutes=300)))
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: pytest.fail("provider called"))
    result = core.run(RunRequest(override_model=model, override_base_url=url,
                                 prompt="private prompt", max_output_tokens=8, timeout_seconds=3))
    assert seen == [key]
    assert result.verdict == "FAIL"
    assert result.error == f"budget exhausted: provider {key} window 300m at 97%"


def test_remote_override_without_budget_identity_fails_closed(route_env, monkeypatch):
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: pytest.fail("provider called"))
    result = core.run(RunRequest(override_model="openai/MiniMax-M3",
                                 override_base_url="https://api.minimax.chat/v1",
                                 prompt="private prompt", max_output_tokens=8, timeout_seconds=3))
    assert result.verdict == "FAIL"
    assert result.error == "budget provider unresolved for remote override"
    assert Path(result.run_record_path).is_file()


def test_kill_switch_restores_remote_override_without_budget_identity(route_env, monkeypatch):
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", "off")
    monkeypatch.setattr(budget, "assess", lambda key: pytest.fail("ledger read with kill switch off"))
    seen = []
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: (
        seen.append(kwargs["model"]) or {"choices": [{"message": {"content": "ok"}}],
                                         "usage": {}}))
    result = core.run(RunRequest(override_model="openai/MiniMax-M3",
                                 override_base_url="https://api.minimax.chat/v1",
                                 prompt="private prompt", max_output_tokens=8, timeout_seconds=3))
    assert result.verdict == "RAW"
    assert result.routing == {"chosen": "override", "skipped": [], "mode": "disabled"}
    assert seen == ["openai/MiniMax-M3"]


def test_receipt_scrubs_exception_and_omits_response(route_env, monkeypatch):
    prompt = "PRIVATE PROMPT"
    secret = "sk-private-key-123"
    def failing(**kwargs):
        raise RuntimeError(f"failed PRIVATE excerpt Bearer {secret} token={secret} "
                           "https://user:pass@example.test/path")
    monkeypatch.setattr(core.litellm, "completion", failing)
    result = core.run(RunRequest(profile="chain", prompt=prompt, max_output_tokens=8,
                                 timeout_seconds=3))
    records = [json.loads(p.read_text(encoding="utf-8"))
               for p in core.RUNS_ROOT.rglob("*.json")]
    assert len(records) == 2
    for record in records:
        raw = json.dumps(record)
        assert "PRIVATE" not in raw and secret not in raw and "user:pass" not in raw
        assert record["error"] == "RuntimeError: provider call failed"
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: {
        "choices": [{"message": {"content": prompt + " " + secret}}], "usage": {}})
    good = core.run(RunRequest(profile="chain", prompt=prompt, max_output_tokens=8,
                               timeout_seconds=3, response_format={"example": prompt}))
    record = json.loads(Path(good.run_record_path).read_text(encoding="utf-8"))
    assert record["response_text_preview"] is None
    assert prompt not in json.dumps(record) and secret not in json.dumps(record)


@pytest.mark.parametrize("exc,expected", [
    (type("AuthenticationError", (Exception,), {"status_code": 401})("PRIVATE"),
     "AuthenticationError: authentication failure (HTTP 401)"),
    (type("RateLimitError", (Exception,), {"status_code": 429})("PRIVATE"),
     "RateLimitError: rate limit failure (HTTP 429)"),
    (type("GatewayError", (Exception,), {"response": type("Response", (), {"status_code": 504})()})
     ("PRIVATE"), "GatewayError: timeout failure (HTTP 504)"),
    (TimeoutError("PRIVATE"), "TimeoutError: timeout failure"),
    (RuntimeError("PRIVATE"), "RuntimeError: provider call failed"),
])
def test_exception_diagnostic_never_includes_message(exc, expected):
    assert core._safe_error(exc) == expected


def test_kill_switch_ignores_model_endpoint_gate_mismatch(route_env, isolated_gates, monkeypatch):
    for gate in ("tyumgu", "gigachat"):
        isolated_gates.open_gate(gate, 1, "hermetic test", "pytest")
    req = dict(override_model="gigachat/GigaChat-2-Max", override_base_url="http://192.0.2.50:8088/v1",
               prompt="hello", max_output_tokens=8, timeout_seconds=3)
    monkeypatch.setattr(budget, "assess", lambda key: pytest.fail("ledger read"))
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: pytest.fail("provider called"))
    # Routing on: the mismatch is refused before any provider call.
    with pytest.raises(policy.PolicyViolation, match="different gated providers"):
        core.run(RunRequest(**req))
    # Routing off: old behaviour exactly -- the mismatch gate does not apply.
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", "off")
    seen = []
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: (
        seen.append(kwargs["model"]) or {"choices": [{"message": {"content": "ok"}}], "usage": {}}))
    result = core.run(RunRequest(**req))
    assert result.verdict == "RAW"
    assert result.routing == {"chosen": "override", "skipped": [], "mode": "disabled"}
    assert seen == ["gigachat/GigaChat-2-Max"]


@pytest.mark.parametrize("profile_run", [True, False])
def test_run_record_keeps_requested_provenance(route_env, isolated_gates, monkeypatch, profile_run):
    isolated_gates.open_gate("ollama", 1, "hermetic test", "pytest")
    ok = {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    monkeypatch.setattr(core.litellm, "completion", lambda **kwargs: ok)
    extra = dict(scene="scene-1", organ="organ-1", sources=["src-a", "src-b"], note="note-1")
    if profile_run:
        req = RunRequest(profile="chain", prompt="hello", max_output_tokens=8, timeout_seconds=3, **extra)
    else:
        req = RunRequest(override_model="ollama/some-local-model", override_base_url="http://127.0.0.1:11434/v1",
                         override_api_key_secret_uri="ollama", prompt="hello", max_output_tokens=8,
                         timeout_seconds=3, **extra)
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", "off")
    result = core.run(req)
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert (record["scene"], record["organ"], record["note"]) == ("scene-1", "organ-1", "note-1")
    assert record["sources_read"] == ["src-a", "src-b"]


def test_refusal_record_keeps_requested_provenance(route_env):
    data, states = route_env
    data["profiles"]["chain"]["fallback"] = []
    states["first"] = budget.Assessment("first", budget.EXHAUSTED, "observed", .95)
    result = core.run(RunRequest(profile="chain", prompt="hello", max_output_tokens=8, timeout_seconds=3,
                                 scene="scene-1", organ="organ-1", sources=["src-a"], note="note-1"))
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert result.verdict == "FAIL"
    assert (record["scene"], record["organ"], record["note"]) == ("scene-1", "organ-1", "note-1")
    assert record["sources_read"] == ["src-a"]


def test_kill_switch_keeps_legacy_order_without_ledger(route_env, monkeypatch):
    _, states = route_env
    states["first"] = budget.Assessment("first", budget.EXHAUSTED, "observed", .95)
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", "off")
    monkeypatch.setattr(budget, "assess", lambda key: pytest.fail("ledger read with kill switch off"))
    calls, routing = profiles.resolve_profile_route("chain", budget_routing=False)
    assert [c.provider_family for c in calls] == ["first", "second"]
    assert routing["mode"] == "disabled"


def test_failed_primary_falls_back_and_receipt_explains(route_env, monkeypatch):
    seen = []
    def completion(**kwargs):
        seen.append(kwargs["model"])
        if kwargs["model"] == "openai/first":
            raise RuntimeError("stub failure")
        return {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    monkeypatch.setattr(core.litellm, "completion", completion)
    result = core.run(RunRequest(profile="chain", prompt="hello", max_output_tokens=8,
                                 timeout_seconds=3))
    assert seen == ["openai/first", "openai/second"]
    assert result.verdict == "RAW"
    assert result.routing["skipped"][-1] == {"provider": "first", "reason": "call failed"}
    records = [json.loads(p.read_text(encoding="utf-8"))
               for p in core.RUNS_ROOT.rglob("*.json")]
    assert len(records) == 2
    assert {r["routing"]["chosen"] for r in records} == {"first", "second"}


def test_malformed_port_in_override_writes_failure_record(route_env, monkeypatch):
    """P2 regression: a malformed port in `override_base_url` used to escape
    `_run_single` as an uncaught ValueError from `urlsplit(...).port`, returning
    no RunResult and writing no RunRecord. It must now produce a FAIL RunResult
    and a written RunRecord, exactly like any other call failure.

    Two variants exercise the bug:
      * http://127.0.0.1:bad/v1 — reaches `_run_single` via the natural
        routing path (loopback IP is `is_local=True`).
      * http://localhost:bad/v1 with routing off — the kill switch path that
        the review cites verbatim. (With routing on, "localhost" matches the
        allowlisted-hostname list in policy.py with `is_local=False`, so an
        override without a budget key gets a "budget provider unresolved"
        FAIL record before `_run_single` is reached — a separate early
        rejection that already writes its own record.)
    """
    monkeypatch.setattr(core.litellm, "completion",
                        lambda **kwargs: pytest.fail("provider called"))
    prompt = "PRIVATE PROMPT for malformed port regression"

    # Natural routing path: loopback IP is_local=True; the malformed port
    # reaches _run_single and must not escape as an uncaught ValueError.
    monkeypatch.setattr(budget, "assess", lambda key: budget.Assessment(
        key, budget.GREEN, "observed", 0.0))
    result = core.run(RunRequest(override_model="openai/test",
                                 override_base_url="http://127.0.0.1:bad/v1",
                                 prompt=prompt, max_output_tokens=8, timeout_seconds=3))
    assert result.verdict == "FAIL"
    assert result.error == "ValueError: provider call failed"
    assert result.run_record_path
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert record["verdict"] == "FAIL"
    assert record["ok"] is False
    assert record["error"] == "ValueError: provider call failed"
    # Parse failed before populating — the record is honest about that.
    assert record["base_url"] is None
    # No prompt leak in the persisted JSON.
    assert prompt not in json.dumps(record)

    # Kill switch path with the reviewer's literal example.
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", "off")
    monkeypatch.setattr(budget, "assess", lambda key: pytest.fail("ledger read with kill switch off"))
    result = core.run(RunRequest(override_model="openai/test",
                                 override_base_url="http://localhost:bad/v1",
                                 prompt=prompt, max_output_tokens=8, timeout_seconds=3))
    assert result.verdict == "FAIL"
    assert result.error == "ValueError: provider call failed"
    assert result.run_record_path
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert record["verdict"] == "FAIL"
    assert record["ok"] is False
    assert record["error"] == "ValueError: provider call failed"
    assert record["base_url"] is None
    assert prompt not in json.dumps(record)


MALFORMED_OVERRIDE_URLS = [
    "http://[::1",                 # unmatched IPv6 bracket (reviewer's example)
    "http://[::1/v1",
    "http://::1]/v1",
    "http://[not-an-ip]:11434/v1",
    "http://127.0.0.1:bad/v1",     # non-numeric port
    "http://127.0.0.1:99999/v1",   # out-of-range port
    "http://127.0.0.1:-1/v1",
    "http://localhost:bad/v1",
    "http://",                     # empty host
    "http:///v1",
    "http://:8080/v1",
    "http://user@:80/v1",
    "http://a\uff03b/v1",          # NFKC-invalid netloc
    "ftp://127.0.0.1/v1",          # weird schemes
    "file:///etc/passwd",
    "javascript://127.0.0.1/%0aalert(1)",
    "127.0.0.1:11434/v1",          # no scheme
    "//127.0.0.1/v1",
    "not a url",
]


@pytest.mark.parametrize("routing", ["on", "off"])
@pytest.mark.parametrize("url", MALFORMED_OVERRIDE_URLS)
def test_malformed_override_url_never_escapes_as_valueerror(route_env, monkeypatch, url, routing):
    """Every malformed override URL ends like any other rejected override: a PolicyViolation,
    or a FAIL RunResult backed by a persisted FAIL RunRecord. Never a raw ValueError, never a
    provider call, never a prompt leaked into the record."""
    monkeypatch.setattr(core.litellm, "completion",
                        lambda **kwargs: pytest.fail("provider called"))
    monkeypatch.setattr(budget, "assess", lambda key: budget.Assessment(
        key, budget.GREEN, "observed", 0.0))
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", routing)
    prompt = "PRIVATE PROMPT for malformed url table"
    req = RunRequest(override_model="openai/test", override_base_url=url,
                     prompt=prompt, max_output_tokens=8, timeout_seconds=3)
    try:
        result = core.run(req)
    except policy.PolicyViolation:
        return  # rejected up front, same as any other refused override
    # A ValueError (or anything else) would have propagated and failed the test.
    assert result.verdict == "FAIL"
    assert result.run_record_path
    record = json.loads(Path(result.run_record_path).read_text(encoding="utf-8"))
    assert record["verdict"] == "FAIL" and record["ok"] is False
    assert record["error"]
    assert prompt not in json.dumps(record)


@pytest.mark.parametrize("routing", ["on", "off"])
def test_unmatched_ipv6_bracket_is_policy_violation(route_env, monkeypatch, routing):
    monkeypatch.setenv("AIYE_HTTP_BUDGET_ROUTING", routing)
    monkeypatch.setattr(core.litellm, "completion",
                        lambda **kwargs: pytest.fail("provider called"))
    with pytest.raises(policy.PolicyViolation):
        core.run(RunRequest(override_model="openai/test", override_base_url="http://[::1",
                            prompt="hello", max_output_tokens=8, timeout_seconds=3))


def test_gate_for_tolerates_unparseable_url():
    assert gates.gate_for("openai/test", "http://[::1") is None
