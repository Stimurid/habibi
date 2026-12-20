"""Command-line entry: `python -m aorus_llm.cli <subcommand>` or `aorus-llm`.

Subcommands:
  run          — single call, prints text to stdout, record path to stderr
  put-secret   — store a secret via Proteus broker (prompts for plaintext)
  describe-secret — show metadata (never plaintext)
  delete-secret   — remove a secret
  resolve-tier    — print what a tier resolves to without calling
  list-profiles   — print known profile names + models
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import gates, secrets
from .policy import PolicyViolation
from .contract import RunRequest
from .core import run as core_run
from .profiles import load_profiles, resolve_profile, resolve_tier


def _cmd_run(args: argparse.Namespace) -> int:
    prompt = args.prompt
    if args.prompt_file:
        if args.prompt_file == "-":
            prompt = sys.stdin.read()
        else:
            prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt:
        print("ERROR: --prompt or --prompt-file required", file=sys.stderr)
        return 2
    system = None
    if args.system_file:
        if args.system_file == "-":
            system = sys.stdin.read()
        else:
            system = Path(args.system_file).read_text(encoding="utf-8")
    elif args.system:
        system = args.system

    req = RunRequest(
        profile=args.profile,
        provider=args.provider,
        override_model=args.override_model,
        override_base_url=args.override_base_url,
        override_api_key_secret_uri=args.override_api_key_secret_uri,
        tier=args.tier,
        prompt=prompt,
        system=system,
        max_output_tokens=args.max_tokens,
        timeout_seconds=args.timeout,
        temperature=args.temperature,
        scene=args.scene,
        organ=args.organ,
        sources=args.source or [],
        note=args.note,
    )
    try:
        result = core_run(req)
    except PolicyViolation as e:
        print(f"[policy] REFUSED: {e}", file=sys.stderr)
        return 3
    # text to stdout
    sys.stdout.write(result.text)
    if result.text and not result.text.endswith("\n"):
        sys.stdout.write("\n")
    # provenance line to stderr
    print(
        f"[{result.run_id}] verdict={result.verdict} model={result.model_used} "
        f"wall={result.wall_seconds}s record={result.run_record_path}",
        file=sys.stderr,
    )
    if result.error:
        print(f"[error] {result.error}", file=sys.stderr)
        return 1
    return 0


def _cmd_put_secret(args: argparse.Namespace) -> int:
    uri = args.uri
    if not uri.startswith("secret://"):
        print("ERROR: uri must start with secret://", file=sys.stderr)
        return 2
    plaintext = args.plaintext_from_stdin and sys.stdin.read().rstrip("\n") or None
    if not plaintext:
        plaintext = getpass.getpass(f"plaintext for {uri} (hidden): ")
    if not plaintext:
        print("ERROR: empty plaintext refused", file=sys.stderr)
        return 2
    meta = secrets.put(uri, plaintext, label=args.label)
    # Never print the plaintext back. Only metadata.
    print(json.dumps(meta, indent=2, ensure_ascii=False), file=sys.stdout)
    return 0


def _cmd_describe_secret(args: argparse.Namespace) -> int:
    meta = secrets.describe(args.uri)
    print(json.dumps(meta, indent=2, ensure_ascii=False))
    return 0


def _cmd_delete_secret(args: argparse.Namespace) -> int:
    ok = secrets.delete(args.uri)
    print(f"deleted={ok} uri={args.uri}")
    return 0 if ok else 1


def _cmd_resolve_tier(args: argparse.Namespace) -> int:
    rt = resolve_tier(args.tier)
    out = {
        "tier_id": rt.tier_id,
        "name": rt.name,
        "operator_only": rt.operator_only,
        "force_local": rt.force_local,
        "primary": {
            "provider_family": rt.primary_call.provider_family,
            "litellm_model": rt.primary_call.litellm_model,
            "base_url": rt.primary_call.base_url,
            "profile_name": rt.primary_call.profile_name,
        },
        "fallbacks": [
            {
                "provider_family": fb.provider_family,
                "litellm_model": fb.litellm_model,
                "profile_name": fb.profile_name,
            }
            for fb in rt.fallback_calls
        ],
        "budget_hint": rt.budget_hint,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_list_profiles(args: argparse.Namespace) -> int:
    data = load_profiles()
    for name, p in data.get("profiles", {}).items():
        local = p.get("local") or {}
        model = local.get("model", "—")
        provider = local.get("provider", "—")
        status = local.get("status", "active")
        print(f"{name:12s} {provider:10s} {model:30s} {status}")
    return 0


def _cmd_list_providers(args: argparse.Namespace) -> int:
    data = load_profiles()
    gate_state = gates.status()
    for name, p in data.get("remote_providers", {}).items():
        gate = gates.gate_for(p["litellm_model"], p.get("base_url"))
        g = gate_state.get(gate, {}) if gate else {}
        state = f"OPEN until {g['expires_at']}" if g.get("open") else "closed"
        print(f"{name:15s} {p['litellm_model']:36s} gate={gate}:{state}")
    return 0


def _cmd_provider(args: argparse.Namespace) -> int:
    """The hub's provider cool-down (services/aiye-local-executor/provider_cooldown.py): a provider that failed for its own reasons rests; clear = back now."""
    import time
    f = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor")) / "state" / "provider_cooldown.json"
    try:
        data = json.loads(f.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    if args.action == "clear":
        if args.provider not in data:
            print(f"{args.provider} is not in cool-down")
            return 1
        del data[args.provider]
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, f)
        print(f"{args.provider} cleared")
        return 0
    now = time.time()
    print(json.dumps({n: r for n, r in data.items() if r.get("until_ts") is None or r["until_ts"] > now}, ensure_ascii=False, indent=2))
    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    actor = f"{os.environ.get('USERNAME', '?')}@{os.environ.get('COMPUTERNAME', '?')}"
    try:
        if args.action == "open":
            entry = gates.open_gate(args.provider, args.hours, args.reason or "", actor)
            print(json.dumps({"provider": args.provider, **entry}, ensure_ascii=False, indent=2))
        elif args.action == "close":
            gates.close_gate(args.provider, actor)
            print(f"closed {args.provider}")
        elif args.action in ("default-open", "default-closed"):
            rec = gates.set_default(args.provider, args.action == "default-open", args.reason or "", actor)
            print(json.dumps({"provider": args.provider, **rec}, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(gates.status(), ensure_ascii=False, indent=2))
    except gates.GateError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    return 0


def _cmd_budget(args: argparse.Namespace) -> int:
    from datetime import datetime, timedelta, timezone

    from . import budget, collectors
    if args.action == "observe":
        if args.provider not in budget.WINDOWS or args.used_percent is None or not args.window_minutes:
            print("ERROR: observe needs <provider> --used-percent N --window-minutes M", file=sys.stderr)
            return 2
        resets = args.resets_at
        if args.resets_in_hours is not None:
            resets = (datetime.now(timezone.utc) + timedelta(hours=args.resets_in_hours)).isoformat(timespec="seconds")
        e = budget.record_observation(args.provider, args.used_percent / 100, args.window_minutes, resets, args.source)
        print(json.dumps(e, ensure_ascii=False))
        return 0
    if args.action == "model-stats":
        rows = budget.model_stats()
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        for r in rows:
            print(f"{r['provider']:10s} {r['model']:34s} jobs={r['jobs']:3d} tokens={r['tokens']:9d} "
                  f"avg_tok/job={r['avg_tokens_per_job']} avg_s/job={r['avg_seconds_per_job']}")
        return 0
    new = collectors.collect_all()
    if args.action == "collect":
        print(json.dumps(new, ensure_ascii=False, indent=2))
        return 0
    st = budget.status()
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    for name, a in st.items():
        used = "—" if a["used_fraction"] is None else f"{a['used_fraction'] * 100:.0f}%"
        fc = "" if a["forecast_fraction"] is None else f" forecast {a['forecast_fraction'] * 100:.0f}%"
        reset = f" resets {a['resets_at']}" if a["resets_at"] else ""
        cons = ""
        if a["basis"] == "unknown":
            cons = " consumed " + ", ".join(f"{int(w) // 60}h:{c['tokens']}tok/{c['requests']}req"
                                            for w, c in a["consumption"].items())
        print(f"{name:15s} {a['state']:9s} {a['basis']:9s} used {used}{fc}{reset}{cons}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aorus-llm", description="Governance shell over LiteLLM")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="single LLM call")
    p_run.add_argument("--profile", help="profile key from profiles.json (e.g. general)")
    p_run.add_argument("--provider", help="owner-gated remote provider (tyumgu, mai, gigachat); gate must be open")
    p_run.add_argument("--tier", help="tier id (T0..T5) — used as metadata; routing requires full chain (Phase 2)")
    p_run.add_argument("--override-model", help="full litellm model string, bypasses profile")
    p_run.add_argument("--override-base-url")
    p_run.add_argument("--override-api-key-secret-uri", help="secret:// URI")
    p_run.add_argument("--prompt")
    p_run.add_argument("--prompt-file")
    p_run.add_argument("--system")
    p_run.add_argument("--system-file")
    p_run.add_argument("--max-tokens", type=int, required=True)
    p_run.add_argument("--timeout", type=int, required=True)
    p_run.add_argument("--temperature", type=float)
    p_run.add_argument("--scene")
    p_run.add_argument("--organ")
    p_run.add_argument("--source", action="append", help="repeatable")
    p_run.add_argument("--note")
    p_run.set_defaults(func=_cmd_run)

    p_put = sub.add_parser("put-secret", help="store secret via Proteus broker")
    p_put.add_argument("uri", help="secret://NAME")
    p_put.add_argument("--label", help="human-readable label")
    p_put.add_argument("--plaintext-from-stdin", action="store_true",
                       help="read plaintext from stdin (no echo)")
    p_put.set_defaults(func=_cmd_put_secret)

    p_desc = sub.add_parser("describe-secret", help="show secret metadata (no plaintext)")
    p_desc.add_argument("uri")
    p_desc.set_defaults(func=_cmd_describe_secret)

    p_del = sub.add_parser("delete-secret", help="remove secret")
    p_del.add_argument("uri")
    p_del.set_defaults(func=_cmd_delete_secret)

    p_rt = sub.add_parser("resolve-tier", help="show what a tier resolves to")
    p_rt.add_argument("tier", help="T0..T5")
    p_rt.set_defaults(func=_cmd_resolve_tier)

    p_lp = sub.add_parser("list-profiles", help="list known profiles")
    p_lp.set_defaults(func=_cmd_list_profiles)

    p_lr = sub.add_parser("list-providers", help="list owner-gated remote providers and gate state")
    p_lr.set_defaults(func=_cmd_list_providers)

    p_bud = sub.add_parser("budget", help="budget ledger: status, collect evidence, record an observation")
    p_bud.add_argument("action", choices=("status", "collect", "observe", "model-stats"))
    p_bud.add_argument("provider", nargs="?")
    p_bud.add_argument("--used-percent", type=float)
    p_bud.add_argument("--window-minutes", type=int)
    p_bud.add_argument("--resets-at", help="ISO-8601 UTC")
    p_bud.add_argument("--resets-in-hours", type=float)
    p_bud.add_argument("--source", default="manual", help="dashboard | manual | api")
    p_bud.add_argument("--json", action="store_true")
    p_bud.set_defaults(func=_cmd_budget)

    p_gate = sub.add_parser("gate", help="owner gates for external providers (read live state with `gate status`)")
    p_gate.add_argument("action", choices=("status", "open", "close", "default-open", "default-closed"))
    p_gate.add_argument("provider", nargs="?", choices=sorted(gates.GATED))
    p_gate.add_argument("--hours", type=float, default=gates.DEFAULT_HOURS)
    p_gate.add_argument("--reason", help="required for open and default-open")
    p_gate.set_defaults(func=_cmd_gate)

    p_prov = sub.add_parser("provider", help="hub provider cool-down: `provider status`, `provider clear <name>`")
    p_prov.add_argument("action", choices=("status", "clear"))
    p_prov.add_argument("provider", nargs="?")
    p_prov.set_defaults(func=_cmd_provider)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
