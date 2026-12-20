"""Core: run(RunRequest) -> RunResult. The one function the shell exists for.

Pipeline:
    validate request
    resolve profile OR override_model -> ResolvedCall
    policy.check(model, base_url, api_key_uri)
    resolve api_key secret (if URI)
    SHA-256 prompt (+ system)
    call litellm.completion(...)
    extract text + usage
    persist RunRecord JSON
    return RunResult

Fallback-chain execution is Phase 2 (needs the non-ollama providers wired).
Phase 1: single-provider call, no chain.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import litellm

from . import budget, gates, policy, secrets
from .contract import (
    RunRecord,
    RunRequest,
    RunResult,
    iso_now,
    make_run_id,
)
from .profiles import (ResolvedCall, budget_skip_reason, load_tiers,
                       resolve_profile_route, resolve_provider)


RUNS_ROOT = Path(r"C:\AI\llm\runs")  # inherits from local-llm-run.ps1 convention


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_error(exc: Exception) -> str:
    """Persist only bounded diagnostics; exception messages may contain prompt excerpts."""
    name = type(exc).__name__
    try:
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status_code", None)
    except Exception:  # Exception properties are provider controlled too.
        status = None
    status = status if type(status) is int and 100 <= status <= 599 else None
    lower = name.lower()
    if status in (401, 403) or any(word in lower for word in ("auth", "permission", "unauthorized")):
        message = "authentication failure"
    elif status == 429 or any(word in lower for word in ("ratelimit", "rate_limit", "toomanyrequests")):
        message = "rate limit failure"
    elif status in (408, 504) or "timeout" in lower or "timedout" in lower:
        message = "timeout failure"
    else:
        message = "provider call failed"
    return f"{name}: {message}" + (f" (HTTP {status})" if status is not None else "")


def _safe_base_url(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    parts = urlsplit(value)
    # Endpoint paths can also contain credentials; persist only the origin.
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port:
        host += f":{parts.port}"
    return urlunsplit((parts.scheme, host, "", "", ""))


def _routing_enabled() -> bool:
    return os.environ.get("AIYE_HTTP_BUDGET_ROUTING", "on").strip().lower() not in {"off", "0", "false", "no"}


def _override_hostname(base_url: Optional[str]) -> Optional[str]:
    """Hostname of an override URL. A URL urllib cannot parse (unmatched IPv6 bracket,
    NFKC-invalid netloc, ...) is a policy refusal like any other rejected override,
    never a raw ValueError escaping run()."""
    if not base_url:
        return None
    try:
        return urlsplit(base_url).hostname
    except ValueError:
        raise policy.PolicyViolation("override base_url is malformed") from None


def _resolve_call(req: RunRequest, routing_enabled: bool = True) -> ResolvedCall:
    if req.override_model:
        if not routing_enabled:
            # Kill switch: exactly the pre-routing behaviour (no budget identity, no mismatch gate).
            return ResolvedCall(
                provider_family="override",
                litellm_model=req.override_model,
                base_url=req.override_base_url,
                api_key_secret_uri=req.override_api_key_secret_uri,
            )
        model_gate = gates.provider_for_model(req.override_model)
        host_gate = gates.provider_for_host(_override_hostname(req.override_base_url))
        if model_gate and host_gate and model_gate != host_gate:
            raise policy.PolicyViolation("override model and endpoint belong to different gated providers")
        gate = model_gate or host_gate
        key = ("gigachat_ultra" if req.override_model.lower().startswith("gigachat/gigachat-3-ultra")
               else gate)
        return ResolvedCall(
            provider_family=key or "override",
            litellm_model=req.override_model,
            base_url=req.override_base_url,
            api_key_secret_uri=req.override_api_key_secret_uri,
            budget_key=key,
        )
    if req.provider:
        return resolve_provider(req.provider)
    raise ValueError("_resolve_call handles provider and override requests only")


def _resolve_route(req: RunRequest) -> tuple[list[ResolvedCall], dict[str, Any]]:
    enabled = _routing_enabled()
    if req.profile:
        return resolve_profile_route(req.profile, budget_routing=enabled)
    call = _resolve_call(req, enabled)
    decision = policy.check(call.litellm_model, call.base_url, call.api_key_secret_uri)
    if enabled and req.override_model and call.budget_key is None and not decision.is_local:
        return [], {"chosen": None, "skipped": [{"provider": "override",
                     "reason": "budget provider unresolved for remote override"}], "mode": "direct"}
    if enabled:
        assessment = budget.assess(call.budget_key or call.provider_family)
        if assessment.state == budget.EXHAUSTED:
            return [], {"chosen": None, "skipped": [{"provider": call.provider_family,
                         "reason": budget_skip_reason(assessment)}], "mode": "direct"}
    return [call], {"chosen": call.provider_family, "skipped": [],
                    "mode": "direct" if enabled else "disabled"}


def _build_messages(req: RunRequest) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    if req.system:
        msgs.append({"role": "system", "content": req.system})
    msgs.append({"role": "user", "content": req.prompt})
    return msgs


def _ollama_options(call: ResolvedCall, req: RunRequest) -> dict[str, Any]:
    """Ollama-specific knobs passed via `litellm.completion(..., **extra_body)`.

    LiteLLM forwards unknown params in `extra_body` to the Ollama OpenAI endpoint.
    """
    opts: dict[str, Any] = {}
    if call.context_tokens:
        opts["num_ctx"] = call.context_tokens
    if call.think is not None:
        opts["think"] = bool(call.think)
    return opts


def _persist_record(record: RunRecord) -> str:
    today = time.strftime("%Y-%m-%d")
    day_dir = RUNS_ROOT / today
    day_dir.mkdir(parents=True, exist_ok=True)
    stem = record.uuid_full[:12]
    path = day_dir / f"{stem}.json"
    data = asdict(record)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return str(path)


def _extract_text_and_usage(resp: Any) -> tuple[str, dict[str, Any]]:
    """Pull text + usage from a LiteLLM response (OpenAI-shaped)."""
    text = ""
    usage: dict[str, Any] = {}
    try:
        choices = resp["choices"] if isinstance(resp, dict) else resp.choices
        first = choices[0]
        msg = first["message"] if isinstance(first, dict) else first.message
        content = msg["content"] if isinstance(msg, dict) else msg.content
        if not content:
            # Qwen on vLLM (TyumGU) may put the whole answer into reasoning_content.
            content = (msg.get("reasoning_content") if isinstance(msg, dict)
                       else getattr(msg, "reasoning_content", None))
        text = content or ""
    except Exception:  # noqa: BLE001
        text = str(resp)
    try:
        u = resp["usage"] if isinstance(resp, dict) else resp.usage
        if u is not None:
            if isinstance(u, dict):
                usage = dict(u)
            else:
                usage = {
                    k: getattr(u, k)
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                    if hasattr(u, k)
                }
    except Exception:  # noqa: BLE001
        pass
    return text, usage


def enforce_tier(tier: Optional[str], decision: policy.HostDecision) -> None:
    """Tier flags are rules, not hints: T5 force_local must never leave the machine and T4 is
    operator-dispatched only (the router recommends it, nothing executes it automatically)."""
    if not tier:
        return
    t = load_tiers().get("tiers", {}).get(tier)
    if not t:
        return
    if t.get("operator_only"):
        raise policy.PolicyViolation(
            f"tier {tier} is operator-dispatched only: it is recommended, never executed automatically")
    if t.get("force_local") and not decision.is_local:
        raise policy.PolicyViolation(
            f"tier {tier} is force_local (private data) but the target is not local: {decision.reason}")


def _run_single(req: RunRequest, call: ResolvedCall, routing: dict[str, Any]) -> RunResult:

    # Policy gate — raises PolicyViolation on refuse
    decision = policy.check(call.litellm_model, call.base_url, call.api_key_secret_uri)
    enforce_tier(req.tier, decision)

    # Provenance pre-call
    run_id, host_id, uuid_full = make_run_id()
    prompt_sha = _sha256(req.prompt)
    system_sha = _sha256(req.system) if req.system else None

    record = RunRecord(
        run_id=run_id,
        host_id=host_id,
        uuid_full=uuid_full,
        timestamp=iso_now(),
        profile=req.profile,
        tier=req.tier,
        model=call.litellm_model,
        provider_family=call.provider_family,
        # Safe URL parse happens inside the try block below: a malformed port
        # (e.g. "http://localhost:bad/v1") raises ValueError on `.port`, and
        # that failure must produce a FAIL RunRecord, not escape uncaught.
        base_url=None,
        api_key_secret_uri=None,
        routing=routing,
        prompt_sha256=prompt_sha,
        prompt_bytes=len(req.prompt.encode("utf-8")),
        system_sha256=system_sha,
        system_bytes=len(req.system.encode("utf-8")) if req.system else None,
        max_output_tokens=req.max_output_tokens,
        timeout_seconds=req.timeout_seconds,
        temperature=req.temperature if req.temperature is not None else call.temperature,
        # Freeform metadata may repeat the prompt or contain a credential.
        response_format=None,
        # Receipt provenance requested by the caller is kept exactly as before.
        scene=req.scene,
        organ=req.organ,
        sources_read=list(req.sources),
        note=req.note,
    )

    # Make the call
    t0 = time.monotonic()
    try:
        # URL sanitization lives in the guarded region so a ValueError from
        # `urlsplit(...).port` (malformed port) becomes a FAIL RunRecord like
        # any other call failure instead of escaping uncaught.
        record.base_url = _safe_base_url(call.base_url)
        # Resolve only the selected candidate's secret, after policy and gate checks.
        api_key: Optional[str] = None
        if call.api_key_secret_uri:
            if call.api_key_secret_uri in ("ollama", "local-noauth", "none"):
                api_key = call.api_key_secret_uri
            elif call.api_key_secret_uri.startswith("secret://"):
                api_key = secrets.resolve(call.api_key_secret_uri)
            else:
                api_key = call.api_key_secret_uri
        kwargs: dict[str, Any] = {
            "model": call.litellm_model,
            "messages": _build_messages(req),
            "max_tokens": req.max_output_tokens,
            "timeout": req.timeout_seconds,
        }
        if call.base_url:
            kwargs["api_base"] = call.base_url
        if api_key:
            kwargs["api_key"] = api_key
        if req.temperature is not None:
            kwargs["temperature"] = req.temperature
        elif call.temperature is not None:
            kwargs["temperature"] = call.temperature
        if req.response_format:
            kwargs["response_format"] = req.response_format
        if call.provider_family == "ollama":
            ollama_opts = _ollama_options(call, req)
            if ollama_opts:
                # LiteLLM forwards extra_body to the underlying Ollama OpenAI endpoint
                kwargs["extra_body"] = {"options": ollama_opts}
                if "think" in ollama_opts:
                    kwargs["extra_body"]["think"] = ollama_opts.pop("think")
        elif call.provider_family == "llamacpp" and call.think is not None:
            # Qwen3 chat template switch, honoured by llama-server started with --jinja.
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": bool(call.think)}}

        previous_verify = litellm.ssl_verify
        if call.ca_bundle:
            litellm.ssl_verify = call.ca_bundle
        try:
            resp = litellm.completion(**kwargs)
        finally:
            litellm.ssl_verify = previous_verify
        text, usage = _extract_text_and_usage(resp)
        record.ok = True
        record.response_text_bytes = len(text.encode("utf-8"))
        record.response_text_sha256 = _sha256(text) if text else None
        record.response_text_preview = None
        record.usage = {key: value for key, value in usage.items()
                        if key in {"prompt_tokens", "completion_tokens", "total_tokens"}
                        and isinstance(value, (int, float)) and not isinstance(value, bool)}
        record.verdict = "RAW"
        wall = time.monotonic() - t0
        record.wall_seconds = round(wall, 3)
        rec_path = _persist_record(record)
        return RunResult(
            text=text,
            verdict="RAW",
            model_used=call.litellm_model,
            provider_family=call.provider_family,
            usage=usage,
            wall_seconds=record.wall_seconds,
            run_id=run_id,
            run_record_path=rec_path,
            tier=req.tier,
            routing=routing,
        )
    except Exception as e:  # noqa: BLE001
        wall = time.monotonic() - t0
        record.ok = False
        record.error = _safe_error(e)
        record.wall_seconds = round(wall, 3)
        record.verdict = "FAIL"
        rec_path = _persist_record(record)
        return RunResult(
            text="",
            verdict="FAIL",
            model_used=call.litellm_model,
            provider_family=call.provider_family,
            usage={},
            wall_seconds=record.wall_seconds,
            run_id=run_id,
            run_record_path=rec_path,
            error=record.error,
            tier=req.tier,
            routing=routing,
        )


def run(req: RunRequest) -> RunResult:
    req.validate()
    calls, routing = _resolve_route(req)
    if not calls:
        reason = "; ".join(str(item["reason"]) for item in routing["skipped"])
        error = reason or f"no allowed candidate for profile '{req.profile}'"
        run_id, host_id, uuid_full = make_run_id()
        record = RunRecord(
            run_id=run_id, host_id=host_id, uuid_full=uuid_full, timestamp=iso_now(),
            profile=req.profile, tier=req.tier, routing=routing,
            scene=req.scene, organ=req.organ, sources_read=list(req.sources), note=req.note,
            prompt_sha256=_sha256(req.prompt), prompt_bytes=len(req.prompt.encode("utf-8")),
            system_sha256=_sha256(req.system) if req.system else None,
            system_bytes=len(req.system.encode("utf-8")) if req.system else None,
            max_output_tokens=req.max_output_tokens, timeout_seconds=req.timeout_seconds,
            ok=False, error=error, verdict="FAIL",
        )
        path = _persist_record(record)
        return RunResult(text="", verdict="FAIL", model_used="", provider_family="",
                         usage={}, wall_seconds=0.0, run_id=run_id,
                         run_record_path=path, error=error, tier=req.tier, routing=routing)
    last: Optional[RunResult] = None
    for call in calls:
        attempt_routing = {"chosen": call.provider_family,
                           "skipped": list(routing["skipped"]), "mode": routing["mode"]}
        result = _run_single(req, call, attempt_routing)
        if result.verdict != "FAIL":
            return result
        last = result
        routing["skipped"].append({"provider": call.provider_family,
                                   "reason": "call failed"})
    assert last is not None
    return last
