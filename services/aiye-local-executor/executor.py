"""AIYE local executor v0.1: durable bounded CLI delegation, later owned by HESTIA.

No network listener, no OpenClaw configuration mutations, no production access.
A single Windows background supervisor consumes local job specifications.
Agents always run in an isolated Git worktree (when a repository is supplied).
"""
from __future__ import annotations

import argparse
import contextlib
import base64
import ctypes
import hashlib
import json
import math
import msvcrt
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

SOURCE = Path(__file__).resolve()
sys.path.insert(0, str(SOURCE.parents[2] / "packages" / "llm_shell" / "src"))
from aorus_llm import budget, collectors  # noqa: E402  (stdlib-only ledger shared with aorus_llm)
sys.path.insert(0, str(SOURCE.parent))
import callerinfo  # noqa: E402
import chiron_model_policy  # noqa: E402
import diagnose  # noqa: E402
import drive_tools  # noqa: E402
import drive_prefetch  # noqa: E402
import job_tools  # noqa: E402
import evolution_cycle  # noqa: E402
import ecology_preflight  # noqa: E402
import project_registry  # noqa: E402  (name -> canonical checkout; owner 2026-12-02)
import in_place  # noqa: E402  (a code job working in the project's own folder; owner 2026-12-02)
import inflight_reserve  # noqa: E402  (the 5% reserve counted with the jobs already running; owner 2026-12-02)
import ecology_cold_entry  # noqa: E402
import semantic_gate  # noqa: E402
import publication_manifest  # noqa: E402
import json_cache  # noqa: E402
import jobstats  # noqa: E402
import job_attribution  # noqa: E402
import dashboard  # noqa: E402
import outside_hub  # noqa: E402
import watch  # noqa: E402
import report  # noqa: E402
import pipeline  # noqa: E402
import snapshot_guard  # noqa: E402
import loop_engine  # noqa: E402
import loop_adapters  # noqa: E402
import handshake  # noqa: E402
import dupgate  # noqa: E402
import chat_reason  # noqa: E402
import toobig  # noqa: E402
import spendcap  # noqa: E402
import daily_token_cap  # noqa: E402
import direct  # noqa: E402
import gemini_run  # noqa: E402  (Gemini CLI wrapper: two keys, exact tokens, status file; owner 2026-12-08)
import agy_run  # noqa: E402  (Antigravity CLI wrapper: Hydrogen Low/Medium only; owner 2026-12-19)
import indago_job  # noqa: E402
import pin  # noqa: E402
import swarm_lane  # noqa: E402  (swarm orders of ChatGPT go to the free lane; owner 2026-12-26)
import pacing  # noqa: E402  (paid executors ahead of their weekly window are closed to low-priority orders; owner 2026-12-26)
import plan  # noqa: E402
import block  # noqa: E402
import seshat_archive_guard  # noqa: E402
import verdicts  # noqa: E402
import organ_jobs  # noqa: E402
import completion_contract  # noqa: E402
import tyumgu_proxy  # noqa: E402
import tyumgu_agent  # noqa: E402
import mai_agent  # noqa: E402
import provider_catalog  # noqa: E402
import provider_cooldown  # noqa: E402  (a provider that failed for its own reasons rests for a while; 2026-12-18)
import tyumgu_queue  # noqa: E402
import ticket_gate  # noqa: E402
import bugreports  # noqa: E402
import command_grants  # noqa: E402
import reachability  # noqa: E402
import local_backends  # noqa: E402
import local_llm  # noqa: E402
import remote_host  # noqa: E402
import remote_transport  # noqa: E402
import indago_job  # noqa: E402
import turn_trace  # noqa: E402
import rework  # noqa: E402
import repair_review  # noqa: E402
import top_gate  # noqa: E402
import models_check  # noqa: E402
import worktree_janitor  # noqa: E402
import windows_shell  # noqa: E402
from handoff_policy import handoff  # noqa: E402
import web_order  # noqa: E402
import provider_outage  # noqa: E402
import auth_registry  # noqa: E402
import hidden_console  # noqa: E402
DEFAULT_ROOT = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor"))
LIVE_SOURCE_GUARD_ENV = "AIYE_LIVE_SOURCE_GUARD"   # HUB-LIVE-SOURCE-GUARD-001 kill switch: "off" disables the whole guard
SOURCE_MISMATCH_ENV = "AIYE_SOURCE_MISMATCH"
STALE_BASE_ENV = "AIYE_STALE_BASE"
STALE_BASE_COMMITS_ENV = "AIYE_STALE_BASE_COMMITS"
PROVIDERS = ("claude", "cursor", "codex", "codex2", "opencode", "openrouter", "tyumgu", "anthropic", "kimi", "gemini", "mai", "local", "gemini_web", "deepseek_web", "qwen_web", "zai_web", "agy")
# tyumgu = the university's shared vLLM (Qwen 27B, a mid-tier model; also the production primary of several projects): the opencode CLI with a custom
# OpenAI-compatible provider, usable ONLY while the owner's gate is open (a closed gate blocks it, see block.GATED_AGENTS); one job at a time.
TYUMGU_KEY_URI = "secret://llm/tyumgu/queue-token"
LOCAL_BASE_URL = os.environ.get("AIYE_LOCAL_LLM_URL", "http://127.0.0.1:8089/v1")
LOCAL_MODEL = "local/qwen4-35b-a3b"
LOCAL_TEMPERATURE = 0.3
LOCAL_DEFAULT_SECONDS = 3600
LOCAL_CODE_FLOOR_SECONDS = 3600      # an explicit shorter limit on a local code job is raised to this
TYUMGU_BASE_URL = __import__("tyumgu_endpoint").base_url()
TYUMGU_MODEL = "qwen3.8-27b-w4a16-awq"
# mai = Moscow Aviation Institute OpenAI-compatible LiteLLM proxy. DIRECT answer-only
# (classification/extraction/reasoning/code-review) plus a small-code mai_agent.py path
# (routing_rules.json mai_miniagent). Both children resolve secret://llm/mai/api-key
# themselves. The key never enters the child environment. Behind the owner's gate `mai`
# (block.GATED_AGENTS). Tests may patch MAI_BASE_URL.
MAI_KEY_URI = "secret://llm/mai/api-key"
MAI_BASE_URL = "https://api-ai.mai.ru/v1"
MAI_CHILD_SECRET_ENV = ("QUINTA_MAI_API_KEY", "MAI_API_KEY", "MAI_TOKEN")
MAI_MODELS = {
    # Last-resort defaults only (2026-11-24: the proxy dropped Qwen3.5-122B-A10B and qwen3.6-35b-a3b). Live limits come from provider_catalog.model_limits().
    "qwen3.8-flash-next": {"name": "Qwen 3.8 Flash Next", "limit": {"context": 262144, "output": 16384}},
    # qwen3.8-27b thinks before it answers and the output cap counts the thinking: at 16384 a long review (89 KB inventory, bug-01MAC0J09K, jx-76da19b5dadf)
    # spent all of it on reasoning, finish=length, 0 visible characters. 32768 leaves room for the answer.
    "qwen3.8-27b": {"name": "Qwen 3.8 27B", "limit": {"context": 262144, "output": 32768}},
    "DeepSeek-V4-Flash": {"name": "DeepSeek V4 Flash", "limit": {"context": 1048576, "output": 16384}},
}
# openrouter = "tier 4" (owner 2026-10-13): the opencode CLI on OpenRouter FREE models only (hard rule below), for second/third-level
# sub-tasks of the models that took the upper level; it never spends money because only ids ending in ":free" are accepted.
OPENROUTER_KEY_URI = "secret://llm/openrouter/api-key"
# anthropic = the opencode CLI on the Anthropic API with the owner's Console key (credit of the Team plan), ONE model: Claude Sonnet 5.5 (owner 2026-10-15, a trial
# up to 10 USD). Behind the owner's gate `anthropic_api` (block.GATED_AGENTS) and behind a hub-side spend cap (spendcap.py); one job at a time.
ANTHROPIC_KEY_URI = "secret://llm/anthropic/api-key"
ANTHROPIC_MODEL = "anthropic/claude-sonnet-5-5"
MINIMAX_BASE_URL = "https://api.minimaxi.chat/v1"
# codex2 = the same Codex CLI signed in to the second (Plus) ChatGPT account through its own CODEX_HOME
CODEX2_HOME = Path(os.environ.get("AIYE_CODEX2_HOME", r"C:\AI\llm\codex-home-2"))
# codex = the same CLI on the BUSINESS (account2) account. The default ~/.codex is not its home: the owner's Codex app switches the account of that folder
# (2026-11-08 15:20Z it was switched to the Plus account and Codex became the same account as Codex 2: identical limits, one account drained twice).
# So the hub pins the live profile folder of the Business account; without a login there it falls back to the default home as before.
CODEX1_HOME = Path(os.environ.get("AIYE_CODEX1_HOME", str(Path.home() / ".codex-profiles" / "account2")))


def codex1_home() -> Path | None:
    return CODEX1_HOME if (CODEX1_HOME / "auth.json").is_file() else None
AUTO = "auto"
KINDS = ("classification", "extraction", "reasoning", "code", "code-review", "structured", "indago-hunt", "indago-fulltext", "unknown")
ROUTING_RULES = SOURCE.parent / "routing_rules.json"
MODEL_TIERS = SOURCE.parent / "models.json"
with contextlib.suppress(OSError, ValueError, TypeError):
    budget.apply_reserve_file(json.loads(ROUTING_RULES.read_text(encoding="utf-8-sig")))
NOT_READY = {"NOT_AUTHENTICATED", "NO_CREDENTIALS", "FAILED_AUTH"}
TERMINAL = {"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"}
# finalize/autorepair writes continuation.json a median 93 s (p90 201 s) after STATE_FAILED; 8 s
# cancelled the review before the author retry existed (od-5c60e55d92e5, HUB-OPENCODE-BASH-ASK-001).
DEPENDENCY_SETTLE_GRACE_SECONDS = 900
MAX_SECONDS = 14400                # default ceiling for existing jobs
MAX_LONG_MINIMAX_SECONDS = 21600   # explicitly requested, scoped MiniMax code jobs only
# owner 2026-12-22 (audit H4/K13): the default wall-clock limit when the caller gave none was 900 s and cut the owner's long
# jobs without his command. It is an hour now; the ceiling above and the per-model floors in models.json are unchanged.
DEFAULT_MAX_SECONDS = 3600
# K12 (owner 2026-12-22, 'zero waste: never discard work, always repair on top'): the reasons that mean
# "the job failed, but its edits are real and must survive as a snapshot on the job's own branch".
SCOPE_VIOLATION_PREFIXES = ("PATH_SCOPE_VIOLATION", "FIX_SCOPE_VIOLATION", "LOOP_SCOPE_VIOLATION")
# A dependency verdict that is NOT a green result: the predecessor failed, but it left a snapshot that a
# follow-up job may continue from. Only a continuation (a code job that starts from that snapshot) is
# released; a reader still waits for a green predecessor.
CONTINUABLE = "CONTINUABLE"


def long_minimax(spec: dict[str, Any]) -> bool:
    """Opt in by requesting >4h on a bounded MiniMax code job; never expand authority."""
    return (spec.get("agent") == "opencode" and spec.get("mode") == "code"
            and str(spec.get("model") or "").startswith("minimax/")
            and bool(spec.get("repo")) and bool(spec.get("path_scope"))
            and not any(spec.get(k) for k in ("in_place", "sensitive", "experiment", "branch_work_id"))
            and MAX_SECONDS < int(spec.get("max_seconds") or 0) <= MAX_LONG_MINIMAX_SECONDS)

# Cloud CLIs only (local models never run here, so one_heavy_process is not at stake).
# claude gets one slot: it shares the Team plan quota with the owner's interactive sessions.
# Capacity (doubled 2026-10-11 on the owner's request). One shared pool of `total` slots plus a cap per CLI; override
# without a code change in <root>/slots.json (same keys). When the machine is short of free RAM the pool shrinks to
# `low_memory_total` so a burst of CLI processes cannot push it over (the RAM, not the GPU, was the 2026-10-11 bottleneck).
DEFAULT_SLOTS: dict[str, Any] = {
    "total": 6,
    "per_agent": {"claude": 2, "codex": 4, "codex2": 2, "cursor": 4, "opencode": 3, "openrouter": 2, "tyumgu": 1, "anthropic": 1, "kimi": 2, "gemini": 2, "mai": 2, "local": local_llm.PARALLEL, "gemini_web": 1, "deepseek_web": 1, "qwen_web": 1, "zai_web": 1, "agy": 1},
    "reserved_for_children": 2,   # top-level jobs may hold at most total-reserved, so a parent waiting on a child can't starve it
    "min_free_gb": 1.0,           # available physical RAM below this -> pool shrinks
    "min_commit_free_gb": 4.0,    # remaining commit (RAM + pagefile) below this -> pool shrinks
    "low_memory_total": 3,
}
SLOTS_TOTAL = DEFAULT_SLOTS["total"]
SLOTS_PER_AGENT = DEFAULT_SLOTS["per_agent"]
RESERVED_FOR_CHILDREN = DEFAULT_SLOTS["reserved_for_children"]
MAX_DEPTH = 2
_append_lock = threading.Lock()
_git_lock = threading.Lock()
_retry_lock = threading.Lock()
# The supervisor runs detached (no console), so every console child would otherwise
# get a new visible window that steals the owner's keyboard focus.
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
POLICY = ecology_cold_entry.POLICY_TEXT

def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def json_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex[:8] + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())  # without this a power loss can leave the renamed file zero-filled (NTFS): seen 2026-10-12
        # On Windows a concurrent dashboard/status reader can briefly hold the destination without FILE_SHARE_DELETE.
        # A single sharing violation used to kill the whole supervisor (observed repeatedly on 2026-12-11/12).  Keep the
        # atomic replace, but tolerate that short reader race instead of turning it into panel downtime.
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(min(0.005 * (attempt + 1), 0.05))
    finally:
        # A failed replace must not accumulate supervisor.json.<id>.tmp files indefinitely.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

def json_read(path: Path) -> dict[str, Any]:
    # utf-8-sig: callers on Windows PowerShell 5.1 write JSON with a BOM (Out-File/Set-Content -Encoding UTF8); a BOM must not
    # break an intake (2026-10-12: aiye-exec submit died on a BOM-prefixed acceptance-criteria file, no job id, raw traceback)
    return json_cache.read(path)   # parsed again only when the file changed; every caller gets its own copy

def json_read_safe(path: Path, default: Any = None) -> Any:
    """Like json_read, but a missing, unreadable, zero-filled or truncated file yields `default` instead of an exception:
    state files can be damaged by a crash and one bad file must never take the supervisor down."""
    try:
        return json_read(path)
    except (OSError, ValueError, UnicodeError):
        return default

def root_init(root: Path) -> None:
    for item in ("jobs", "worktrees", "logs"):
        (root / item).mkdir(parents=True, exist_ok=True)

def _treasurer_paused(root: Path, klass: str) -> dict[str, Any] | None:
    """HUB-TREASURER-001: a tiny, isolated, stdlib-only read of Harpagon's own state file.
    No import of the sibling hub-treasurer package, so a problem there can never break a submit.
    Missing/corrupt file or unparsable timestamp = not paused."""
    try:
        data = json_read_safe(root / "treasurer" / "class_pause.json", {}) or {}
        entry = data.get(klass)
        if not entry:
            return None
        until = datetime.fromisoformat(str(entry["until"]).replace("Z", "+00:00"))
        return entry if datetime.now(timezone.utc) < until else None
    except Exception:  # noqa: BLE001
        return None


def _treasurer_human_lines(root: Path) -> list[str]:
    """Doctor's HUMAN: lines from Harpagon (HUB-TREASURER-001). Read-only, never runs a tick."""
    try:
        sys.path.insert(0, str(SOURCE.parents[1] / "hub-treasurer"))
        import treasurer
        return treasurer.human_lines(root)
    except Exception:  # noqa: BLE001
        return []


def event(root: Path, kind: str, job_id: str = "", **fields: Any) -> None:
    record = {"at": utc(), "kind": kind, "job_id": job_id, **fields}
    path = root / "logs" / "events.jsonl"
    with _append_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

def git(repo: Path, *args: str, timeout: int = 30, raw: bool = False,
        env: dict[str, str] | None = None) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=NO_WINDOW, **({"env": env} if env is not None else {}))
    if p.returncode != 0:
        raise RuntimeError("git " + " ".join(args) + " failed: " + p.stderr[-900:])
    # raw keeps the leading column of `status` lines: " M file" must not become "M file"
    return p.stdout.rstrip() if raw else p.stdout.strip()

def live_source_file(root: Path) -> Path:
    return root / "live_source.json"


def enforce_live_source(root: Path, action: str, force: bool = False, source_root: Path | None = None) -> None:
    """HUB-LIVE-SOURCE-GUARD-001: refuse `start`/`daemon`/`restart` (and the takeover handover inside it) when
    <root>/live_source.json (written by `set-live-source`, the hub's own data, never committed) names a live
    checkout and THIS process is running from a different one. Without this, a stale shared-tree checkout can
    `--takeover` the lock from the live supervisor and silently undo every fix only present in the live tree.
    AIYE_LIVE_SOURCE_GUARD=off is the kill switch (skips the check entirely, no event). --force-source
    (force=True) lets one call through; the mismatch is still recorded either way so a misfire is visible."""
    if os.environ.get(LIVE_SOURCE_GUARD_ENV, "").lower() == "off":
        return
    cfg = json_read_safe(live_source_file(root), None)
    if not cfg or not cfg.get("path"):
        return
    live_path = Path(cfg["path"]).resolve()
    source_root = (source_root or SOURCE.parents[2]).resolve()
    if source_root.is_relative_to(live_path):
        return
    event(root, "SUPERVISOR_SOURCE_REFUSED", action=action, argv=sys.argv[:20], cwd=os.getcwd(),
          source_root=str(source_root), live_path=str(live_path), branch=cfg.get("branch"), forced=bool(force))
    if force:
        return
    raise ValueError(
        f"SUPERVISOR_SOURCE_REFUSED: refusing to {action} from {source_root}; the live source is {live_path} "
        f"(branch {cfg.get('branch') or '?'}). Run it from the live checkout instead, e.g.:\n"
        f"  cd \"{live_path}\"\n"
        f"  {sys.executable} services\\aiye-local-executor\\executor.py --root \"{root}\" {action}\n"
        "or pass --force-source to override once (the mismatch is recorded regardless)."
    )


def submit_source_guard(root: Path) -> dict[str, Any] | None:
    """Warn when this submit CLI and the running supervisor come from different checkouts.

    The live-source guard above protects supervisor lifecycle operations. This is the
    complementary intake guard: it does not assume live_source.json is configured and
    compares the actual CLI checkout with the source recorded by the supervisor.
    """
    supervisor = json_read_safe(root / "supervisor.json", {}) or {}
    running_source = supervisor.get("source_root")
    if not running_source:
        return None
    try:
        cli_source = Path(git(SOURCE.parent, "rev-parse", "--show-toplevel", timeout=10)).resolve()
        running = Path(str(running_source)).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if cli_source == running:
        return None
    message = (f"source mismatch: this submit CLI runs from {cli_source}, while the supervisor runs from {running}. "
               "Run submit from the supervisor checkout or restart the supervisor from the intended live source.")
    print(message, file=sys.stderr)
    if os.environ.get(SOURCE_MISMATCH_ENV, "warn").lower() == "refuse":
        raise ValueError("SOURCE_MISMATCH_REFUSED: " + message)
    return {"code": "source_mismatch", "level": "warn", "message": message,
            "suggest": {"cli_source_root": str(cli_source), "supervisor_source_root": str(running)}}


def _hub_generated_submit(raw: dict[str, Any], *, internal: bool, nested: bool) -> bool:
    """The same intake boundary used by one-shot gates: Hub-created continuations are exempt."""
    return bool(internal or nested or raw.get("order_id") or raw.get("depth") or raw.get("parent")
                or raw.get("retry_of") or raw.get("fix_for") or raw.get("_hub_coding_child")
                or raw.get("_restart_resume"))


def stale_base_guard(clean: dict[str, Any], raw: dict[str, Any], *, internal: bool, nested: bool,
                     root: Path | None = None) -> dict[str, Any] | None:
    """Warn/refuse when an independent job starts far behind the repository's default base."""
    if (_hub_generated_submit(raw, internal=internal, nested=nested) or not clean.get("repo")
            or clean.get("ref") == "@after" or not clean.get("base_sha")):
        return None
    repo = Path(clean["repo"])
    try:
        main_ref, main_sha, _ = resolve_default_base(repo, root)
        ahead_s, behind_s = git(repo, "rev-list", "--left-right", "--count",
                                f"{clean['base_sha']}...{main_sha}", timeout=10).split()
        ahead, behind = int(ahead_s), int(behind_s)
        threshold = max(0, int(os.environ.get(STALE_BASE_COMMITS_ENV, "20")))
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if behind < threshold:
        return None
    message = (f"base {clean['base_ref']} is {behind} commits behind and {ahead} ahead of {main_ref}; "
               f"rebuild the branch from {main_ref} (пересоберите ветку от {main_ref}) before submitting.")
    if os.environ.get(STALE_BASE_ENV, "warn").lower() == "refuse":
        raise ValueError("STALE_BASE_REFUSED: " + message)
    return {"code": "stale_base", "level": "warn", "message": message,
            "suggest": {"ahead": ahead, "behind": behind, "threshold": threshold,
                        "base_ref": clean["base_ref"], "main_ref": main_ref}}


def checked_repo(path: str) -> Path:
    return ecology_preflight.resolve_repo(path)

def provider_change(root: Path):
    """Callback for reachability flips: log the event; on RECOVERY the provider is simply back in routing (it is no longer 'not ready') and repair cases
    that had been told to avoid it are forgiven, so the queue uses it again without anybody touching anything (owner 2026-10-14)."""
    def on_change(name: str, ok: bool, detail: str) -> None:
        event(root, "PROVIDER_RECOVERED" if ok else "PROVIDER_UNREACHABLE", provider=name, detail=str(detail)[:160])
        if ok:
            with contextlib.suppress(Exception):
                evolution_cycle.forgive_provider(root, name)
    return on_change


def not_ready_providers(root: Path | None) -> set[str]:
    """Providers that must not get new work: no login (readiness receipt) or a server that does not answer (reachability probe, see reachability.py)."""
    down = (set(reachability.unreachable(root)) | set(provider_cooldown.active(root))) if root else set()
    path = root / "provider-readiness.json" if root else None
    if not path or not path.exists():
        return down
    providers = json_read(path).get("providers", {})
    return down | {name for name, p in providers.items()
                   if p.get("auth") in NOT_READY or p.get("audit") in NOT_READY}

def rule_matches(when: dict[str, Any], task: dict[str, Any]) -> bool:
    for key, want in when.items():
        if key == "kind_any":
            if task["kind"] not in want:
                return False
        elif task.get(key) != want:
            return False
    return True

def budget_key_of(agent: str, model: str) -> str:
    """Which budget a candidate draws on: Cursor's cheap/Auto models use their own pool, separate from its named-model API pool."""
    if agent == "cursor" and (not model or model == "auto" or model == cheap_model_of("cursor")):
        return "cursor_auto"
    if agent == "anthropic":
        return "anthropic_api"                       # the budget ledger knows the credit under this name
    if agent == "kimi":
        return "opencode_kimi"                       # opencode CLI on the Kimi Pro subscription (owner 2026-11-02), its own budget row next to opencode MiniMax
    if agent == "opencode" and (model or "").lower().startswith("kimi/"):
        return "opencode_kimi"                       # same pool when Kimi is reached through the shared opencode CLI by a kimi/ model id
    return agent


WEB_CHAT_AGENTS = ("gemini_web", "deepseek_web", "qwen_web", "zai_web")   # free web chats through chat_dom: answer-only, explicit --agent (deepseek/qwen/zai are in no routing rule)
FREE_ANSWER_AGENTS = frozenset({"openrouter", "tyumgu", "mai", *WEB_CHAT_AGENTS})
# External institute/university servers: never take a job marked sensitive (prompts leave the machine).
EXTERNAL_SERVER_AGENTS = frozenset({"tyumgu", "mai", *WEB_CHAT_AGENTS})


def edits_repository(task: dict[str, Any]) -> bool:
    """A repository code job is an edit even when allow_edits was omitted."""
    return bool(task.get("allow_edits") or
                (task.get("repo") and task.get("mode") == "code") or
                (task.get("repo") and task.get("kind") == "code"))


SAMPLE_EDIT_SIZES = frozenset({"tiny", "small"})


def sample_unit_ok(task: dict[str, Any]) -> bool:
    """Repo-edit sampling is only for a tiny/small unit (owner 2026-10-22)."""
    size = str(task.get("unit_size") or "")
    if size not in SIZE_BUCKETS:
        size = classify_unit_size(int(task.get("prompt_chars") or 0))
    return size in SAMPLE_EDIT_SIZES


def balance_enabled() -> bool:
    return os.environ.get("AIYE_BALANCE", "on").strip().lower() not in {"off", "0", "false", "no"}


def share_state(root: Path | None, rules: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Trailing 24 hour share of auto decisions; explicit and pinned jobs do not count.

    Sampled providers (tyumgu, openrouter) feed the share with their SAMPLE decisions on top
    of any ROUTE decisions: a provider that only ever comes through sampling shows up under its
    own row just like a routed one. The breakdown is exposed as `sampled_counts` so the CLI/dashboard
    can show 'openrouter 28% sampled' without re-scanning the jobs folder."""
    targets = {k: float(v) for k, v in rules.get("shares", {}).items()
               if not k.startswith("_") and isinstance(v, (int, float))}
    counts: dict[str, int] = {}
    sampled_counts: dict[str, int] = {}
    if root is not None:
        current = now or datetime.now(timezone.utc)
        since = current - timedelta(hours=24)
        for folder in (root / "jobs").glob("jx-*"):
            spec = json_read_safe(folder / "spec.json", {}) or {}
            try:
                created = datetime.fromisoformat(spec["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                routing = spec.get("routing") or {}
                if not since <= created <= current or routing.get("decision") not in ("ROUTE", "SAMPLE") or spec.get("agent_locked"):
                    continue
                key = budget_key_of(spec["agent"], spec.get("model") or "")
                counts[key] = counts.get(key, 0) + 1
                if routing.get("decision") == "SAMPLE":
                    sampled_counts[key] = sampled_counts.get(key, 0) + 1
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
    total = sum(counts.values())
    rows = {key: {"count": counts.get(key, 0), "target": target,
                  "share": counts.get(key, 0) / total if total else 0.0,
                  "gap": target - (counts.get(key, 0) / total if total else 0.0),
                  "sampled": sampled_counts.get(key, 0),
                  "sampled_share": sampled_counts.get(key, 0) / total if total else 0.0}
            for key, target in targets.items()}
    return {"enabled": balance_enabled(), "total": total, "rows": rows,
            "sampled_total": sum(sampled_counts.values())}


def sampling_enabled() -> bool:
    return os.environ.get("AIYE_SAMPLING", "on").strip().lower() not in {"off", "0", "false", "no"}


def top_gate_history(root: Path | None, ticket: str | None, role: str) -> list[dict[str, Any]]:
    """Prior same-ticket+role job records for top_gate.assess's escalation-by-failure signal
    (B23, 2026-11-21). Read-only; only folders whose spec matches are opened further."""
    out: list[dict[str, Any]] = []
    if root is None or not ticket:
        return out
    for folder in sorted((root / "jobs").glob("jx-*")):
        spec = json_read_safe(folder / "spec.json", {}) or {}
        if spec.get("ticket") != ticket or str(spec.get("role") or "").lower() != str(role or "").lower():
            continue
        receipt = json_read_safe(folder / "receipt.json", {}) or {}
        if not receipt:
            continue                                   # still queued/running: no outcome yet
        rating = json_read_safe(folder / "rating.json", {}) or {}
        out.append({"job_id": spec.get("job_id", folder.name), "ticket": ticket, "role": role,
                    "rating": rating.get("verdict"), "quality": receipt.get("quality"),
                    "max_turns_exhausted": bool((receipt.get("diagnosis") or {}).get("max_turns_exhausted")
                                                or receipt.get("max_turns_exhausted"))})
    return out


def top_gate_population(root: Path | None, now: datetime | None = None) -> list[dict[str, Any]]:
    """Trailing-24h population for top_gate.rate_cap (HUB-TOPGATE-002 item 3): every job's
    (role, model_tier), for jobs created in the last 24h that are auto-routed or explicitly-named
    (an owner PINNED decision is excluded - see share_state above for the same distinction) and not
    a deliberate experiment (resolve_model: 'the experiment channel owns its own choice'). Read-only,
    filesystem-backed; top_gate.rate_cap stays pure and takes this list as caller-gathered evidence."""
    out: list[dict[str, Any]] = []
    if root is None:
        return out
    current = now or datetime.now(timezone.utc)
    since = current - timedelta(hours=24)
    for folder in (root / "jobs").glob("jx-*"):
        spec = json_read_safe(folder / "spec.json", {}) or {}
        try:
            created = datetime.fromisoformat(spec["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            continue
        if not since <= created <= current or spec.get("experiment"):
            continue
        if (spec.get("routing") or {}).get("decision") == "PINNED":
            continue
        out.append({"role": spec.get("role"), "model_tier": spec.get("model_tier")})
    return out


def sample_pick(root: Path | None, task: dict[str, Any], rules: dict[str, Any], blocked: set[str], avoid: set[str]) -> dict[str, Any] | None:
    """Every Nth eligible job goes to a model that would otherwise rarely be chosen (routing_rules.json `sampling`). The counter lives in
    <root>/sampling.json and only counts jobs that could really have gone there, so the share is exact. `every` accepts a fractional value: the job is sampled
    when floor(count/every) > floor((count-1)/every), so two providers on every 3.5 land on the same counts (4, 7, 11, 14, ...). A per-kind `model_by_kind`
    overrides the default `model` so a sampled provider can carry different ids for code/reasoning/extraction.

    Owner 2026-10-18: a sampled job may edit a repository (the experiment channel; the explicit
    refusal of `agent=openrouter|tyumgu` for repo edits and the share-ordering keep their refusal).
    Owner 2026-10-22: only a tiny/small unit. Medium-or-larger repo edits stay on the ordinary
    floor; MiniMax/TyumGU/openrouter may still code those small units (coding_floor stays unset
    for them). When a sampled provider's free model cannot run a tool-calling code agent reliably,
    its real work gets handed to another provider through the autorepair path (owner: 'failures of
    sampled providers are the signal; the real work is handed over to another provider')."""
    if root is None or not sampling_enabled() or task.get("sensitive") or task.get("long_context") or task.get("structured"):
        return None
    for agent, s in ((rules.get("sampling") or {}).items()):
        if agent.startswith("_") or not isinstance(s, dict) or agent not in PROVIDERS or agent in blocked or agent in avoid:
            continue
        if int(task.get("prompt_chars") or 0) > int(s.get("max_prompt_chars") or 10 ** 9):
            continue                                    # the CLI's own preamble and tools already take ~20k of the 32k window: only short prompts fit
        if edits_repository(task) and not sample_unit_ok(task):
            continue                                    # large repo edits are not the experiment channel
        kinds = s.get("kinds")
        if kinds and task.get("kind", "unknown") not in kinds:
            continue
        if s.get("skip_top") and (str(task.get("role") or "") in ("analyze", "plan") or task.get("extra_high")
                                  or str(task.get("model_tier") or "") in ("premium", "extra")):
            continue                                    # a top-tier job never goes to a free sampled model (owner 2026-12-14)
        if s.get("only_if_slot_free"):
            with contextlib.suppress(Exception):
                row = agent_load(root).get(agent) or {}
                if int(row.get("running") or 0) + int(row.get("queued") or 0) >= int(row.get("cap") or 1):
                    continue                            # its slot is closed: the job goes down the ordinary rule instead of waiting here
        if agent in ("mai", *WEB_CHAT_AGENTS) and not direct.eligible(agent, str(task.get("mode") or "audit"), task,
                                                                 int(task.get("prompt_chars") or 0)):
            continue
        if (agent in FREE_ANSWER_AGENTS and root is not None
                and has_paid_author(root, task.get("after"), list(task.get("also_after") or []))):
            continue
        model = sample_model_for(s, task.get("kind", "unknown"), str(task.get("role") or ""))
        # A sampled model that models_check reports gone from the CLI catalogue would die at once with
        # "Model not found" (jx-a8cd9e2cdb79: openrouter/cohere/north-mini-code:free); route() already
        # drops such candidates, sampling must too, and the counter must not be bumped for it.
        if model and model in models_check.missing_ids(root):
            continue
        if (not model or is_model_blocked(root, agent, model) or
                (coding_ceiling_enabled() and is_coding_work(str(task.get("role") or ""), str(task.get("kind") or ""), str(task.get("mode") or ""),
                                                             bool(task.get("edits_source")))
                 and not coding_model_allowed(agent, model))):
            continue
        count = sampling_bump(root, agent)
        if count is None:
            return None          # the counter is busy or unwritable: never block a submit, skip sampling this time
        if sampling_threshold(count, s.get("every")):
            if budget.assess(budget_key_of(agent, model)).state == budget.EXHAUSTED:
                continue
            return {"agent": agent, "model": model, "every": float(s.get("every") or 4)}
    return None


SAMPLING_LOCK_TIMEOUT = 1.0          # seconds; a submit never waits longer than this for the sampling counter
_sampling_thread_lock = threading.Lock()


def sampling_bump(root: Path, agent: str) -> int | None:
    """Atomically read-increment-write <root>/sampling.json for one agent and return the new count.

    The whole read-modify-write runs under an OS file lock (<root>/sampling.lock, msvcrt byte lock: safe across processes, e.g. the supervisor and
    a CLI `aiye-exec route/submit`) plus a thread lock (safe across threads of one process), so two concurrent routes can never read the same
    count and overwrite one increment. The wait is bounded by SAMPLING_LOCK_TIMEOUT; on lock failure or any I/O error the result is None and the
    caller skips sampling this time (a missed sample only shifts the boundary; a blocked submit would be worse)."""
    deadline = time.monotonic() + SAMPLING_LOCK_TIMEOUT
    if not _sampling_thread_lock.acquire(timeout=max(0.0, SAMPLING_LOCK_TIMEOUT)):
        return None
    f = None
    locked = False
    try:
        root.mkdir(parents=True, exist_ok=True)
        f = (root / "sampling.lock").open("a+b")
        if os.fstat(f.fileno()).st_size == 0:            # reading the locked byte of a held lock raises on Windows, so only the size is checked
            f.write(b"0")
            f.flush()
        while True:
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.01)
        path = root / "sampling.json"
        counts = json_read_safe(path, {}) or {}
        counts[agent] = int(counts.get(agent, 0)) + 1
        json_write(path, counts)
        return counts[agent]
    except (OSError, ValueError, TypeError):
        return None
    finally:
        if f is not None:
            if locked:
                with contextlib.suppress(OSError):
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            with contextlib.suppress(OSError):
                f.close()
        _sampling_thread_lock.release()


def sample_model_for(s: dict[str, Any], kind: str, role: str = "") -> str:
    """Pick the model id for a sampling entry: per-role override > per-kind override > default model."""
    by_role = s.get("model_by_role")
    if isinstance(by_role, dict) and role and role in by_role:
        return str(by_role[role] or "")
    by_kind = s.get("model_by_kind")
    if isinstance(by_kind, dict) and kind in by_kind:
        return str(by_kind[kind] or "")
    return str(s.get("model") or "")


def sampling_threshold(count: int, every: Any) -> bool:
    """True iff the Nth job (1-indexed) lands on a sampling boundary. Integer `every` keeps the old modulo arithmetic; a fractional `every` fires when the
    floor of (count/every) first exceeds the floor of ((count-1)/every)."""
    n = int(count)
    period = float(every) if every not in (None, "") else 4.0
    if period <= 0:
        return False
    if period == int(period):
        return n % max(1, int(period)) == 0
    import math
    return math.floor(n / period) > math.floor((n - 1) / period)


QUALITY_MIN_REVIEWED = 3       # reviewed jobs before a record may move a candidate
QUALITY_BAD_PASS = 0.5         # first-pass odds below this ...
QUALITY_MARGIN = 0.75          # ... and an alternative at most this fraction of the effective price: demote (B17 1b)


def quality_order(root: Path | None, task: dict[str, Any], usable: list[tuple[str, dict[str, Any]]]
                  ) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """Price per ACCEPTED result in routing (owner 2026-10-13: "the forecasts assume everything works the first time").
    For implement/fix work a candidate whose reviewed first-pass odds are poor (< 50%, at least 3 reviewed) and for which another candidate
    of the rule is >= 25% cheaper per accepted result (`rework.quality_cost`: price x (1 + expected fix cycles x 0.5)) is moved behind the rest.
    The rule's order and budget pressure still decide everything else; candidates without a known price or record are never moved."""
    if root is None or len(usable) < 2:
        return usable, []
    try:
        role = json_read(MODEL_TIERS)["kind_role"].get(task.get("kind") or "unknown")
        if role not in ("implement", "fix"):
            return usable, []
        rows = jobstats.summarize(jobstats.load_records(root), include_experiments=False)
        info = []
        for key, cand in usable:
            price = price_out(cand["agent"], cand.get("model") or "")
            fp = rework.first_pass(rows, cand["agent"], cand.get("model") or "", role)
            info.append({"agent": cand["agent"], "model": cand.get("model") or "", "price": price, "p": fp["p"], "n": fp["n"],
                         "eff": rework.quality_cost(price, fp["p"]) if price else None})
        demote = set()
        for i, c in enumerate(info):
            if c["eff"] is None or c["n"] < QUALITY_MIN_REVIEWED or c["p"] >= QUALITY_BAD_PASS:
                continue
            if any(o["eff"] is not None and o["eff"] <= QUALITY_MARGIN * c["eff"] for j, o in enumerate(info) if j != i):
                demote.add(i)
        if not demote:
            return usable, []
        order = [u for i, u in enumerate(usable) if i not in demote] + [u for i, u in enumerate(usable) if i in demote]
        report = [{"agent": c["agent"], "model": c["model"], "first_pass": c["p"], "reviewed": c["n"],
                   "price_per_accepted": round(c["eff"], 2) if c["eff"] else None, "demoted": i in demote} for i, c in enumerate(info)]
        return order, report
    except Exception:  # noqa: BLE001 - routing must never break on a statistics problem
        return usable, []


def route(task: dict[str, Any], root: Path | None) -> dict[str, Any]:
    if task.get("sensitive"):
        raise ValueError("sensitive work must name an explicit agent; agent=auto refused")
    rules = json_read(ROUTING_RULES)
    chosen = next((r for r in rules["rules"] if rule_matches(r["when"], task)), None)
    rule_name = chosen["name"] if chosen else "default"
    candidates = chosen["pick"] if chosen else rules["default"]
    swarm_free = bool(task.get("swarm_lane"))
    if swarm_free:      # a swarm order of ChatGPT: the rule's picks minus the paid executors plus the configured free ones (swarm_lane.json)
        candidates = swarm_lane.candidates(root, rule_name, candidates, task)
    blocked = not_ready_providers(root)
    avoid = set(task.get("avoid") or []) | blocked_agents_for(root, task)          # the owner's block: no new work to a blocked executor
    missing_models = models_check.missing_ids(root)   # configured but gone from the CLI's own catalogue (HUB-MODEL-GONE-001): that rung is not ready
    usable = [(budget_key_of(c["agent"], c.get("model") or ""), c) for c in candidates
              if c["agent"] in PROVIDERS and c["agent"] not in blocked and c["agent"] not in avoid
              and not (edits_repository(task) and c["agent"] in FREE_ANSWER_AGENTS
                       and not (swarm_free and c["agent"] in swarm_lane.REPO_FREE))
              and (c["agent"] not in ("mai", *WEB_CHAT_AGENTS) or direct.eligible(c["agent"], str(task.get("mode") or "audit"), task,
                                                                              int(task.get("prompt_chars") or 0)))
              and (not coding_ceiling_enabled() or not is_coding_work(str(task.get("role") or ""), str(task.get("kind") or ""), str(task.get("mode") or ""),
                                                                      bool(task.get("edits_source")))
                   or coding_model_allowed(c["agent"], c.get("model") or json_read(MODEL_TIERS)["tiers"][c["agent"]].get("standard", "")))
              and not is_model_blocked(root, c["agent"], c.get("model") or "", task)
              and (c.get("model") or "") not in missing_models]
    with contextlib.suppress(Exception):
        collectors.collect_codex()
    sampled = sample_pick(root, task, rules, blocked, avoid)
    shares = share_state(root, rules)        # computed for both ROUTE and SAMPLE results: the CLI prints this return value, the dashboard reads the share rows
    if sampled:
        period = sampled["every"]
        period_text = f"{period:g}" if isinstance(period, float) and period != int(period) else str(int(period))
        return {"agent": sampled["agent"], "model": sampled["model"], "rule": "sampling", "decision": "SAMPLE", "candidates": candidates,
                "shares": shares,
                "skipped_not_ready": sorted(blocked), "avoided": sorted(avoid), "budget": {},
                "why": f"profile sampling: every {period_text}th eligible job goes to {sampled['agent']} so that its profile gets built (owner's rule)"}
    usable = kanban.preference(root,task,usable)
    usable, quality = quality_order(root, task, usable)
    if shares["enabled"] and rule_name in rules.get("shares", {}).get("order_rules", []) and task.get("role") != "review":
        demoted = {(row["agent"], row["model"]) for row in quality if row["demoted"]}
        # Small classification is the free router's dedicated capability. Other
        # candidates remain fallback when it is unavailable or out of budget.
        def suitability(item: tuple[str, dict[str, Any]]) -> int:
            return 0 if rule_name != "classification_or_extraction" or item[0] == "openrouter" else 1
        # Sort only targeted candidates within their existing slots. A reserve
        # without a target keeps its rule position even when all gaps are negative.
        targeted = (item for item in usable if item[0] in shares["rows"])
        ranked = iter(sorted(targeted, key=lambda item: (suitability(item),
                            (item[1]["agent"], item[1].get("model") or "") in demoted,
                            -shares["rows"][item[0]]["gap"])))
        usable = [next(ranked) if item[0] in shares["rows"] else item for item in usable]
    ordered, pressure = budget.order(usable)
    if not ordered:
        # no_paid_fallback: never escalate to a paid path on our own — stop and hand it to the owner.
        raise ValueError(f"HUMAN: no usable provider for rule {rule_name}; not ready: {sorted(blocked)}, "
                         f"avoided: {sorted(avoid)}, budget: "
                         + ", ".join(f"{k}={v['state']}" for k, v in pressure.items()))
    _key, cand = ordered[0]                  # the key is a BUDGET key (cursor's Auto pool is its own); the executor is the candidate's agent
    agent = cand["agent"]
    baseline = sorted(((i + budget.PENALTY[pressure[key]["state"]], i, key)
                       for i, (key, _) in enumerate(usable) if pressure[key]["state"] != budget.EXHAUSTED))
    surplus_route = None
    if baseline and baseline[0][2] != _key and budget.surplus_enabled():
        score = budget.surplus(_key)
        if score["bonus"] > 0:
            surplus_route = {"provider": _key, "bonus": score["bonus"],
                             "reason": "surplus bonus changed candidate order"}
    return {"agent": agent, "model": cand["model"], "rule": rule_name, "decision": "ROUTE",
            **({"quality": quality} if quality else {}),
            "shares": shares,
            **({"surplus": surplus_route} if surplus_route else {}),
            "candidates": candidates, "skipped_not_ready": sorted(blocked), "avoided": sorted(avoid),
            "budget": {k: {"state": v["state"], "basis": v["basis"], "used": v["used_fraction"],
                           "forecast": v["forecast_fraction"], "resets_at": v["resets_at"]}
                       for k, v in pressure.items()}}

LADDER = ("cheap", "standard", "premium", "extra")


def coding_ceiling(agent: str) -> dict[str, Any]:
    return json_read(MODEL_TIERS)["coding_ceiling"].get(agent, {})


def coding_retry_ceiling_tier(agent: str) -> str:
    """Return the effective tier ceiling for an internal coding replacement."""
    configured = str(coding_ceiling(agent).get("tier") or "")
    if configured not in LADDER:
        return ""
    return LADDER[min(LADDER.index(configured), LADDER.index("standard"))]


def coding_model_allowed(agent: str, model: str) -> bool:
    return bool(model and model in coding_ceiling(agent).get("models", []))


def coding_floor(agent: str) -> dict[str, Any]:
    return json_read(MODEL_TIERS).get("coding_floor", {}).get(agent, {})


def coding_floor_enabled() -> bool:
    """Binding floor; only the owner may disable it in the supervisor environment."""
    return os.environ.get("AIYE_CODING_FLOOR", "on").lower() != "off"


def coding_floor_raise(agent: str, model: str) -> tuple[str, str] | tuple[None, None]:
    """(model, tier) to raise a too-weak coding model up to the agent's floor; (None, None) when `model` already meets it
    or the agent has no floor. `tier` is "" when the floor's replacement is not a ladder tier (Cursor's `auto`): the caller
    keeps whatever tier it already resolved."""
    floor = coding_floor(agent)
    if not model or model not in (floor.get("below") or []):
        return None, None
    raised = str(floor.get("raise_to") or "")
    if not raised:
        return None, None
    return raised, str(floor.get("raise_to_tier") or "")


def model_marker(agent: str, model: str) -> str:
    cfg = json_read(MODEL_TIERS)
    if model in cfg.get("top_models", {}).get(agent, {}).get("models", []):
        return "TOP"
    if model == cfg["tiers"].get(agent, {}).get(coding_ceiling(agent).get("tier")):
        return "CEILING"
    return "ALLOWED" if coding_model_allowed(agent, model) else "OTHER"


def is_coding_work(role: str, kind: str, mode: str = "", edits_source: bool = False) -> bool:
    # The caller's explicit purpose governs read-only work, REGARDLESS of mode: mode=code
    # and kind=code may just describe that the artifact under review, analysis, or planning
    # is code; they do not turn an explicit non-mutating role into implementation (owner
    # 2026-10-20, HUB-TOPGATE-001: a plan/analysis author is not coding work even when it
    # writes a document into a branch). A caller who really does intend the author of a
    # review/analyze/plan job to edit the repository's source says so explicitly.
    if role in ("review", "analyze", "plan"):
        return edits_source
    return (role in ("implement", "fix") or mode == "code" or
            json_read(MODEL_TIERS)["kind_role"].get(kind) in ("implement", "fix"))
# How soon the owner needs the result. Not urgent = cheaper rungs and fewer parallel slots, so "gnomes work for hours" and
# the result is still ready when it will be looked at (owner 2026-10-13: why pay for fast when the result waits all night).
URGENCY = ("now", "today", "by_morning", "whenever")
URGENCY_RANK = {u: i for i, u in enumerate(URGENCY)}
# Prompt-length classes for unit_size (RC5/RC8). Explicit unit_size may force/raise the rung for implement/fix/classify;
# omitting it only records the class from len(prompt) and leaves routing unchanged. Kill switch: AIYE_UNIT_SIZE=off.
SIZE_BUCKETS = ("tiny", "small", "medium", "large", "xlarge")


TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z][A-Z0-9]*)*-\d{2,4}\b")


def unit_size_enabled() -> bool:
    """Routing effects of an explicit unit_size; default on, owner may set AIYE_UNIT_SIZE=off."""
    return os.environ.get("AIYE_UNIT_SIZE", "on").strip().lower() not in {"off", "0", "false", "no"}


def classify_unit_size(prompt_chars: int, buckets: dict[str, Any] | None = None) -> str:
    """Map len(prompt) to a size_buckets class from models.json (first matching ``lt`` wins; else xlarge)."""
    table = buckets if buckets is not None else json_read(MODEL_TIERS).get("size_buckets") or {}
    for name in SIZE_BUCKETS:
        edge = table.get(name) or {}
        if "lt" in edge and prompt_chars < int(edge["lt"]):
            return name
    return "xlarge"


def resolve_role(spec: dict[str, Any], kind: str, mode: str) -> tuple[str, str]:
    """What the job is FOR (implement / fix / review / analyze / plan / classify): something a caller knows
    even when it knows nothing about models. Explicit role > role implied by kind > inferred from mode."""
    cfg = json_read(MODEL_TIERS)
    explicit = str(spec.get("role") or "").lower()
    if explicit:
        if explicit not in cfg["roles"]:
            raise ValueError("role must be one of: " + ", ".join(cfg["roles"]))
        return explicit, "explicit"
    if kind in cfg["kind_role"]:
        return cfg["kind_role"][kind], "kind"
    inf = cfg["role_inference"]
    return (inf["code_mode"] if mode == "code" else inf["audit_mode"]), "inferred_from_mode"


def next_morning(now: datetime | None = None, hour: int = 7) -> str:
    """The next local 07:00 as a UTC ISO string: the default deliver_by of a by_morning job."""
    local = (now or datetime.now(timezone.utc)).astimezone()
    target = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc).isoformat(timespec="seconds")


def urgency_rank(spec: dict[str, Any], now: datetime | None = None) -> int:
    """Scheduling rank (0 = most urgent). A non-urgent job whose deliver_by is near is promoted so that it cannot be forgotten."""
    rank = URGENCY_RANK.get(spec.get("urgency") or "now", 0)
    by = spec.get("deliver_by")
    if rank >= 2 and by:
        with contextlib.suppress(ValueError):
            if datetime.fromisoformat(by) - (now or datetime.now(timezone.utc)) < timedelta(minutes=90):
                return 1
    return rank


def resolve_model(agent: str, kind: str, spec: dict[str, Any], from_rule: str = "", role: str = "",
                  role_source: str = "", mode: str = "audit", prompt_chars: int = 0) -> tuple[str, str, str]:
    """(model, tier, source). Explicit model > explicit tier > keep-default > rule model > tier from the ROLE
    > tier from kind. model_tier=default means 'the CLI's own default', stated on purpose."""
    explicit = str(spec.get("model") or "")
    if explicit:
        return explicit, "explicit", "explicit_model"
    if spec.get("keep_cli_default"):
        return "", "default", "cli_default"
    if from_rule:
        # A SAMPLED model legitimately beats an explicit model_tier (owner: 'the experiment channel owns its choice'; the model is set in
        # routing_rules.json sampling.model_by_kind and the spec's tier, if any, was just a default). For ROUTE/PINNED the router picked only
        # the candidate list's first row and must NOT bypass an explicit model_tier (owner 2026-10-18: ordinary escalation must still step the
        # tier up). A rule pick WITHOUT an explicit tier still wins (pre-966f835 behavior, locked in by test_auto_keeps_rule_model_for_cursor_...).
        sample_override = bool(spec.get("_from_rule_is_sample"))
        explicit_tier = str(spec.get("model_tier") or "").lower() in LADDER
        if sample_override or not explicit_tier:
            return from_rule, tier_of(agent, from_rule) or "rule", "routing_rule"
    tiers = json_read(MODEL_TIERS)
    table = tiers["tiers"].get(agent, {})
    tier = str(spec.get("model_tier") or "").lower()
    source = "explicit_tier"
    if role == "review" and agent in ("codex", "codex2") and spec.get("extra_high") and tier == "premium":
        tier = "extra"
    if tier == "default":
        return "", "default", "explicit_default"
    if tier and tier not in LADDER:
        raise ValueError("model_tier must be one of: " + ", ".join(LADDER + ("default",)))
    if not tier:
        if role == "review" and agent in ("codex", "codex2"):
            rung = "extra" if spec.get("extra_high") else "premium"
            return table[rung], rung, "review_default"
        if role and (role_source in ("explicit", "inferred_from_mode") or kind == "unknown"):
            cfg = tiers["roles"][role]
            tier = cfg["tier"]
            if "escalate_over_chars" in cfg and prompt_chars > cfg["escalate_over_chars"]:
                tier = cfg["escalate_to"]
            inf = tiers["role_inference"]
            if (role_source == "inferred_from_mode" and mode == "audit" and prompt_chars < inf["tiny_prompt_chars"]
                    and (role != "review" or not model_guard_enabled())):
                tier = inf["tiny_prompt_tier"]
            source = "role" if role_source == "explicit" else "role_inferred"
        else:
            tier = tiers["kind_tier"].get(kind, "standard")
            source = "kind"
        if role != "review" and spec.get("fast_path") and tiers.get("fast_path_steps_down") and tier != "cheap":
            tier = LADDER[LADDER.index(tier) - 1]
        urg = spec.get("urgency") or "now"
        before = tier
        if role != "review" and urg in ("by_morning", "whenever") and tier == "premium":
            tier = "standard"                       # the top rung is for a reason, not for work that can wait
        if urg == "whenever" and tier == "standard" and role in ("implement", "fix", "classify"):
            tier = "cheap"
        if tier != before:
            source += "+urgency"
        # Explicit unit_size only (inferred class is recorded in validate, never forced here).
        size = str(spec.get("unit_size") or "").lower()
        if unit_size_enabled() and size and role in ("implement", "fix", "classify"):
            before_sz = tier
            if size == "tiny":
                tier = "cheap"                      # a known-small unit: never escalate on chars/urgency alone
            elif size == "xlarge" and LADDER.index(tier) < LADDER.index("standard"):
                tier = "standard"                   # a known-huge unit: floor at standard; large/small/medium leave as-is
            if tier != before_sz:
                source += "+unit_size"
    # A tier the hub DERIVED (from the kind, the role, urgency...) must never land above the coding ceiling: for code
    # authoring the derived tier used to come out "premium" (kind code-review / reasoning, or a long prompt) and the
    # submit then died with CODING_CEILING_EXCEEDED on gpt-6-sol although gpt-5.6-sol was allowed (2026-11-23, both
    # od-2e76201ea46c and od-1edf803ae938 were refused once and needed a hand-picked model). Only the owner's explicit
    # model / model_tier / owner_approved may ask for more; everything automatic is clamped to the ceiling rung.
    if (source != "explicit_tier" and coding_ceiling_enabled()
            and is_coding_work(role, kind, mode, bool(spec.get("edits_source")))):
        ceiling_tier = str(coding_ceiling(agent).get("tier") or "")
        if ceiling_tier in LADDER and tier in LADDER and LADDER.index(tier) > LADDER.index(ceiling_tier):
            tier, source = ceiling_tier, source + "+coding_ceiling"
    if tier == "extra" and "extra" not in table:
        # Tiers are a provider-independent strength request.  Providers that
        # expose only three rungs use their strongest model while the saved
        # tier remains ``extra`` so a later cross-provider reroute preserves
        # the requested floor (for example Cursor Opus -> Codex Astra).
        return table.get("premium", ""), tier, source
    return table.get(tier, ""), tier, source


def catalog_live_model(root: Path | None, agent: str, model: str, tier: str, source: str) -> tuple[str, dict[str, str] | None]:
    """A model the provider no longer serves (absent from the daily snapshot of provider_catalog.py, or rejected as unknown) is replaced by another LIVE chat
    model of the SAME provider; an explicit model of the caller is left alone. Returns (model, {from, to} | None); no snapshot or no candidate = unchanged."""
    if root is None or agent not in provider_catalog.PROVIDERS or not model or source == "explicit_model":
        return model, None
    try:
        if not provider_catalog.is_dead(root, agent, model):
            return model, None
        fallbacks = (json_read(MODEL_TIERS).get("catalog_fallbacks") or {}).get(agent)
        sub = provider_catalog.substitute(root, agent, model, tier if tier in LADDER else "", fallbacks)
    except Exception:  # noqa: BLE001  (a catalog problem must never block a submit)
        return model, None
    return (sub, {"from": model, "to": sub}) if sub else (model, None)


def tier_of(agent: str, model: str) -> str | None:
    """Which ladder rung a model sits on (lowest rung when it appears on several); None if off-ladder."""
    if not model:
        return "default"
    table = json_read(MODEL_TIERS)["tiers"].get(agent, {})
    return next((t for t in LADDER if table.get(t) == model), None)


def surplus_promotion(agent: str, spec: dict[str, Any], role: str, model: str,
                      tier: str, root: Path | None) -> tuple[str, str, dict | None]:
    """Promote one rung after ordinary resolution, preserving caller and owner rules."""
    if (not budget.surplus_enabled() or spec.get("model") or spec.get("model_tier")
            or spec.get("keep_cli_default") or spec.get("experiment") or spec.get("sensitive")
            or spec.get("fast_path")
            or (spec.get("urgency") or "now") == "now"
            or role not in ("implement", "fix", "analyze", "plan")):
        return model, tier, None
    rung = tier if tier in LADDER else tier_of(agent, model)
    if rung not in LADDER[:-1]:
        return model, tier, None
    target = LADDER[LADDER.index(rung) + 1]
    if (coding_ceiling_enabled() and is_coding_work(role, str(spec.get("kind") or ""), str(spec.get("mode") or ""), bool(spec.get("edits_source")))
            and LADDER.index(target) > LADDER.index(coding_ceiling(agent).get("tier", "standard"))):
        return model, tier, None
    promoted = json_read(MODEL_TIERS)["tiers"].get(agent, {}).get(target)
    if not promoted or promoted == model:
        return model, tier, None
    # Score the pool the stronger model actually spends. Cursor Auto surplus
    # does not license spending an exhausted named-model allowance.
    provider = budget_key_of(agent, promoted)
    score = budget.surplus(provider)
    if (not score["eligible"] or score["bonus"] <= 0
            or score["bonus"] < budget.surplus_setting("SURPLUS_PROMOTION_THRESHOLD")
            or (root is not None and block.model_blocked(root, agent, promoted, cheap_model_of(agent)))):
        return model, tier, None
    record = {k: score[k] for k in ("provider", "window", "bonus", "headroom", "hours_to_reset")}
    record.update(from_tier=rung, to_tier=target)
    return promoted, target, record


def price_out(agent: str, model: str) -> float | None:
    for label, p in json_read(MODEL_TIERS)["prices_usd_per_mtok"].get(agent, {}).items():
        if model and label.split(" ")[0] == model:
            return p.get("out")
    return None


def model_guard_enabled() -> bool:
    return os.environ.get("AIYE_MODEL_GUARD", "on").lower() != "off"


def coding_ceiling_enabled() -> bool:
    """Binding ceiling; only the owner may disable it in the supervisor environment."""
    return os.environ.get("AIYE_CODING_CEILING", "on").lower() != "off"


def turns_floor_enabled() -> bool:
    return os.environ.get("AIYE_TURNS_FLOOR", "on").strip().lower() not in {"off", "0", "false", "no"}


def hub_child_ceiling_spec(spec: dict[str, Any], agent: str) -> dict[str, Any]:
    """Drop inherited authority and bind a Hub-made coding child to its provider ceiling."""
    models = json_read(MODEL_TIERS)
    # Internal implementation/fix children must never turn a provider's
    # historical ladder label into permission to escalate.  Some providers
    # expose the same permitted model at both ``standard`` and ``premium``;
    # their coding_ceiling entry consequently used to say ``premium``.  A
    # timeout hand-over then persisted premium in the replacement spec even
    # though the source retry had already been clamped to standard.  Treat the
    # configured ceiling as a model boundary, while keeping the strength
    # request for every Hub-made coding child at or below the universal
    # implementation ceiling.
    tier = coding_retry_ceiling_tier(agent)
    model = (models.get("tiers", {}).get(agent) or {}).get(tier or "")
    if not tier or not model:
        raise ValueError(f"CODING_CEILING_UNDEFINED: no coding ceiling for Hub-created child on {agent}")
    requested = str(spec.get("model_tier") or "")
    if requested in LADDER and LADDER.index(requested) <= LADDER.index(tier):
        tier = requested
    # Keep this as a tier request.  Supplying the resolved model as well makes
    # resolve_model classify the otherwise automatic choice as ``explicit``;
    # it also obscures that a retry's tier is interpreted on the destination
    # provider's ladder.  The normal model resolver selects ``model`` below.
    return {**spec, "owner_approved": None, "model_tier": tier, "model": ""}


def clamp_retry_to_destination_ceiling(spec: dict[str, Any], agent: str, role: str,
                                       kind: str, mode: str) -> dict[str, Any]:
    """Interpret a cross-provider coding retry's tier on its destination ladder.

    A provider where ``premium`` is permitted must not make that same label a
    request for a TOP model on the next provider.  Ordinary caller requests are
    still refused rather than silently changed; this normalization is only for
    an internal retry that is already changing providers.
    """
    if (not spec.get("retry_of") or spec.get("owner_approved") or not coding_ceiling_enabled()
            or not is_coding_work(role, kind, mode, bool(spec.get("edits_source")))):
        return spec
    requested = str(spec.get("model_tier") or "")
    target = coding_retry_ceiling_tier(agent)
    if requested not in LADDER or target not in LADDER or LADDER.index(requested) <= LADDER.index(target):
        return spec
    return {**spec, "model": "", "model_tier": target}


def _ticket_for(spec: dict[str, Any], prompt: str, parent: dict | None) -> str | None:
    ticket = str(spec.get("ticket") or "").strip()
    if ticket:
        return ticket
    match = TICKET_RE.search(str(spec.get("purpose") or "") + "\n" + prompt[:4000])
    return match.group(0) if match else (parent or {}).get("ticket")


def verified_escalation(root: Path | None, reason: str, ticket: str | None, order_id: str | None) -> str | None:
    if root is None or not reason or not (ticket or order_id):
        return None
    for jid in dict.fromkeys(re.findall(r"\bjx-[a-f0-9]{12}\b", reason)):
        folder = job_dir(root, jid)
        old = json_read_safe(folder / "spec.json") or {}
        if not old or not ((ticket and old.get("ticket") == ticket) or
                           (order_id and old.get("order_id") == order_id)):
            continue
        old_tier = tier_of(old.get("agent", ""), old.get("model", ""))
        if old_tier not in ("cheap", "standard"):
            continue
        status = json_read_safe(folder / "status.json") or {}
        receipt = json_read_safe(folder / "receipt.json") or {}
        rating = json_read_safe(folder / "rating.json") or {}
        reviewed = verdicts.review_verdicts(root).get(jid, {})
        if (status.get("state") == "FAILED" or receipt.get("quality") == "TESTS_FAILED"
                or rating.get("verdict") == "rework" or reviewed.get("verdict") == "rework"):
            return jid
    return None


def review_authors(root: Path | None, after: str | None, also_after: list[str]) -> list[dict]:
    if root is None:
        return []
    authors = []
    pending = ([after] if after else []) + also_after
    seen = set()
    while pending:
        jid = pending.pop()
        if jid in seen:
            continue
        seen.add(jid)
        old = json_read_safe(job_dir(root, jid) / "spec.json") or {}
        if old.get("role") in ("implement", "fix") or old.get("mode") == "code":
            authors.append(old)
        pending.extend(([old["after"]] if old.get("after") else []) + list(old.get("also_after") or []))
    return authors


def review_author(root: Path | None, after: str | None, also_after: list[str]) -> dict | None:
    """The most expensive known author sets the reviewer's minimum price."""
    authors = review_authors(root, after, also_after)
    known = [old for old in authors if price_out(old.get("agent", ""), old.get("model", "")) is not None]
    return max(known, key=lambda old: price_out(old.get("agent", ""), old.get("model", ""))) if known else next(iter(authors), None)


def has_paid_author(root: Path | None, after: str | None, also_after: list[str]) -> bool:
    """Conservatively classify author lineage for the free-review invariant.

    A missing market price (currently true for gpt-5.6-sol) must not turn a
    subscription-backed author into a free author.  Answer-only providers are
    the only providers treated as free here.
    """
    return any(old.get("agent") not in FREE_ANSWER_AGENTS
               for old in review_authors(root, after, also_after))


def review_route(root: Path, spec: dict[str, Any]) -> dict[str, Any] | None:
    """Prefer Sol for ordinary reviews; reserve Astra for explicit top work or a stronger author."""
    if (spec.get("agent") != "auto" or spec.get("role") != "review" or spec.get("model")
            or spec.get("model_tier") not in (None, "", "premium", "extra") or spec.get("sensitive")):
        return None
    blocked = not_ready_providers(root) | blocked_agents_for(root, spec) | set(spec.get("avoid") or [])
    load = agent_load(root, slot_config(root))
    tiers = json_read(MODEL_TIERS)["tiers"]
    choices = []
    exhausted_providers = []
    exhausted_evidence = []
    author = review_author(root, spec.get("after"), list(spec.get("also_after") or []))
    paid_author = has_paid_author(root, spec.get("after"), list(spec.get("also_after") or []))
    author_price = price_out(author.get("agent", ""), author.get("model", "")) if author else None
    extra_high = bool(spec.get("extra_high") or spec.get("model_tier") == "extra")
    wanted = max(50.0 if extra_high else 10.0, author_price or 0,
                 spec.get("review_min_price") or 0)
    # Preference is deliberate: Sol is the ordinary top reviewer. Opus is the
    # next strong choice; Astra is automatic only when an author requires it.
    order = ([ ("codex", "gpt-6-astra"), ("codex2", "gpt-6-astra"),
               ("claude", "opus"), ("cursor", "claude-opus-5-5-high") ] if extra_high else
             [ ("codex", "gpt-6-sol"), ("codex2", "gpt-6-sol"),
               ("claude", "opus"), ("cursor", "claude-opus-5-5-high") ])
    # An Opus author sits exactly at 25/M. If that agent is excluded for an
    # independent re-review, Astra must remain in the strong candidate pool.
    if not extra_high and wanted >= 25:
        order += [("codex", "gpt-6-astra"), ("codex2", "gpt-6-astra")]
    top_keys = set()
    for agent, model in order:
        price = price_out(agent, model)
        if price is None or price < wanted:
            continue
        key = budget_key_of(agent, model)
        top_keys.add(key)
        assessment = budget.assess(key)
        if assessment.state == budget.EXHAUSTED:
            exhausted_providers.append(key)
            exhausted_evidence.append([key, assessment.used_fraction])
            continue
        if agent in blocked or is_model_blocked(root, agent, model, spec):
            continue
        slots = load.get(agent, {})
        if slots.get("running", 0) + slots.get("queued", 0) >= slots.get("cap", 1):
            continue
        choices.append((order.index((agent, model)), agent, model, assessment.state))
    exhausted = bool(top_keys) and top_keys.issubset(exhausted_providers)
    if not choices and exhausted:
        for agent in PROVIDERS:
            if agent in blocked:
                continue
            slots = load.get(agent, {})
            if slots.get("running", 0) + slots.get("queued", 0) >= slots.get("cap", 1):
                continue
            for rung in reversed(LADDER):
                model = tiers.get(agent, {}).get(rung, "")
                if not model or is_model_blocked(root, agent, model, spec):
                    continue
                assessment = budget.assess(budget_key_of(agent, model))
                if assessment.state == budget.EXHAUSTED:
                    continue
                price = price_out(agent, model)
                # Once every stronger pool is exhausted, a paid weaker reviewer
                # can be used with capacity evidence. A free reviewer may never
                # review a paid author, even in this fallback.
                if price is not None and (not paid_author or price > 0):
                    choices.append((len(order) - price / 100, agent, model, assessment.state))
    if choices:
        choices.sort(key=lambda x: (x[0], x[1]))
        _, agent, model, state = choices[0]
        price = price_out(agent, model)
        return {"agent": agent, "model": model, "rule": "review_policy", "decision": "ROUTE",
                "review_policy": {"all_exhausted": exhausted, "exhausted": sorted(exhausted_evidence),
                                  "exhausted_providers": sorted(set(exhausted_providers)),
                                  "wanted": wanted,
                                  "got": price, "price_out": price, "budget_state": state},
                "candidates": [], "skipped_not_ready": sorted(blocked), "avoided": sorted(set(spec.get("avoid") or [])), "budget": {}}
    return None


def review_weaker_fallback(agent: str, model: str, author_price: float | None,
                           extra_high: bool = False, root: Path | None = None) -> dict[str, Any]:
    """Only depleted budget pools justify a weaker reviewer; availability is separate."""
    got = price_out(agent, model)
    tiers = json_read(MODEL_TIERS)["tiers"]
    wanted = max(50.0 if extra_high else 10.0, author_price or 0)
    floor = got or 0
    blocked = block.agents(root)
    stronger = {(budget_key_of(a, m), price_out(a, m))
                for a, models in tiers.items() if a in PROVIDERS and a not in blocked
                for m in set(models.values()) if price_out(a, m) is not None
                and price_out(a, m) > floor}
    assessments = {k: budget.assess(k) for k, _ in stronger}
    exhausted = sorted(k for k, a in assessments.items() if a.state == budget.EXHAUSTED)
    return {"wanted": wanted, "got": got, "exhausted_providers": exhausted,
            "exhausted": [[k, assessments[k].used_fraction] for k in exhausted],
            "all_exhausted": bool(stronger) and {k for k, _ in stronger}.issubset(exhausted)}


def top_review_model(agent: str, model: str) -> bool:
    """A provider's own premium ladder model qualifies even if another provider costs more.

    Free answer-only providers (price 0) still qualify on their premium rung; the
    paid-author invariant is enforced separately via FREE_ANSWER_AGENTS.
    """
    if not model or model != json_read(MODEL_TIERS)["tiers"].get(agent, {}).get("premium"):
        return False
    price = price_out(agent, model)
    if price:
        return True
    return agent in FREE_ANSWER_AGENTS and price is not None


def busy_advice(root: Path, agent: str, tier: str | None, role: str, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """When the chosen CLI has no free slot, OFFER (never impose) another CLI that has one: same price rung where
    the ladder has it, ready, and not under budget pressure. The caller decides."""
    cfg = cfg or slot_config(root)
    load = agent_load(root, cfg)
    mine = load.get(agent)
    if not mine or mine["running"] + mine["queued"] < mine["cap"]:
        return None
    rung = tier if tier in LADDER else json_read(MODEL_TIERS)["roles"].get(role, {}).get("tier", "standard")
    tiers = json_read(MODEL_TIERS)["tiers"]
    blocked = not_ready_providers(root)
    options = []
    for other in PROVIDERS:
        o = load.get(other)
        if other == agent or other in blocked or not o or o["running"] + o["queued"] >= o["cap"]:
            continue
        with contextlib.suppress(Exception):
            if budget.assess(budget_key_of(other, tiers.get(other, {}).get(rung, ""))).state in ("red", "exhausted"):
                continue
        model = tiers.get(other, {}).get(rung, "")
        options.append({"agent": other, "model": model, "model_tier": rung,
                        "free_slots": o["cap"] - o["running"] - o["queued"]})
    msg = (f"{agent} is full: {mine['running']} running, {mine['queued']} waiting (it runs {mine['cap']} at a time), "
           f"so this job will wait. ")
    msg += ("You MAY send it to another CLI instead (your call; the price rung is kept): "
            + ", ".join(f"{o['agent']}/{o['model'] or 'cli default'}" for o in options) + "."
            if options else "No other CLI has a free slot right now, so waiting is as good as it gets.")
    return {"code": "agent_busy", "level": "info", "message": msg, "suggest": {"alternatives": options}}


def advise(clean: dict[str, Any], root: Path | None, max_turns_explicit: bool = True) -> list[dict[str, Any]]:
    """Recommendations, never blockers: the job is queued whatever they say. Experiments skip this."""
    cfg = json_read(MODEL_TIERS)
    agent, model, role = clean["agent"], clean["model"], clean["role"]
    table = cfg["tiers"].get(agent, {})
    tier = tier_of(agent, model)
    cheap, prem = table.get("cheap", ""), table.get("premium", "")
    out: list[dict[str, Any]] = []

    def add(code: str, level: str, message: str, **suggest: Any) -> None:
        out.append({"code": code, "level": level, "message": message, **({"suggest": suggest} if suggest else {})})

    if clean.get("model_source") == "coding_floor_raise":
        add("coding_floor_raise", "info",
            f"coding on {agent} never runs below its floor: this job was raised to {agent}/{model} "
            "(AIYE_CODING_FLOOR=off disables this on the owner's machine).")
    ratio = None
    p_now, p_cheap = price_out(agent, model), price_out(agent, cheap)
    if p_now and p_cheap:
        ratio = round(p_now / p_cheap)
    why = cfg["roles"].get(role, {}).get("why", "")
    if role in ("implement", "fix") and tier == "premium" and cheap and cheap != model and not clean.get("surplus"):
        mid = table.get("standard", "")
        step = mid if mid and mid not in (model, cheap) else cheap          # the middle rung first, the cheap one only if there is no middle
        step_tier = "standard" if step == mid else "cheap"
        reason = str(clean.get("escalation_reason") or "").strip()
        if reason:
            add("premium_justified", "info", f"{agent}/{model} on role={role} with a stated reason: {reason[:200]}. Recorded for the cost review.")
        else:
            facts = []
            with contextlib.suppress(Exception):
                a = budget.assess(agent)
                facts.append(f"{agent} budget is {a.state}" + (f" ({a.used_fraction:.0%} of the {a.window_minutes // 60 if a.window_minutes < 10080 else a.window_minutes // 1440}"
                                                              f"{'h' if a.window_minutes < 10080 else 'd'} window used)" if a.used_fraction is not None else ""))
            if agent == "codex2":
                facts.append("Plus allows only ~5-45 premium messages per 5h window (official Codex pricing page, estimate)")
            add("premium_on_implementation", "warn",
                f"{agent}/{model} is the premium rung" + (f" (~{ratio}x the price of {cheap})" if ratio else "")
                + (". " + "; ".join(facts) if facts else "")
                + f". Its strength is holding a large whole (review, architecture), not coding a well-specified unit. "
                  f"For role={role} start on {step} ({step_tier} rung): it is usually enough. Go to the premium rung only with a reason: "
                  f"the middle rung already failed on this task (pass escalation_reason=\"<job id>: what failed\") or the owner is not happy with its result. {why}",
                model_tier=step_tier)
    if role in ("review", "analyze", "plan") and tier == "cheap" and prem and prem != model:
        add("cheap_on_review", "warn",
            f"{agent}/{model} is the cheap rung, but role={role} needs the whole picture: cross-file consistency, long specs, "
            f"what is NOT in the diff. A bigger-context model ({prem}) holds that better. {why}",
            model_tier="premium")
    if clean.get("max_turns_requested") is not None:
        add("max_turns_raised", "info",
            f"max_turns={clean['max_turns_requested']} requested for role={role} on {agent}: raised to the floor "
            f"{clean['max_turns']} turns (small budgets on this role/agent combo rarely finish; AIYE_TURNS_FLOOR=off disables this).")
    if toobig.oversized_budget(clean, max_turns_explicit):
        # owner 2026-10-13 / B3b 2026-10-20: long wall-clock or turn budget on any tier — one job that size usually does not fit
        add("oversized_job", "warn",
            f"this is one job of up to {clean['max_seconds'] // 60} min / {clean['max_turns']} turns: a task that big usually does not fit a single agent's windows "
            "and the model tends to wander (a week-long job on MiniMax died in 54 s). Are you sure it is one job? Use executor_plan: a top-tier planner "
            "splits it into moves and the simpler executors, MiniMax included, do the pieces.", use="executor_plan")
    if toobig.oversized_prompt(clean):
        # B3b: prompt size on any tier (parallel to oversized_job, which watches max_seconds / max_turns)
        add("too_big", "warn",
            f"this prompt is {len(clean['prompt'])} characters with no order_id: that is beyond one job's comfortable window. "
            "Hand the goal to executor_plan (a top planner splits it) or pass a smaller unit; the hub can refuse oversized intake "
            "when AIYE_TOO_BIG=refuse.", use="executor_plan")
    est = clean.get("order_size_estimate")
    if isinstance(est, dict) and est.get("reason"):
        add("order_size", "warn" if est.get("oversized") else "info", est["reason"],
            size_class=est.get("class"), signals=est.get("signals") or [])
    if (role in ("implement", "fix") and clean.get("mode") == "code" and len(clean["prompt"]) < 600 and not clean.get("order_id")
            and not clean.get("after") and not clean.get("fix_for") and not clean.get("depth")):
        add("micro_task", "info", handshake.MICRO_TASK.format(chars=len(clean["prompt"])), use="executor_order")
    if clean.get("allow_commands_refused"):
        add("command_not_granted", "warn",
            "these command prefixes are NOT granted by the owner (or the executor is not claude) and were dropped: "
            + ", ".join(clean["allow_commands_refused"][:4]) + ". Only the owner grants them (`executor.py grant-command --prefix ... --hours N --reason ...`); "
            "the job runs without them and will report needs_approval if it needs a shell.")
    if (clean.get("actor_mount") or clean.get("project_target")) and not clean.get("goal_doc") and not clean.get("depth"):
        # owner 2026-10-13: warning only for now; may become NEEDS_CONTEXT once project passports exist
        add("no_goal_doc", "warn",
            "this job names a project or organ but carries no goal_doc: the agent will rebuild the context from fragments (repo, Proteus) "
            "and may miss the target image and plan that live in the project's Google Doc. Pass goal_doc=<link to the project / target-image doc>, "
            "outcome=\"what must be true at the end\" and goal_refs=[other links]. The job is queued anyway.", goal_doc="<google doc link>")
    if (clean.get("routing") or {}).get("decision") == "PINNED":
        r = clean["routing"]
        add("pinned_by_owner", "info",
            f"the owner pinned {r['agent']} on the dashboard, so this job was routed there instead of {r.get('pinned_from')}. "
            "Pass agent_locked=true if this job really needs the agent you named; the owner can release the pin on the dashboard.")
    if not clean.get("urgency_given") and clean.get("depth", 0) == 0:
        add("urgency_unspecified", "info",
            "no urgency given: treated as `now` (fast, full price). If the result will wait hours (night, owner away, next step is far), "
            "pass urgency=by_morning or whenever: cheaper rungs and fewer parallel slots, ready by deliver_by. Ask the owner if unsure.",
            urgency="by_morning")
    if root and model and agent in models_check.CHECKED_AGENTS and model in models_check.missing_ids(root):
        add("configured_model_missing", "warn",
            f"{agent}/{model} is named in models.json/routing_rules.json but the opencode CLI's own model catalogue no longer offers it "
            "(models_check, HUB-MODEL-GONE-001): this job will very likely fail at once with 'Model not found'. Pick a different model_tier "
            "or model, or update models.json if the CLI catalogue has simply moved on.")
    if not model:
        what = ("claude-opus-5 with a 1M context, the most expensive model" if agent == "claude"
                else "Cursor's own 'auto' selection, so the model that runs is not recorded" if agent == "cursor"
                else "the CLI's configured default")
        add("cli_default", "info", f"no model chosen: {agent} runs on {what}. Pass role=… or model_tier=… to make the choice explicit.")
    if len(clean["prompt"]) > 30000 and tier == "cheap":
        add("long_context_on_cheap", "warn", "a very long prompt on the cheap rung: summaries may drop detail; consider the standard or premium rung.",
            model_tier="standard")
    after = clean.get("after")
    if after and root:
        ps = json_read(job_dir(root, after) / "spec.json")
        if role == "review" and (ps["agent"], ps.get("model")) == (agent, model):
            add("reviewer_is_author", "info", f"the reviewer is the same agent/model as the author ({agent}/{model or 'default'}): independence is weaker. "
                                              "Prefer a different agent on the premium rung.")
        if clean.get("ref") == "@after":
            add("review_sees_committed_only", "info", "the reviewer starts from the author's recorded git_head: it sees only what the author COMMITTED.")
    if root:
        busy = busy_advice(root, agent, tier, role)
        if busy:
            out.append(busy)
    if root:
        try:
            rows = jobstats.summarize(jobstats.load_records(root), include_experiments=False)
        except Exception:  # noqa: BLE001 — advice must never break a submit
            rows = []
        mine = jobstats.evidence_for(rows, agent, model, role)
        if mine and mine["n"] >= jobstats.MIN_EVIDENCE and mine["ok_rate"] < 0.6:
            add("weak_track_record", "warn",
                f"{agent}/{model or 'default'} for role={role}: only {mine['ok_rate']:.0%} of its last {mine['n']} jobs completed cleanly "
                f"(empty {mine['empty_rate']:.0%}, out of turns {mine['max_turns_rate']:.0%}, limit {mine['limit_rate']:.0%}).")
        if role in ("implement", "fix") and model:
            fp = rework.first_pass(rows, agent, model, role)
            p_now = price_out(agent, model)
            if fp["n"] >= 2 and fp["p"] < 0.6 and p_now:
                eff_now = rework.quality_cost(p_now, fp["p"])
                best = None
                for rung, alt_model in table.items():
                    p_alt = price_out(agent, alt_model) if alt_model and alt_model != model else None
                    if not p_alt:
                        continue
                    fp_alt = rework.first_pass(rows, agent, alt_model, role)
                    eff_alt = rework.quality_cost(p_alt, fp_alt["p"])
                    if eff_alt <= 0.75 * eff_now and (best is None or eff_alt < best[0]):
                        best = (eff_alt, alt_model, rung, fp_alt)
                msg = (f"{agent}/{model} passed review first time only {fp['p']:.0%} for role={role} ({fp['basis']}): on average "
                       f"{rework.cycles_for(fp['p']):.1f} extra fix-and-review cycles per accepted result, so its real price is "
                       f"~{eff_now / p_now:.1f}x the sticker price.")
                if best:
                    msg += (f" {best[1]} ({best[2]} rung) works out cheaper per ACCEPTED result: ~{best[0] / eff_now:.0%} of this "
                            f"({best[3]['basis']}).")
                add("low_first_pass", "warn", msg, **({"model": best[1], "model_tier": best[2]} if best else {}))
        for alt in rows:
            if (alt["agent"] == agent and alt["role"] == role and alt["model"] != (model or "(cli default)")
                    and alt["n"] >= jobstats.MIN_EVIDENCE and mine and mine["n"] >= jobstats.MIN_EVIDENCE
                    and alt["ok_rate"] >= mine["ok_rate"] + 0.2):
                add("better_track_record_elsewhere", "info",
                    f"{alt['model']} completed {alt['ok_rate']:.0%} of {alt['n']} role={role} jobs vs {mine['ok_rate']:.0%} here.",
                    model=alt["model"])
                break
    if clean.get("repo") and clean.get("base_sha") and clean.get("ref") == "HEAD":
        try:
            shared_sha = git(Path(clean["repo"]), "rev-parse", "HEAD", timeout=10)
            if shared_sha != clean["base_sha"]:
                add("shared_tree_not_on_base", "info",
                    f"The shared checkout is at {shared_sha[:12]}, while this job starts from {clean['base_ref']} "
                    f"({clean['base_sha'][:12]}).")
        except RuntimeError:
            pass
    return out


def _pin_observed_ref(spec: dict[str, Any], preflight: dict[str, Any], source: str) -> None:
    """Pin an unpinned ordinary ref to the commit observed by this preflight."""
    if not spec.get("repo") or spec.get("ref") == "@after" or spec.get("ref_sha"):
        return
    git_evidence = ((preflight.get("sources") or {}).get("git") or {})
    observed_sha = git_evidence.get("ref_resolved_sha")
    if observed_sha:
        spec["ref_sha"] = observed_sha
        spec["ref_sha_source"] = source
        git_evidence["ref_expected_sha"] = observed_sha
        git_evidence["ref_sha_source"] = source


def normalize_path_scope(values: Any) -> list[str]:
    """Canonical repository-relative prefixes used by the isolated-worktree changed-path gate."""
    if values in (None, []):
        return []
    if not isinstance(values, list) or len(values) > 50:
        raise ValueError("path_scope must be a list of at most 50 repository-relative paths")
    out: list[str] = []
    for raw in values:
        value = str(raw or "").replace("\\", "/").strip()
        while value.startswith("./"):
            value = value[2:]
        value = value.rstrip("/")
        parts = value.split("/") if value else []
        if (not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value)
                or any(part in ("", ".", "..") for part in parts)
                or any(part.lower() == ".git" for part in parts)):
            raise ValueError(f"invalid path_scope entry: {raw!r}")
        if value not in out:
            out.append(value)
    return sorted(out)


def _validate_prompt_capacity(spec, prompt, agent, host, mode, kind):
    # PROJECTD sends D21 plus the entire source on stdin. Same bounded envelope as
    # the full-reading route below. Reject either overflow, never crop evidence.
    if (agent == "codex" and host == "local" and mode == "audit"
            and spec.get("agent_locked") is True and spec.get("model") == "gpt-6-sol"
            and spec.get("ticket") in ("ART-MODE-04", "PROJECTD-LIFECYCLE-BATCH")
            and kind == "reasoning" and spec.get("drive_tools") is False
            and not spec.get("tools") and not spec.get("repo") and not spec.get("allow_edits")):
        if not prompt.strip() or len(prompt) > 270000 or len(prompt.encode("utf-8")) > 420000:
            raise ValueError("PROJECTD Codex audit: max 270000 chars / 420000 UTF-8 bytes")
    # Cursor reads a workspace file, never an argv prompt. Bound both encodings.
    elif (agent == "cursor" and host == "local" and mode == "audit"
            and spec.get("agent_locked") is True and spec.get("model") == "grok-4.7-medium"
            and spec.get("ticket") == "ART-MODE-04" and kind in ("reasoning", "extraction")
            and not spec.get("tools") and not spec.get("repo")):
        if not prompt.strip() or len(prompt) > 270000 or len(prompt.encode("utf-8")) > 420000:
            raise ValueError("prompt required; max 270000 chars / 420000 UTF-8 bytes")
    elif not 1 <= len(prompt.strip()) <= 180000:
        raise ValueError("prompt required; max 180000 chars")


def validate(spec: dict[str, Any], root: Path | None = None, *, internal: bool = False) -> dict[str, Any]:
    """Intake. A swarm order of a ChatGPT client that names a paid executor is first moved to the free lane (swarm_lane.py)."""
    lane_note = None
    if not (isinstance(spec, dict) and spec.get("kind") == "organ"):
        ticket = _ticket_for(spec, str(spec.get("prompt") or ""), None)
        try:
            lane_role = resolve_role(spec, str(spec.get("kind") or "unknown").lower(), str(spec.get("mode", "audit")).lower())[0]
        except Exception:  # noqa: BLE001 - the role is only used to open a paid review; an odd spec is judged by the normal intake below
            lane_role = ""
        spec, lane_note = swarm_lane.apply(root, spec, ticket, lane_role)
    spec, pace_note = pacing.intake(root, spec, internal)       # a named closed executor raises PACED_BY_WEEKLY_FORECAST; auto avoids it
    try:
        clean = _validate_core(spec, root, internal=internal)
    except ValueError as exc:
        refused = swarm_lane.refusal(exc, lane_note)
        if refused is not None:
            raise refused from exc
        if pace_note and pace_note.get("kind") == "avoided" and str(exc).startswith("HUMAN: no usable provider"):
            raise ValueError(f"{pacing.CODE}: {exc} | closed by the weekly pace gate: {', '.join(pace_note['providers'])}. "
                             "Pass urgent=true / urgency=now / escalation_reason to use them, or retry later.") from exc
        raise
    if spec.get("urgent"):
        clean["urgent"] = True
    if pace_note:
        clean["pacing"] = {k: v for k, v in pace_note.items() if k != "rows"}
        hint = pacing.advice(pace_note)
        if hint:
            clean.setdefault("advice", []).append(hint)
    for key in ("swarm_member", "paid_review_open"):
        if spec.get(key):
            clean[key] = spec[key]
    if spec.get("paid_review"):
        clean["paid_review"] = str(spec["paid_review"])[:300]
    if lane_note:
        clean["swarm_lane"] = lane_note
        if str(spec.get("paid_ok") or "").strip():
            clean["paid_ok"] = str(spec["paid_ok"])[:300]
        hint = swarm_lane.advice(lane_note)
        if hint:
            clean.setdefault("advice", []).append(hint)
    return clean


def _validate_core(spec: dict[str, Any], root: Path | None = None, *, internal: bool = False) -> dict[str, Any]:
    # HUB-ORGAN-JOBS-001: audio/video to text is an ORGAN job, not a language-model
    # task. A submit that asks for a transcription is rerouted to the organ (or
    # refused when the source is ambiguous) BEFORE any provider is considered.
    spec = indago_job.apply_intake(spec, internal=internal)
    spec = organ_jobs.apply_intake(spec)
    if str(spec.get("kind") or "").lower() == "organ" or spec.get("organ"):
        return organ_jobs.validate_organ({**spec, "kind": "organ"}, root)
    # CHIRON-TH0: capture the byte-exact request before aliases, routing, fallbacks, and floors.
    raw_chiron_model = spec.get("model")
    chiron_requested_model = raw_chiron_model if isinstance(raw_chiron_model, str) and raw_chiron_model else None
    chiron_preflight = chiron_model_policy.check(spec, chiron_requested_model, chiron_requested_model)
    if chiron_preflight.action == "block":
        raise ValueError(f"CHIRON_MODEL_POLICY: {chiron_preflight.reason}; requested={chiron_preflight.requested!r}. Nothing was queued.")
    agent = str(spec.get("agent", "")).lower()
    if agent in ("local", "opencode") and local_backends.ALIASES.get(str(spec.get("model") or "").strip().lower().removeprefix("local/")):
        spec = {**spec, "model": LOCAL_MODEL}      # the uncensored-build spellings (local_backends.ALIASES) are the resident local model (Qwen4)
    if agent == "opencode" and str(spec.get("model") or "").lower().startswith("local/"):
        # The local model has ONE GPU slot: whoever names it through the shared opencode CLI is queued in the same `local` slot pool
        # (2026-11-24: ChatGPT/VAZUF jobs, my own duplicates and the corridor runs all shared one llama-server and starved each other).
        agent = "local"
        spec = {**spec, "agent": "local"}
    # Native hunts occupy a local execution slot. OpenClaw, not the coding-agent
    # router, selects their model. Respect an explicit agent, avoid list and model.
    if (agent == AUTO and indago_job.eligible(spec) and not indago_job.is_fulltext(spec)
            and not spec.get("model") and "local" not in (spec.get("avoid") or [])):
        agent = "local"
        spec = {**spec, "agent": agent}
    locked_field = spec.get("agent_locked")
    locked = bool(locked_field) if locked_field is not None else agent != AUTO
    if spec.get("extra_high") not in (None, False, True):
        raise ValueError("extra_high must be a boolean")
    idle_kill = spec.get("idle_kill")
    if idle_kill is None:
        idle_kill = True
    if not isinstance(idle_kill, bool):
        raise ValueError("idle_kill must be a boolean")
    kind = str(spec.get("kind") or "unknown").lower()
    if kind not in KINDS:
        raise ValueError("kind must be one of: " + ", ".join(KINDS))
    mode = str(spec.get("mode", "audit")).lower()
    if mode not in ("audit", "code"):
        raise ValueError("mode must be audit or code")
    if mode == "code" and spec.get("allow_edits") is not True:
        raise ValueError("code mode requires allow_edits=true")
    if kind == indago_job.KIND:
        if mode != "audit":
            raise ValueError("indago-hunt must run in audit mode")
        indago_job.refuse_remote_host(spec)
    host = str(spec.get("host") or "local").strip().lower()
    if kind == indago_job.KIND:
        indago_job.refuse_remote_host({"host": host})
    if host != "local":
        if mode == "code":
            raise ValueError("code on remote host is not implemented yet (P3)")
        if spec.get("repo") or spec.get("new_repo"):
            raise ValueError("remote audit does not support repo/worktree in P1+P2")
        known = remote_host.load_hosts(root, create=root is not None) if root is not None else remote_host.DEFAULT_HOSTS
        if host not in known:
            raise ValueError(f"unknown remote host: {host}")
    if kind == indago_job.KIND:
        if mode != "audit":
            raise ValueError("indago-hunt must run in audit mode")
        indago_job.refuse_remote_host(spec)
    prompt = str(spec.get("prompt") or "")
    _validate_prompt_capacity(spec, prompt, agent, host, mode, kind)
    after = str(spec.get("after") or "") or None
    also_after: list[str] = []
    for dep in list(spec.get("also_after") or [])[:8]:
        dep = str(dep)
        if root is None or not job_dir(root, dep).exists():
            raise ValueError(f"also_after: unknown job {dep}")
        also_after.append(dep)
    parent_spec = None
    if after:
        if root is None or not job_dir(root, after).exists():
            raise ValueError(f"after: unknown job {after}")
        parent_spec = json_read(job_dir(root, after) / "spec.json")
    role, role_source = resolve_role(spec, kind, mode)
    routing = None
    pin_note = None
    if root is not None and agent in PROVIDERS + (AUTO,):
        rec = pin.get(root)
        if rec.get("agents"):
            needs_top = (role in ("analyze", "plan") or bool(spec.get("extra_high"))
                          or str(spec.get("model_tier") or "").lower() in ("premium", "extra") or bool(spec.get("escalation_reason")))
            if role == "review" and agent in PROVIDERS and not needs_top:
                # A named reviewer such as Claude still resolves to its premium
                # model; the Sol default only changes ordinary Codex review.
                pin_model, pin_tier, _ = resolve_model(
                    agent, kind, spec, role=role, role_source=role_source,
                    mode=mode, prompt_chars=len(prompt))
                needs_top = pin_tier == "premium" or tier_of(agent, pin_model) == "premium"
            exhausted: set[str] = set()
            for pinned in rec["agents"]:
                try:
                    if budget.assess(pinned).state == "exhausted":
                        exhausted.add(pinned)
                except Exception:
                    exhausted.add(pinned)
            load = {}
            with contextlib.suppress(Exception):
                load = agent_load(root, slot_config(root))
            free = {a: int(v["cap"]) - int(v["running"]) - int(v["queued"]) for a, v in load.items()}
            for entry, base in pin.ENTRY_AGENT.items():
                free[entry] = free.get(base, 0)
            # An explicit agent request (the caller named a real provider, not
            # agent=auto) is locked against the pin by default: the pin exists to
            # redirect work the caller left to the router, not to silently rewrite
            # a caller's own named choice. A caller may still opt in to being
            # pinned over by passing agent_locked=false (owner 2026-10-21,
            # HUB-CODING-FLOOR-001: the pin must never be how a coding job ends up
            # on a weaker agent/model than the caller asked for).
            over, why = pin.applies(rec, agent=agent, sensitive=bool(spec.get("sensitive")), locked=locked,
                                    experiment=bool(spec.get("experiment")), needs_top=needs_top,
                                    avoid=set(spec.get("avoid") or []) | block.agents(root), not_ready=not_ready_providers(root), exhausted=exhausted, free=free)
            if over:
                pin_note = {"from": agent, "to": over, "mode": rec["mode"], "reason": why}
                real = pin.ENTRY_AGENT.get(over, over)
                routing = {"agent": real, "model": "", "rule": "owner_pin", "decision": "PINNED", "candidates": [],
                           "skipped_not_ready": [], "avoided": [], "budget": {}, "pinned_from": agent, "pin_reason": why}
                agent = real
                spec = {**spec, "model": ""}   # a model name belongs to the agent the caller chose, not to the pinned one
                if over in pin.ENTRY_AGENT:    # pinned on the cheap Auto pool (cursor_auto): the cheap rung, never a named model
                    spec["model_tier"] = "cheap"
    if root is not None and agent in blocked_agents_for(root, {**spec, "role": role}):
        raise ValueError(f"BLOCKED_BY_OWNER: {agent} is blocked (stopped on the dashboard because its plan limit is nearly used up, or behind an owner gate that is "
                         f"closed - only the owner opens a gate). Choose another executor or agent=auto. Blocked now: {', '.join(sorted(block.agents(root)))}.")
    if root is not None and agent in reachability.unreachable(root):
        why = reachability.unreachable(root)[agent].get("detail", "")
        raise ValueError(f"PROVIDER_UNREACHABLE: the server behind {agent} does not answer ({why}); the hub checks it every 5 minutes and "
                         "puts it back into routing as soon as it answers. Choose another executor or agent=auto.")
    if agent == AUTO:
        if spec.get("model"):
            raise ValueError("model requires an explicit agent, not agent=auto")
        # agent=auto must never hand back a carrier the owner has blocked: the router picks the agent, the model comes from the tier afterwards, and the
        # owner's block on NAMED models (cursor at 97%) was only checked at the very end, so `auto` chose cursor and then refused to submit
        # (B20 m8 retry, 2026-10-14). Here a candidate whose chosen model is blocked is added to `avoid` and the route is taken again.
        avoid_now = list(spec.get("avoid") or [])
        for _ in range(len(PROVIDERS) + 1):
            routing = review_route(root, {**spec, "agent": "auto", "role": role, "avoid": avoid_now}) if role == "review" and model_guard_enabled() else None
            if routing is None:
                routing = route({"kind": kind,
                             "fast_path": bool(spec.get("fast_path")),
                             "long_context": bool(spec.get("long_context")),
                             "structured": bool(spec.get("structured")),
                             "sensitive": bool(spec.get("sensitive")),
                             "prompt_chars": len(prompt),
                             "unit_size": spec.get("unit_size"),
                             "mode": mode, "allow_edits": bool(spec.get("allow_edits")),
                             "repo": spec.get("repo") or (parent_spec.get("repo") if parent_spec else None),
                             "role": role, "edits_source": bool(spec.get("edits_source")),
                             # sampling's skip_top reads these: without them an extra-high or premium review went to a
                             # free sampled model (SubQ, every=1) and validate refused its own route (REVIEW_MODEL_TOO_WEAK)
                             "extra_high": bool(spec.get("extra_high")), "model_tier": spec.get("model_tier") or "",
                             "swarm_lane": bool((spec.get("swarm_lane") or {}).get("rewritten")) if isinstance(spec.get("swarm_lane"), dict) else False,
                             "author_agent": ((review_author(root, after, also_after) or {}).get("agent", "")
                                              if spec.get("swarm_member") and role == "review" else ""),
                             "paid_review_open": spec.get("paid_review_open"),
                             "avoid": avoid_now}, root)
                if role == "review" and model_guard_enabled():
                    routing["review_policy"] = {"all_exhausted": False, "exhausted": [], "reason": "top models unavailable"}
            agent = routing["agent"]
            destination_spec = clamp_retry_to_destination_ceiling(spec, agent, role, kind, mode)
            if internal and spec.get("_hub_coding_child") and coding_ceiling_enabled():
                destination_spec = hub_child_ceiling_spec(destination_spec, agent)
            enforce_retry_ceiling = bool(not destination_spec.get("owner_approved")
                                         and is_coding_work(role, kind, mode, bool(spec.get("edits_source")))
                                         and (spec.get("_hub_coding_child")
                                              or spec.get("retry_of") and coding_ceiling_enabled()))
            try:
                probe_model, _t, _s = resolve_model(agent, kind, destination_spec, from_rule=routing["model"] or "", role=role,
                                                    role_source=role_source, mode=mode, prompt_chars=len(prompt))
            except ValueError:
                break                                   # a real intake error is reported below, by the normal path
            if (enforce_retry_ceiling and
                    (not coding_model_allowed(agent, probe_model)
                     or root is not None and budget.assess(budget_key_of(agent, probe_model)).state == budget.EXHAUSTED)):
                avoid_now.append(agent)
                continue
            if root is not None and agent != "openrouter" and is_model_blocked(root, agent, probe_model, {**spec, "role": role}):
                avoid_now.append(agent)
                continue
            spec = destination_spec
            break
    if agent not in PROVIDERS:
        raise ValueError("agent must be one of: " + ", ".join(PROVIDERS + (AUTO,)))
    if spec.get("sensitive") and agent in EXTERNAL_SERVER_AGENTS:
        raise ValueError(f"sensitive work cannot use {agent}: it is an external server; name a local or subscription executor")
    if internal and spec.get("_hub_coding_child") and coding_ceiling_enabled():
        # Auto-routing is complete, so select this provider's ceiling without
        # carrying the source job's explicit model across the authority boundary.
        # This is independent of the advisory guard: approval is per job.
        spec = hub_child_ceiling_spec(spec, agent)
    urgency = str(spec.get("urgency") or "now").lower()
    if urgency not in URGENCY:
        raise ValueError("urgency must be one of: " + ", ".join(URGENCY))
    urgency_given = bool(spec.get("urgency"))
    deliver_by = str(spec.get("deliver_by") or "") or (next_morning() if urgency == "by_morning" else "")
    if deliver_by:
        try:
            datetime.fromisoformat(deliver_by)
        except ValueError:
            raise ValueError("deliver_by must be an ISO-8601 timestamp") from None
    unit_size_raw = spec.get("unit_size")
    unit_size_given = bool(unit_size_raw)
    if unit_size_given:
        unit_size = str(unit_size_raw).lower()
        if unit_size not in SIZE_BUCKETS:
            raise ValueError("unit_size must be one of: " + ", ".join(SIZE_BUCKETS))
    else:
        unit_size = classify_unit_size(len(prompt))
    spec = {**spec, "urgency": urgency}
    # Explicit unit_size may adjust the rung in resolve_model; an inferred class must not (Done when: omit = identical).
    if unit_size_given:
        spec = {**spec, "unit_size": unit_size}
    else:
        spec = {k: v for k, v in spec.items() if k != "unit_size"}
    # 2026-10-18: a SAMPLED model's id legitimately beats the spec's explicit model_tier (the experiment channel owns its choice); a router-picked
    # model on a ROUTE/PINNED decision does NOT — the router only chose the candidate list's first row, and an explicit model_tier must still step the
    # rung up. The "routing_rule" source is preserved when the spec carries no explicit tier (the original, pre-bug behavior).
    spec = {**spec, "_from_rule_is_sample": (routing or {}).get("decision") == "SAMPLE"}
    chosen_model, chosen_tier, model_source = resolve_model(
        agent, kind, spec, from_rule=routing["model"] if routing else "", role=role,
        role_source=role_source, mode=mode, prompt_chars=len(prompt))
    chosen_model, catalog_subst = catalog_live_model(root, agent, chosen_model, chosen_tier, model_source)
    if catalog_subst:
        model_source += "+catalog_fallback"
    repo_for_edits = spec.get("repo") or (parent_spec.get("repo") if parent_spec else None)
    mai_spec = {**spec, "kind": kind, "role": role, "repo": repo_for_edits}
    mai_ctx = None
    if agent == "mai" and root is not None:
        with contextlib.suppress(Exception):
            mai_ctx = (provider_catalog.model_limits(root, "mai", chosen_model) or {}).get("context")
    mai_direct_ok = agent == "mai" and direct.eligible("mai", mode, mai_spec, len(prompt), mai_ctx)
    mai_mini_ok = (agent == "mai" and mode == "code"
                   and os.environ.get("AIYE_MAI_MINIAGENT", "on") != "off"
                   and mai_agent.eligible(mai_spec, prompt))
    if agent in WEB_CHAT_AGENTS and not direct.eligible(agent, mode, mai_spec, len(prompt)):
        raise ValueError(f"GEMINI_WEB_DIRECT_ONLY: {agent} takes answer-only classify/analyze/review text (no repo, edits, sensitive or structured flag, "
                         "actor/project target, tools, code kind or a prompt over 30000 chars); the web chat is a governed free route with no paid fallback")
    # Owner 2026-12-20: MAI is an ordinary worker. What does not fit the direct call or mai_agent.py runs as a full
    # opencode agent (repository, edits, review of a working copy, project context). Only sensitive work stays off it:
    # the prompt leaves the machine for a university server.
    if agent == "mai" and not mai_direct_ok and not mai_mini_ok and spec.get("sensitive"):
        raise ValueError("MAI_NOT_FOR_SENSITIVE: mai is an external university server; choose a local or subscription agent for sensitive work")
    # Owner 2026-12-20: TyumGU is an ordinary worker too, like MAI (through the RU-exit proxy, see tyumgu_endpoint.py): code runs in the
    # existing tyumgu_agent.py mini-agent or the opencode agent over the local adapter (32k window). Sensitive work stays off it.
    if agent == "tyumgu" and spec.get("sensitive") and edits_repository({**spec, "kind": kind, "mode": mode, "repo": repo_for_edits}):
        raise ValueError("TYUMGU_NOT_FOR_SENSITIVE: tyumgu is an external university server; choose a local or subscription agent for sensitive work")
    if agent in FREE_ANSWER_AGENTS and agent not in ("mai", "tyumgu") and edits_repository({**spec, "kind": kind, "mode": mode,
            "repo": repo_for_edits}
            ) and not (routing or {}).get("decision") == "SAMPLE" and not mai_mini_ok:
        raise ValueError(f"ANSWER_ONLY_PROVIDER: {agent} cannot edit a repository; choose another agent or submit answer-only work")
    chosen_model, chosen_tier, surplus_record = surplus_promotion(
        agent, spec, role, chosen_model, chosen_tier, root)
    if surplus_record:
        model_source = f"surplus: {surplus_record['provider']} {surplus_record['from_tier']}->{chosen_tier} bonus={surplus_record['bonus']:.2f}"
    # The floor is the ceiling's mirror: a coding job never LAUNCHES below the
    # owner's minimum rung either, however it got there (explicit model, a
    # tier/role default, a pin or share redirect to a different agent). Silently
    # raise rather than refuse: unlike the ceiling, there is no owner_approved
    # escape hatch for "too cheap to code" (owner 2026-10-21, HUB-CODING-FLOOR-001).
    if coding_floor_enabled() and is_coding_work(role, kind, mode, bool(spec.get("edits_source"))):
        floor_model, floor_tier = coding_floor_raise(agent, chosen_model)
        if floor_model:
            chosen_model, model_source = floor_model, "coding_floor_raise"
            if floor_tier:
                chosen_tier = floor_tier
    # Re-check after every model-changing mechanism; direct jobs pass through this same validate path.
    chiron_effective = chiron_model_policy.check(spec, chiron_requested_model, chosen_model)
    if chiron_effective.action == "block":
        raise ValueError(f"CHIRON_MODEL_POLICY: {chiron_effective.reason}; requested={chiron_effective.requested!r}, effective={chiron_effective.effective!r}. Nothing was queued.")
    # Provider safety and owner blocks are intake constraints. Report them before
    # review quality policy so an invalid or blocked model cannot be hidden by a
    # REVIEW_MODEL_TOO_WEAK error.
    if agent == "openrouter" and not re.fullmatch(r"openrouter/[\w.\-/]+:free", chosen_model or ""):
        raise ValueError("openrouter accepts only FREE models (id ending in ':free', e.g. openrouter/nvidia/nemotron-3-super-120b-a12b:free): "
                         f"got '{chosen_model}'. The hub never spends money on OpenRouter.")
    if agent == "anthropic" and chosen_model != ANTHROPIC_MODEL:
        raise ValueError(f"anthropic accepts only {ANTHROPIC_MODEL} (the owner's decision 2026-10-15): got '{chosen_model}'.")
    if root is not None and is_model_blocked(root, agent, chosen_model, {**spec, "role": role}):
        raise ValueError(f"BLOCKED_BY_OWNER: the named models of {agent} are blocked ({chosen_model} is one of them). Its open Auto pool is the cheap rung: "
                         f"{cheap_model_of(agent) or 'auto'}; or choose another executor / agent=auto.")
    owner_approved = str(spec.get("owner_approved") or "").strip()[:300] or None
    if (coding_ceiling_enabled() and not owner_approved and is_coding_work(role, kind, mode, bool(spec.get("edits_source")))
            and not coding_model_allowed(agent, chosen_model)):
        allowed = ", ".join(coding_ceiling(agent).get("models", []))
        raise ValueError(f"CODING_CEILING_EXCEEDED: {agent}/{chosen_model or '(CLI default)'} cannot run coding work; allowed models: {allowed}. Only owner_approved='<why>' overrides this ceiling.")
    review_quality = None
    if model_guard_enabled():
        if role == "review":
            author = review_author(root, after, also_after)
            author_price = price_out(author.get("agent", ""), author.get("model", "")) if author else None
            lane_member = bool(spec.get("swarm_member"))
            if lane_member:
                # Swarm lane (owner 2026-12-26): a free reviewer after a paid author is better than no review. It is allowed and labelled.
                review_quality = swarm_lane.review_quality(agent, has_paid_author(root, after, also_after), swarm_lane.load(root))
            elif agent in FREE_ANSWER_AGENTS and has_paid_author(root, after, also_after):
                raise ValueError("REVIEWER_WEAKER_THAN_AUTHOR: a free reviewer may never follow a paid author, even when the author's exact market price is unknown or paid review capacity is exhausted.")
            policy = review_weaker_fallback(agent, chosen_model, author_price,
                                            bool(spec.get("extra_high") or spec.get("model_tier") == "extra"),
                                            root=root)
            if routing is not None:
                routed = routing.get("review_policy", {})
                policy["exhausted"] = [list(item) for item in sorted({k: used for k, used in
                                              routed.get("exhausted", []) + policy["exhausted"]}.items())]
                policy["exhausted_providers"] = sorted(set(routed.get("exhausted_providers", [])) |
                                                       set(policy["exhausted_providers"]))
                routing["review_policy"] = {**routed, **policy}
            reviewer_price = policy["got"]
            if (not lane_member and author_price is not None and reviewer_price is not None
                    and reviewer_price < author_price
                    and (reviewer_price == 0 and author_price > 0
                         or not (owner_approved or policy["all_exhausted"]))):
                remedy = ("A free reviewer cannot review a paid author."
                          if reviewer_price == 0 else
                          "Pick a reviewer of the same or a higher price, or pass owner_approved='<why>'.")
                raise ValueError(f"REVIEWER_WEAKER_THAN_AUTHOR: reviewer {agent}/{chosen_model} ${reviewer_price:g}/M output is cheaper than author {author.get('agent')}/{author.get('model')} ${author_price:g}/M output. {remedy}")
            if (not lane_member and (reviewer_price is None or reviewer_price < policy["wanted"]
                    and not policy["all_exhausted"] and not top_review_model(agent, chosen_model))):
                raise ValueError("REVIEW_MODEL_TOO_WEAK: select a priced premium reviewer; "
                                 "an unknown model cannot establish review strength.")
    if root is not None:
        budget_key = budget_key_of(agent, chosen_model)
        if budget.assess(budget_key).state == budget.EXHAUSTED:
            raise ValueError(f"BUDGET_RESERVE_EXHAUSTED: {budget_key} has reached its headless-work reserve; "
                             "choose another executor or use the owner's pin/gate/dashboard block.")
    spec = {**spec, "model": chosen_model}
    if routing is not None:
        routing["model_tier"], routing["model_source"] = chosen_tier, model_source
    # the local model is slow (one GPU slot, ~25 min for a named-place edit): its default limit is an hour, not 15 minutes
    max_seconds = int(spec.get("max_seconds") or (LOCAL_DEFAULT_SECONDS if agent == "local" else DEFAULT_MAX_SECONDS))
    if agent == "local" and spec.get("mode") == "code" and max_seconds < LOCAL_CODE_FLOOR_SECONDS:
        # watch stats 2026-11-25: 4 of 6 local code jobs with an explicit 600-900 s limit timed out, while successes took 4-45 min
        max_seconds = LOCAL_CODE_FLOOR_SECONDS
    max_seconds_requested = None
    floor = time_floor(agent, mode, spec)
    if floor and max_seconds < floor:
        max_seconds_requested, max_seconds = max_seconds, floor      # a model that needs hours is not given 15 minutes (owner 2026-12-02)
    max_turns = int(spec.get("max_turns", 100))
    ceiling = MAX_LONG_MINIMAX_SECONDS if long_minimax({
        **spec, "agent": agent, "mode": mode, "model": chosen_model, "max_seconds": max_seconds,
    }) else MAX_SECONDS
    if kind == indago_job.KIND and not indago_job.is_fulltext(spec):
        # Native hunts own their liveness checks and can be silent for a whole wave.
        if spec.get("idle_kill") is None:
            idle_kill = False
        total = indago_job.hunt_fields(spec).get("max_total")
        if total and spec.get("max_seconds") and int(spec["max_seconds"]) < total:
            raise ValueError("indago-hunt max_seconds must cover max_total")
        if not total:
            # the caller's own job limit is the hunt's budget; with no numbers at all it is a whole hunt
            total = int(spec.get("max_seconds") or indago_job.DEFAULT_TOTAL_S)
            if not 45 <= total <= indago_job.HUNT_LIMITS["max_total"][1]:
                raise ValueError("indago-hunt max_seconds must be 45..172800")
            spec = {**spec, "max_total": total}
        ceiling = indago_job.MAX_WALL_S
        max_seconds = max(max_seconds, total + indago_job.OVERHEAD_S)
    if not 20 <= max_seconds <= ceiling:
        raise ValueError(f"max_seconds must be 20..{ceiling}")
    if not 1 <= max_turns <= 200:
        raise ValueError("max_turns must be 1..200")
    # HUB-TURNS-DEFAULT-002: a small EXPLICIT max_turns on real coding/review/planning work rarely
    # finishes (jx-ef8417708bc6 and siblings died at "Reached max turns (8)"); raise it to the floor
    # in routing_rules.json's max_turns_floor, never for an experiment, a classification/extraction
    # kind, or an agent/role outside the floor's lists (the direct/answer-only path never reaches here).
    max_turns_requested = None
    if ("max_turns" in spec and turns_floor_enabled() and not str(spec.get("experiment") or "").strip()):
        floor_cfg = json_read(ROUTING_RULES).get("max_turns_floor") or {}
        floor_min = int(floor_cfg.get("min", 0))
        if (agent in (floor_cfg.get("agents") or []) and role in (floor_cfg.get("roles") or [])
                and kind not in ("classification", "extraction") and max_turns < floor_min):
            max_turns_requested = max_turns
            max_turns = floor_min
    new_repo = spec.get("new_repo")
    if new_repo and spec.get("repo"):
        raise ValueError("pass either repo or new_repo, not both")
    if new_repo and mode != "code":
        raise ValueError("new_repo requires mode=code")
    repo_state = None
    repo = spec.get("repo") or (parent_spec.get("repo") if parent_spec else None)
    if spec.get("repo"):
        repo = project_registry.resolve_repo(spec["repo"])   # a project name/alias -> its canonical path; a path stays as is
    if new_repo and repo:
        raise ValueError("new_repo cannot be combined with an inherited repository")
    if new_repo:
        project_registry.check_new_name(new_repo)            # a variant of a known project is refused (fragmentation)
        ecology_preflight.new_repo_path(new_repo)
    if repo:
        repo = str(checked_repo(str(repo)))
        if not new_repo and project_registry.checkout_identity(repo) is None:
            project_registry.auto_register_checkout(repo)   # first order from a plain, unregistered project checkout (never raises)
    project = project_registry.checkout_identity(repo) if repo else None
    origin_default = str((project or {}).get("default_ref") or "") if (project or {}).get("origin_default") else ""
    path_scope = normalize_path_scope(spec.get("path_scope"))
    if path_scope and (mode != "code" or not repo or new_repo):
        raise ValueError("path_scope needs mode=code and one existing repository")
    canonical_origin_sha = ""
    if origin_default:
        origin_slug = str((project or {}).get("slug") or "")
        try:
            origin = git(Path(repo), "remote", "get-url", "origin", timeout=10)
        except RuntimeError as exc:
            raise ValueError("PROJECT_ORIGIN_MISMATCH: canonical origin is missing; repair the registered checkout. Nothing was queued.") from exc
        if not origin_slug or project_registry.github_origin_slug(origin) != origin_slug.casefold():
            raise ValueError(f"PROJECT_ORIGIN_MISMATCH: canonical origin must be GitHub {origin_slug}; inspect the registered checkout. Nothing was queued.")
    work_ticket_prefix = str((project or {}).get("work_ticket_prefix") or "")
    if work_ticket_prefix and mode == "code" and spec.get("in_place"):
        raise ValueError("PROJECT_WORKTREE_REQUIRED: use an isolated project worktree; omit in_place. Nothing was queued.")
    explicit_in_place = False if path_scope else spec.get("in_place")
    # A path-scoped job always uses a private worktree: canonical files, the current branch and its remote are untouched.
    # False means the old isolated-worktree route; it is not a refusal of an explicit in_place request.
    in_place_job = bool(explicit_in_place) and in_place.enabled()
    default_in_place = (not origin_default and explicit_in_place is None and in_place.enabled() and in_place.default_enabled() and mode == "code" and bool(repo) and not new_repo
                        and not (parent_spec and not spec.get("repo")) and agent in in_place.IN_PLACE_AGENTS and not spec.get("after")
                        and not spec.get("also_after") and str(spec.get("ref") or "HEAD") == "HEAD" and not spec.get("ref_sha")
                        and not spec.get("branch_work_id"))
    if default_in_place:
        try:        # the folder is clean and free: work in it. Dirty or busy: the old private worktree, the job is not refused
            in_place.check(root, repo, git, lambda r, j: job_status(r, j).get("state", ""))
            in_place_job = True
        except ValueError:
            in_place_job = False
    if in_place_job and explicit_in_place:
        if not repo or new_repo or (parent_spec and not spec.get("repo")):
            raise ValueError("in_place works in an existing project: pass repo (name or path), not new_repo")
        if mode != "code" or not spec.get("allow_edits", True):
            raise ValueError("in_place needs mode=code with allow_edits=true")
        if agent not in in_place.IN_PLACE_AGENTS:
            raise ValueError("in_place runs on agent=claude, codex or codex2 only (they leave nothing of their own in the project folder); "
                             f"got '{agent}'. Name one of them or order without in_place.")
        if spec.get("after") or spec.get("also_after") or str(spec.get("ref") or "HEAD") != "HEAD" or spec.get("ref_sha"):
            raise ValueError("in_place starts from the project's current state: no ref, ref_sha or after")
        in_place.check(root, repo, git, lambda r, j: job_status(r, j).get("state", ""))
    explicit_ref = "ref" in spec and spec.get("ref") is not None and str(spec.get("ref")).strip() != ""
    ref = str(spec.get("ref") or "HEAD")
    if ref == "@after":
        if not (after and repo and parent_spec and parent_spec.get("repo")):
            raise ValueError("ref=@after needs `after` pointing at a job that ran in a repository")
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}", ref) or ".." in ref or "@{" in ref:
            raise ValueError("invalid git ref")
        if new_repo and ref != "HEAD":
            raise ValueError("new_repo requires ref=HEAD")
    # Resolve the default base only when ref was omitted. An explicit HEAD keeps
    # ordinary Git semantics and refers to the repository's current checkout.
    resolved_ref = ref
    resolved_sha = ""
    resolved_source = ""
    
    if not explicit_ref:
        # Same-repo follower (after / spawn / retry) without an explicit ref keeps the
        # source job's exact recorded base_sha — never re-resolve a moving default.
        parent_repo = (parent_spec or {}).get("repo")
        same_parent_repo = bool(
            repo and parent_repo and parent_spec and parent_spec.get("base_sha")
            and Path(str(repo)).resolve() == Path(str(parent_repo)).resolve())
        if same_parent_repo:
            resolved_ref = str(parent_spec["base_sha"])
            resolved_sha = str(parent_spec["base_sha"])
            resolved_source = "parent_base"
        elif repo and origin_default:
            resolved_ref = "refs/remotes/origin/" + origin_default
            try:
                resolved_sha = git(Path(repo), "rev-parse", "--verify", resolved_ref + "^{commit}", timeout=10)
            except RuntimeError as exc:
                raise ValueError(f"PROJECT_DEFAULT_UNAVAILABLE: {resolved_ref}; use a refreshed canonical checkout or an explicitly pinned ref. Nothing was queued.") from exc
            resolved_source = "project_default"
        elif repo:
            repo_path = Path(repo)
            resolved_ref, resolved_sha, resolved_source = resolve_default_base(repo_path, root)
            # If the resolved ref is different from HEAD, validate it
            if resolved_ref != "HEAD":
                try:
                    git(repo_path, "rev-parse", "--verify", resolved_ref + "^{commit}", timeout=10)
                except RuntimeError:
                    # If validation fails, fall back to HEAD
                    resolved_ref, resolved_sha, resolved_source = "HEAD", "", "fallback_head"
    elif ref != "@after":
        # Validate the explicitly provided ref
        if repo:
            if origin_default and ref in {origin_default, "origin/" + origin_default, "refs/heads/" + origin_default}:
                resolved_ref = "refs/remotes/origin/" + origin_default
            try:
                resolved_sha = git(Path(repo), "rev-parse", "--verify", resolved_ref + "^{commit}")
            except RuntimeError as exc:
                if not origin_default:
                    raise
                raise ValueError(f"PROJECT_REF_UNAVAILABLE: {resolved_ref}; refresh the canonical checkout or omit ref for its default. Nothing was queued.") from exc
            resolved_source = "explicit"
    if (origin_default and mode == "code" and not internal and not parent_spec
            and not spec.get("branch_work_id") and ref != "@after"):
        canonical_ref = "refs/remotes/origin/" + origin_default
        try:
            canonical_origin_sha = resolved_sha if resolved_ref == canonical_ref else git(
                Path(repo), "rev-parse", "--verify", canonical_ref + "^{commit}", timeout=10)
        except RuntimeError as exc:
            raise ValueError(f"PROJECT_DEFAULT_UNAVAILABLE: {canonical_ref}; refresh the canonical checkout. Nothing was queued.") from exc
        if resolved_sha != canonical_origin_sha:
            raise ValueError(f"PROJECT_BASE_NOT_CANONICAL: start a fresh order from {canonical_ref} ({canonical_origin_sha}); omit ref. Nothing was queued.")
    model = str(spec.get("model") or "")
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/._:+-]{0,99}", model):
        raise ValueError("model must be a safe provider/model identifier")
    ticket = str(spec.get("ticket") or "").strip()[:80] or None
    ticket_source = "explicit" if ticket else None
    if not ticket:
        m = TICKET_RE.search(str(spec.get("purpose") or "") + "\n" + prompt[:4000])
        ticket, ticket_source = (m.group(0), "inferred") if m else (None, None)
    if not ticket and parent_spec and parent_spec.get("ticket"):
        ticket, ticket_source = parent_spec["ticket"], "inherited"
    if work_ticket_prefix and mode == "code" and not re.fullmatch(re.escape(work_ticket_prefix) + r"-[0-9]{3}", ticket or ""):
        raise ValueError(f"PROJECT_TICKET_REQUIRED: use a registered project issue such as {work_ticket_prefix}-001. Nothing was queued.")
    experiment = str(spec.get("experiment") or "").strip()[:200] or None
    order_reason, order_reason_note = chat_reason.normalize_reason(spec.get("reason"), spec.get("reason_note"))
    project_target = str(spec.get("project_target") or "").strip()[:120] or None
    policy_key = str(spec.get("policy_key") or "").strip()[:80] or None
    ref_sha = str(spec.get("ref_sha") or spec.get("expected_ref_sha") or "").strip()[:64] or None
    if origin_default and ref_sha and resolved_sha and ref_sha.lower() != resolved_sha.lower():
        raise ValueError(f"PROJECT_REF_STALE: {resolved_ref} now resolves to {resolved_sha}, not {ref_sha}; inspect current Git evidence before resubmitting. Nothing was queued.")
    ref_sha_source = (str(spec.get("ref_sha_source") or "").strip()[:40] or None) if internal else None
    if new_repo and ref_sha:
        raise ValueError("new_repo cannot specify ref_sha before the initial commit exists")
    authority_pointer = str(spec.get("authority_pointer") or "").strip()[:500] or None
    actor_mount = str(spec.get("actor_mount") or spec.get("named_mount") or "").strip()[:120] or None
    goal_doc = str(spec.get("goal_doc") or "").strip()[:500] or None
    raw_refs = spec.get("goal_refs") or spec.get("goal_ref") or []
    goal_refs = [str(r).strip()[:500] for r in ([raw_refs] if isinstance(raw_refs, str) else raw_refs) if str(r).strip()][:10]
    outcome = str(spec.get("outcome") or "").strip()[:600] or None
    effort = completion_contract.normalize_effort(spec.get("effort"))
    required_artifacts = completion_contract.normalize_list(spec.get("required_artifacts"), "required_artifacts", paths=True)
    required_sections = completion_contract.normalize_list(spec.get("required_sections"), "required_sections")
    acceptance_criteria = spec.get("acceptance_criteria")
    if acceptance_criteria is not None and semantic_gate._criteria(
            {"acceptance_criteria": acceptance_criteria}) is None:
        raise ValueError("acceptance_criteria must be a list of uniquely ID'd, "
                         "predeclared objective checks with required_output_fragments")
    granted_cmds, refused_cmds = command_grants.honoured(root, spec.get("allow_commands")) if root is not None else ([], [])
    if agent != "claude":
        granted_cmds, refused_cmds = [], list(granted_cmds) + list(refused_cmds)        # only the Claude CLI takes a per-command allow-list
    clean = {
        "allow_commands": granted_cmds, "allow_commands_refused": refused_cmds,
        "agent": agent, "mode": mode, "allow_edits": mode == "code", "host": host,
        "max_seconds": max_seconds, "max_turns": max_turns, "max_turns_requested": max_turns_requested,
        **({"max_seconds_requested": max_seconds_requested} if max_seconds_requested else {}),
        "repo": repo, "ref": resolved_ref if origin_default and ref != "@after" else ref,
        "project_work_ticket_prefix": work_ticket_prefix or None, "project_pr_base": origin_default or None,
        "prompt": prompt, "in_place": in_place_job or None, "in_place_default": bool(default_in_place and in_place_job) or None,
        "new_repo": new_repo, "repo_state": repo_state,
        "client": str(spec.get("client") or "AIYE")[:80],
        "caller": callerinfo.clean(spec.get("caller")),
        "purpose": str(spec.get("purpose") or "")[:240],
        "model": model,
        "model_tier": chosen_tier,
        "model_source": model_source,
        "extra_high": bool(spec.get("extra_high") or role == "review" and spec.get("model_tier") == "extra"),
        "kind": kind,
        "test_cmd": spec.get("test_cmd") or None,
        "tests_needed": bool(spec.get("test_cmd") or spec.get("acceptance_criteria") or spec.get("tests_needed")),
        "edits_source": bool(spec.get("edits_source")),
        "routing": routing,
        "sensitive": bool(spec.get("sensitive")),
        "artifact_parent": str(spec.get("artifact_parent") or "")[:20] or None,
        "flags": {k: bool(spec.get(k)) for k in ("fast_path", "long_context", "structured")},
        "avoid": [a for a in (spec.get("avoid") or []) if a in PROVIDERS],
        "attempt": int(spec.get("attempt") or 1),
        "retry_of": str(spec.get("retry_of") or "")[:20] or None,
        "not_before": spec.get("not_before") or None,
        "urgency": urgency, "urgency_given": urgency_given, "deliver_by": deliver_by or None,
        "unit_size": unit_size, "unit_size_given": unit_size_given,
        "role": role, "role_source": role_source,
        "after": after, "also_after": also_after, "ticket": ticket, "ticket_source": ticket_source,
        "experiment": experiment,
        "order_reason": order_reason, "order_reason_note": order_reason_note, "order_source": chat_reason.source_of(spec),
        "decision_id": str(spec.get("decision_id") or "")[:40] or None,
        "escalation_reason": str(spec.get("escalation_reason") or "")[:300] or None,
        "review_quality": review_quality,
        "owner_approved": owner_approved,
        "agent_locked": locked,
        "run_tests": bool(spec.get("run_tests")) and bool(repo or new_repo) and mode == "code",
        "needs_tests_pass": bool(spec.get("needs_tests_pass")),
        "direct": (bool(spec["direct"]) if spec.get("direct") is not None else None),
        "ecology": "full" if spec.get("ecology") == "full" else None,
        "duplicate_ok": str(spec.get("duplicate_ok") or "")[:200] or None,
        "supersedes": str(spec.get("supersedes") or "")[:20] or None,
        "fix_for": str(spec.get("fix_for") or "")[:20] or None,
        "fix_cycles_left": max(0, min(pipeline.FIX_CYCLES_MAX, int(spec.get("fix_cycles_left") or 0))),
        # B20 review-rework test repairs must retain their lineage through
        # submit() normalization so B18 can enforce the shared cap/stop rule.
        "review_rework_fix": bool(spec.get("review_rework_fix")),
        "tests_ref": str(spec.get("tests_ref") or "")[:64] or None,
        "context_from_after": bool(spec.get("context_from_after")),
        "order_id": str(spec.get("order_id") or "")[:20] or None,
        "step_id": str(spec.get("step_id") or "")[:20] or None,
        "project_target": project_target,
        "policy_key": policy_key,
        "ref_sha": ref_sha,
        "ref_sha_source": ref_sha_source,
        "authority_pointer": authority_pointer,
        "actor_mount": actor_mount,
        "goal_doc": goal_doc, "goal_refs": goal_refs, "outcome": outcome,
        "drive_tools": (bool(spec["drive_tools"]) if spec.get("drive_tools") is not None else None),
        "tools": job_tools.normalize_request(spec.get("tools")) or None,
        "allow_missing_sources": bool(spec.get("allow_missing_sources")),
        "require_actor_mount": bool(spec.get("require_actor_mount")),
        "acceptance_criteria": acceptance_criteria,
        "expected_outputs": organ_jobs.normalize_expected_outputs(spec.get("expected_outputs")),
        "effort": effort,
        "required_artifacts": required_artifacts,
        "required_sections": required_sections,
        "loop_key": str(spec.get("loop_key") or "")[:100] or None,
        "loop_source": str(spec.get("loop_source") or "")[:20] or None,
        "loop_review_of": str(spec.get("loop_review_of") or "")[:20] or None,
        "loop_deadline_at": float(spec.get("loop_deadline_at") or 0) or None,
        "seshat_mutate_admission": (
            str(spec.get("seshat_mutate_admission") or "").strip()[:128] or None),
        "branch_exception_id": str(spec.get("branch_exception_id") or "").strip()[:40] or None,
        "branch_requested_by": str(spec.get("branch_requested_by") or "").strip()[:160] or None,
        "branch_work_id": str(spec.get("branch_work_id") or "").strip()[:20] or None,
        "path_scope": path_scope or None,
        "idle_kill": idle_kill,
        # an explicit continuation (executor.py continue): this job starts from the named job's snapshot
        "continues_from": str(spec.get("continues_from") or "")[:40] or None,
        "order_size_estimate": spec.get("order_size_estimate") if isinstance(spec.get("order_size_estimate"), dict) else None,
    }
    if kind == indago_job.KIND:
        indago_job.validate_target(spec)
        clean.update(indago_job.hunt_fields(spec))
    clean["base_ref"] = resolved_ref
    clean["base_sha"] = resolved_sha
    clean["base_ref_source"] = resolved_source
    if agent == "local" and spec.get("model"):
        # Any local model by name; the hub, not the caller, picks the substrate (local_backends.py). the resident Qwen4 keeps the opencode agent path;
        # every other local model (vision, Ollama, torch) is ONE direct call that answers the prompt, so it needs no repo and no tools.
        try:
            if local_backends.backend_for(str(spec["model"])) != "llama-server":
                if mode == "code":
                    raise ValueError(f"{spec['model']} is answered by one direct call: code mode needs the agent path (local/qwen4-35b-a3b)")
                clean["local_direct"] = True
                clean["local_image"] = str(spec.get("image") or "")[:500] or None
                clean["local_audio"] = str(spec.get("audio") or "")[:500] or None
                # owner 2026-12-20: refused at submit when the call does not match the model's purpose (local_backends.passport)
                local_backends.check_purpose(str(spec["model"]), clean["local_image"], clean["local_audio"], experiment=bool(experiment))
        except local_backends.PurposeRefused as exc:
            raise ValueError(str(exc)) from exc
        except local_backends.BackendError as exc:
            raise ValueError(f"LOCAL_MODEL_UNAVAILABLE: {exc}") from exc
    if loop_engine.loops_enabled() and spec.get("loop_scope"):
        clean["loop_scope"] = spec["loop_scope"]
    if isinstance(spec.get("fix_scope"), list) and spec["fix_scope"]:   # set by pipeline.spawn_fix: automatic fixes stay in the author's paths
        clean["fix_scope"] = [str(x) for x in spec["fix_scope"][:50]]
        clean["loop_token_budget"] = spec.get("loop_token_budget")
    if surplus_record:
        clean["surplus"] = surplus_record
    clean["advice"] = [] if experiment else advise(clean, root, "max_turns" in spec)
    if not internal and not os.environ.get("AIYE_EXEC_JOB_ID"):
        # soft "say why you send this to the hub": advice only, never a refusal (chat_reason.py)
        with contextlib.suppress(Exception):
            small_hint = chat_reason.hint(clean, len(prompt))
            if small_hint:
                clean["advice"].append(small_hint)
    if effort in completion_contract.EXPENSIVE_EFFORTS and not experiment:
        eplan = completion_contract.effort_plan(agent, effort)
        clean["advice"].append({
            "code": "effort_costs_more", "level": "info",
            "message": (f"effort={effort} makes {agent} think longer: more reasoning tokens and wall-clock per job than its default "
                        "(Codex medium / Claude CLI default), spent from the same subscription limits. "
                        + ("" if eplan["applied_flag"] else f"It will NOT be applied: {eplan['reason']}. ")
                        + "Raise --max-seconds if the job times out.")})
    if spec.get("_organ_intent") and not experiment:
        hit = spec["_organ_intent"]
        if not any(a.get("code") == "use_organ_transcribe" for a in clean["advice"]):
            clean["advice"].append(organ_jobs.advice_entry(hit.get("source"), clean.get("ticket"), False))
    if role == "review" and model_guard_enabled():
        authors = review_authors(root, after, also_after)
        author = review_author(root, after, also_after)
        if (any(price_out(old.get("agent", ""), old.get("model", "")) is None for old in authors)
                or (authors and price_out(agent, chosen_model) is None)):
            clean["advice"].append({"code": "review_price_unknown", "level": "warn", "message": "Author or reviewer output price is unknown; reviewer strength could not be compared."})
        policy = review_weaker_fallback(agent, chosen_model,
                                        price_out(author.get("agent", ""), author.get("model", "")) if author else None,
                                        bool(spec.get("extra_high") or spec.get("model_tier") == "extra"),
                                        root=root)
        routed = (routing or {}).get("review_policy", {})
        policy["exhausted"] = [list(item) for item in sorted({k: used for k, used in
                                      routed.get("exhausted", []) + policy["exhausted"]}.items())]
        policy["exhausted_providers"] = sorted(set(routed.get("exhausted_providers", [])) |
                                               set(policy["exhausted_providers"]))
        clean["review_policy"] = {**routed, **policy}
        if policy["got"] is not None and policy["got"] < policy["wanted"] and policy["all_exhausted"]:
            clean["advice"].append({"code": "review_on_weaker_model", "level": "warn",
                                    "wanted": policy["wanted"], "got": policy["got"],
                                    "exhausted_providers": policy["exhausted_providers"],
                                    "exhausted": clean["review_policy"]["exhausted"],
                                    "message": "Stronger review model budgets are exhausted; using a weaker reviewer."})
    if top_gate.mode() != "off":
        # Evidence (HUB-TOPGATE-001) plus the rate cap (HUB-TOPGATE-002 item 3). Advice mode only
        # RECORDS both and never changes routing or raises; enforce mode additionally lets the cap
        # refuse the job - it never raises a model above the coding ceiling, it only blocks a
        # premium/extra pick once the trailing share is already at the limit. owner_approved (the
        # same field the coding ceiling already uses) is the only override, in either mode.
        # History (prior same-ticket+role outcomes) is still unwired: an empty list here means the
        # escalation-by-failure signal is inert until a caller gathers it.
        # Recorded at clean["top_gate"], not clean["routing"]["top_gate"]: `routing` is None for
        # an explicitly-named, non-pinned agent (see test_executor.py's routing-is-None contract),
        # and top_gate evidence applies regardless of whether a routing decision was made at all.
        gate_mode = top_gate.mode()
        gate = top_gate.assess({**spec, "role": role, "kind": kind, "mode": mode, "ticket": ticket},
                           history=top_gate_history(root, ticket, role))
        cap = top_gate.rate_cap(role, chosen_tier, top_gate_population(root))
        clean["top_gate"] = {**gate, "mode": gate_mode, "cap_used": cap["cap_used"], "cap_reached": cap["cap_reached"]}
        if cap["cap_reached"] and not owner_approved:
            if gate_mode == "enforce":
                raise ValueError(
                    f"TOP_GATE_CAP_REACHED: premium/extra jobs already use {cap['cap_used']:.0%} of the "
                    f"last 24h's non-exempt auto-routed/explicit jobs (cap {cap['max_share']:.0%}); use "
                    "the middle rung (model_tier=standard) or pass owner_approved='<why>' to override.")
            clean["advice"].append({"code": "top_cap_reached", "level": "warn",
                                    "cap_used": cap["cap_used"], "max_share": cap["max_share"],
                                    "message": "Premium/extra jobs are at or above the top_gate rate cap "
                                               "for the last 24h; consider the middle rung (model_tier=standard)."})
    preflight = ecology_preflight.run_preflight(clean, root=root, phase="validate")
    # Pin an ordinary repository job to the exact commit observed by validation.  Without this,
    # a queued job submitted with the default ``ref=HEAD`` was re-resolved at execution time and
    # could silently run against a different snapshot.  Explicit caller pins retain precedence;
    # @after is intentionally resolved only after its dependency completes.
    _pin_observed_ref(clean, preflight, "hub_validate_observation")
    if new_repo:
        # The checkout does not exist yet. Check every independent preflight gate now;
        # submit() records the complete Git/source preflight after acceptance.
        missing = {ecology_preflight.missing_repo_help(), "project_target set but no repo path supplied"}
        preflight["blocks"] = [b for b in preflight["blocks"] if b not in missing]
        preflight["verdict"] = "BLOCKED" if preflight["blocks"] else "PARTIAL"
        preflight["unresolved"].append("new_repo:pending_initialization")
    ecology_preflight.assert_runnable(preflight)
    clean["ecology_preflight"] = preflight
    return clean

def job_dir(root: Path, jid: str) -> Path:
    if not re.fullmatch(r"jx-[a-f0-9]{12}", jid):
        raise ValueError("invalid job id")
    hot = root / "jobs" / jid
    if not hot.exists():                       # scripts/hub-archive-jobs.py moves finished old jobs out of the hot directory
        archived = root / "jobs-archive" / jid
        if archived.exists():
            return archived
    return hot


def _publication_lock(folder: Path) -> Path:
    # The lock must be usable before the job directory exists. Both submit and
    # recovery acquire it before the per-repository intake lock.
    return folder.parent / ("." + folder.name + ".publication.lock")

def spawn_context(root: Path, raw: dict[str, Any], parent_id: str) -> dict[str, Any]:
    """AGENTS-SPAWN: a running job's agent delegates a sub-task. Enforce depth, no cycles,
    no privilege escalation and the parent's remaining time."""
    pdir = job_dir(root, parent_id)
    if not pdir.exists():
        raise ValueError(f"AGENTS-SPAWN refused: parent job {parent_id} not found")
    pspec, pstat = json_read(pdir / "spec.json"), json_read(pdir / "status.json")
    if pstat.get("state") != "RUNNING":
        raise ValueError(f"AGENTS-SPAWN refused: parent {parent_id} is {pstat.get('state')}, not RUNNING")
    depth = int(pspec.get("depth") or 0) + 1
    if depth > MAX_DEPTH:
        raise ValueError(f"AGENTS-SPAWN refused: depth {depth} exceeds {MAX_DEPTH}")
    chain = list(pspec.get("chain") or []) + [pspec["agent"]]
    agent = str(raw.get("agent") or AUTO).lower()
    if agent in chain:
        raise ValueError(f"AGENTS-SPAWN refused: {agent} is already in the delegation chain {chain} (cycle)")
    if pspec["mode"] == "audit" and str(raw.get("mode") or "audit").lower() == "code":
        raise ValueError("AGENTS-SPAWN refused: an audit job cannot spawn a code job")
    started = datetime.fromisoformat(pstat["started_at"])
    remaining = int(pspec["max_seconds"] - (datetime.now(timezone.utc) - started).total_seconds() - 30)
    if remaining < 60:
        raise ValueError(f"AGENTS-SPAWN refused: parent has {max(remaining, 0)}s left")
    out = dict(raw)
    out.update(depth=depth, parent=parent_id, chain=chain, caller=pspec.get("caller") or raw.get("caller"),   # a sub-task belongs to the parent's chat
               max_seconds=min(int(raw.get("max_seconds") or DEFAULT_MAX_SECONDS), remaining),
               avoid=sorted(set(raw.get("avoid") or []) | set(chain)),
               client=f"{pspec['client']}>{parent_id}"[:80])
    if pspec.get("repo"):
        if not out.get("repo"):
            out["repo"] = pspec["repo"]
        same_repo = Path(str(out["repo"])).resolve() == Path(str(pspec["repo"])).resolve()
        if same_repo and not out.get("ref"):
            # Child may pass the same repo itself; still pin the parent's exact base_sha.
            out["ref"] = pspec["base_sha"] if pspec.get("base_sha") else (pspec.get("ref") or "HEAD")
        if same_repo:
            # A bounded multi-use exception may cover an explicitly related Hub child.
            # authorize_exception consumes another use; it never silently widens the grant.
            for key in ("branch_exception_id", "branch_requested_by", "branch_work_id"):
                if not out.get(key) and pspec.get(key):
                    out[key] = pspec[key]
            if not out.get("path_scope") and pspec.get("path_scope"):
                out["path_scope"] = pspec["path_scope"]
    return out


def seshat_setting(name: str, root: Path | None = None) -> str:
    """Return a Hub-owned SESHAT setting, with the process environment taking priority.

    The supervisor may be launched with a clean environment, so live settings also live in
    ``<hub root>/seshat_config.json``.  Read the small file on every call: this deliberately
    keeps no process cache (and therefore no cache that can outlive the file's mtime).
    """
    env_names = {"gate": "AIYE_SESHAT_PREPAID_GATE", "mode": "AIYE_SESHAT_ISSUER_MODE"}
    defaults = {"gate": "off", "mode": "service"}
    if name not in env_names:
        raise ValueError(f"unknown SESHAT setting: {name}")
    env_value = os.environ.get(env_names[name])
    if env_value is not None:
        return env_value.strip().lower()
    config = json_read_safe((root or DEFAULT_ROOT) / "seshat_config.json", {}) or {}
    value = config.get(name) if isinstance(config, dict) else None
    return value.strip().lower() if isinstance(value, str) else defaults[name]


def seshat_prepaid_gate_enabled(root: Path | None = None) -> bool:
    """The pre-enqueue SESHAT G1 authorization seam (docs/SESHAT_ISSUER_REVIEW_AND_PLAN.md
    Part 2, Phase 1/2). OFF by default: every existing submit() caller behaves exactly as
    today unless an operator explicitly sets this. There is no install step, dashboard
    checkbox, or MCP parameter that turns it on -- only the Hub-owned environment/config,
    which remote callers cannot set.

    Turning it on without first completing Phase 0's real key/ACL provisioning does not
    weaken anything: `SeshatG1Issuer.__init__` cannot construct without passing
    `provisioning.check_provisioning()`, so every submit() simply refuses instead
    (fail-closed, not reduced-safety)."""
    return seshat_setting("gate", root) in {"on", "1", "true", "yes"}


def seshat_admission_max_age_seconds() -> int:
    """How old a job's own `spec.json` may be when a worker admits it, in seconds.

    `SeshatG1Issuer.DEFAULT_FRESHNESS_SECONDS` is 1800s, which suits an issuer reading a
    just-written receipt but not a submit->dispatch gap: a legitimately queued job waits on
    its dependencies, its slot and the owner's schedule, routinely for hours. Freshness is
    not what binds an admission to its launch here (the launch's `spec_digest` is the sha256
    of those exact `spec.json` bytes, and the dispatch claim is one-shot); it only bounds how
    far in the past the evidence may have been written. A job older than this refuses rather
    than runs, so raising it widens nothing except the window in which a queued job is still
    dispatchable.
    """
    raw = os.environ.get("AIYE_SESHAT_ADMISSION_MAX_AGE_SECONDS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else 86400


def _seshat_issuer(root: Path):
    from seshat_g1.issuer import SeshatG1Issuer
    key_path = Path(os.environ.get("AIYE_SESHAT_KEY_PATH") or (root / "seshat_g1.key"))
    ledger_dir = Path(os.environ.get("AIYE_SESHAT_LEDGER_DIR") or (root / "seshat_g1_ledger"))
    return SeshatG1Issuer(jobs_root=root / "jobs", key_path=key_path, ledger_dir=ledger_dir,
                          allow_jobs_root_write_principals=(), relaxed=_seshat_relaxed_mode(root))


_SESHAT_CLIENT_FACTORY = None  # Test-only injection; never configured from a caller or environment.


def _seshat_service_mode(root: Path | None = None) -> bool:
    return seshat_setting("mode", root) not in {"inprocess", "relaxed"}


def _seshat_relaxed_mode(root: Path | None = None) -> bool:
    return seshat_setting("mode", root) == "relaxed"


def _seshat_relaxed_error(root: Path, jid: str, exc: BaseException) -> None:
    event(root, "SESHAT_RELAXED_ERROR", jid, message=str(exc)[:240])


def _seshat_client(root: Path):
    from seshat_g1 import codes
    from seshat_g1.errors import SeshatIssuerBlocked

    if _SESHAT_CLIENT_FACTORY is not None:
        return _SESHAT_CLIENT_FACTORY(root)
    try:
        from seshat_g1.service.client import SeshatIssuerClient
        from seshat_g1.service.transport_pipe import pipe_connector, validate_sid
        sid = os.environ.get("AIYE_SESHAT_SERVICE_SID")
        pipe_name = os.environ.get("AIYE_SESHAT_ISSUER_PIPE")
        if sid is None or pipe_name is None:
            install_root = Path(os.environ.get("AIYE_SESHAT_INSTALL_ROOT") or r"C:\ProgramData\AIYE-seshat-g1")
            receipt_path = install_root / "receipt.json"
            receipt = (json.loads(receipt_path.read_text(encoding="utf-8"))
                       if sid is None or receipt_path.exists() else {})
            if not isinstance(receipt, dict):
                raise ValueError("invalid issuer install receipt")
            if sid is None:
                sid = receipt["service_sid"]
            if pipe_name is None:
                pipe_name = receipt.get("pipe_name", "aiye-seshat-g1")
        sid = validate_sid(sid, allow_broad=False)
        if not isinstance(pipe_name, str) or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", pipe_name) is None:
            raise ValueError("invalid issuer pipe name")
        return SeshatIssuerClient(pipe_connector(
            pipe_name, expected_server_sid=sid, connect_timeout=3.0, io_timeout=10.0), timeout=13.0)
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        raise SeshatIssuerBlocked(codes.BLOCKED_ISSUER_UNAVAILABLE,
                                  f"issuer service transport unavailable: {type(exc).__name__}: {exc}") from exc


def seshat_request_digest(clean: dict[str, Any], jid: str, prompt_sha256: str) -> str:
    """The stable identity of one paid request: prompt, final route, ticket and job id.

    Recorded in `spec.json` as `seshat_request_digest` so a later process -- the worker that
    dispatches the job, a supervisor that restarted in between -- can find this job's signed
    launch certificate and its dispatch claim in the ledger without trusting anything the
    worker itself could have written.
    """
    return hashlib.sha256("|".join([
        prompt_sha256, clean["agent"], clean.get("model") or "", str(clean.get("ticket") or ""), jid,
    ]).encode()).hexdigest()


def seshat_permitted_spend_usd(root: Path, agent: str) -> float:
    """The real remaining per-job spend ceiling for `agent`, from the owner's own
    `spend_caps.json` (spendcap.py) -- `cap_usd` minus what has already been spent since the
    cap was set, never negative. `0.0` when the owner has not set a cap for this agent at all,
    which is the same "nothing to cap against" state `seshat_prepaid_authorize` has always
    passed; a grant's own `max_spend_usd` is the thing that actually bounds spend once a prepaid
    grant exists (see `seshat_g1/grants.py`), so this is a ceiling for the *request*, not a
    guarantee of what a grant will allow.
    """
    rec = spendcap.status(root).get(agent)
    if not rec:
        return 0.0
    return max(0.0, float(rec.get("cap_usd") or 0) - float(rec.get("spent_usd") or 0))


def seshat_prepaid_authorize(root: Path, raw: dict[str, Any], clean: dict[str, Any], jid: str) -> None:
    """Hub-internal pre-enqueue authorization point. A no-op unless `seshat_prepaid_gate_enabled()`.

    Never a parameter any caller can set: `raw`/`clean` only exist inside `submit()`, after
    `validate()` has already finished resolving agent/model/the owner's pin, and
    `mcp_server.py`'s `executor_submit` builds its own fixed spec dict with no
    authorizer/hook field a remote caller could populate.

    Called once `spec.json` is on disk -- the launch certificate's `spec_digest` is the sha256
    of those exact bytes, which is what `issue_admission` later re-reads and re-hashes
    independently, so the two can only agree if the job really is the one that was authorized
    -- but BEFORE `published.json`, the marker `schedule()` and `recover_state()` both require
    before a job may ever run. A block therefore raises a plain `ValueError` (the same shape as
    every other submit() precondition failure, e.g. `BLOCKED_BY_OWNER`); `submit()`'s own
    handler removes the unpublished folder, and `recover_state()` discards any unpublished
    folder a crash leaves behind. Nothing is queued, nothing is dispatched, nothing is charged.

    `original_provider`/`original_model` are the caller's own, unrerouted request (`raw`) --
    never the already pin/route-resolved decision (`clean`) compared against itself -- so a
    provider switch the owner's pin performs behind the scenes is visible to the issuer as a
    switch (docs/SESHAT_ISSUER_REVIEW_AND_PLAN.md, 2026-10-20 addendum). When the caller left
    the agent/model unconstrained (agent="auto" / no model), there is no named authorization
    to defend, so the original collapses to whatever was finally decided.
    """
    if not seshat_prepaid_gate_enabled(root):
        return
    from seshat_g1.errors import SeshatIssuerBlocked
    from seshat_g1.prepaid_routing import PrepaidRouteRequest

    raw_agent = str(raw.get("agent") or "").lower()
    original_provider = clean["agent"] if (not raw_agent or raw_agent == AUTO) else raw_agent
    raw_model = str(raw.get("model") or "")
    original_model = raw_model or clean.get("model")
    request = PrepaidRouteRequest(
        request_digest=clean["seshat_request_digest"], provider=clean["agent"],
        model=clean.get("model") or "", tier=clean.get("model_tier") or "",
        permitted_spend_usd=seshat_permitted_spend_usd(root, clean["agent"]),
        permitted_seconds=int(clean["max_seconds"]),
        permitted_source=str(clean.get("client") or ""),
        original_provider=original_provider, original_model=original_model,
        ticket=clean.get("ticket"),
    )
    try:
        authorization = {"ticket": clean.get("ticket"), "owner_approved": clean.get("owner_approved"),
                         "pin": clean.get("routing")}
        executor_hash = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
        if _seshat_service_mode(root):
            _seshat_client(root).authorize_launch(
                host_job_id=jid, hub_instance_id=str(root), authorization=authorization,
                python_executor_hash=executor_hash, route_request={
                    "request_digest": request.request_digest, "provider": request.provider,
                    "model": request.model, "tier": request.tier,
                    "permitted_spend_usd": request.permitted_spend_usd,
                    "permitted_seconds": request.permitted_seconds,
                    "permitted_source": request.permitted_source,
                    "original_provider": request.original_provider,
                    "original_model": request.original_model, "ticket": request.ticket})
        else:
            spec_digest = hashlib.sha256((job_dir(root, jid) / "spec.json").read_bytes()).hexdigest()
            issuer = _seshat_issuer(root)
            issuer.issue_launch(
                host_job_id=jid, hub_instance_id=str(root), spec_digest=spec_digest,
                authorization=authorization, python_executor_hash=executor_hash,
                route_request=request)
    except SeshatIssuerBlocked as exc:
        if _seshat_relaxed_mode(root):
            _seshat_relaxed_error(root, jid, exc)
            return
        raise ValueError(f"BLOCKED_PREPAID_AUTHORIZATION: {exc.code}: {exc.reason}") from exc
    except Exception as exc:
        if _seshat_relaxed_mode(root):
            _seshat_relaxed_error(root, jid, exc)
            return
        raise


def seshat_admit_and_claim_dispatch(root: Path, jid: str, spec: dict[str, Any]) -> None:
    """Admit this job against its own signed launch, then claim its single paid dispatch.

    A no-op unless the gate is on. Called from `execute()` immediately before the provider
    subprocess starts (plan Part 2 §2.3), which is the last moment at which refusing still
    costs nothing. Two independent things happen here:

    * `issue_admission` re-reads `spec.json` off disk itself and refuses unless the launch
      certificate signed those exact bytes and the agent/model actually recorded there is the
      one that was authorized. A job whose route changed after authorization -- the owner
      blocked its provider and `reroute_blocked()` rewrote `spec.json` -- no longer matches
      its signed launch and is refused here rather than silently charged to a provider nobody
      authorized.
    * `claim_paid_dispatch` writes a one-shot durable claim. A second attempt to dispatch the
      same request raises `BLOCKED_AMBIGUOUS_DISPATCH` even after a cold restart, because the
      claim is a file, not a lock.

    Raises `SeshatIssuerBlocked`, which `execute()`'s own handler turns into a FAILED job whose
    reason names the code. The provider is never started, so a refusal here never spends money.
    """
    if not seshat_prepaid_gate_enabled(root):
        return
    from seshat_g1 import codes as seshat_codes
    from seshat_g1.errors import SeshatIssuerBlocked

    try:
        request_digest = str(spec.get("seshat_request_digest") or "")
        if not request_digest:
            raise SeshatIssuerBlocked(
                seshat_codes.BLOCKED_SOURCE_MISMATCH,
                f"job {jid} carries no signed SESHAT launch certificate (it was enqueued while the "
                "gate was off, or its ledger claim is gone); refusing to dispatch a paid job no "
                "authorization covers")
        if _seshat_service_mode(root):
            _seshat_client(root).admit_and_claim(
                job_id=jid, request_digest=request_digest,
                client_ticket_prompt_sha=str(spec.get("prompt_sha256") or ""),
                nonce=hashlib.sha256(f"seshat-g1-admission|{jid}".encode()).hexdigest(),
                source_need=str(spec.get("client") or ""),
                max_age_seconds=seshat_admission_max_age_seconds())
            return
        issuer = _seshat_issuer(root)
        launch = issuer.load_launch(request_digest=request_digest) if request_digest else None
        if launch is None:
            raise SeshatIssuerBlocked(
                seshat_codes.BLOCKED_SOURCE_MISMATCH,
                f"job {jid} carries no signed SESHAT launch certificate (it was enqueued while the "
                "gate was off, or its ledger claim is gone); refusing to dispatch a paid job no "
                "authorization covers")
        issuer.issue_admission(
            launch=launch, job_id=jid,
            client_ticket_prompt_sha=str(spec.get("prompt_sha256") or ""),
            nonce=hashlib.sha256(f"seshat-g1-admission|{jid}".encode()).hexdigest(),
            source_need=str(spec.get("client") or ""),
            max_age_seconds=seshat_admission_max_age_seconds())
        issuer.claim_paid_dispatch(launch=launch)
    except Exception as exc:
        if _seshat_relaxed_mode(root):
            _seshat_relaxed_error(root, jid, exc)
            return
        raise


def seshat_issue_terminal(root: Path, jid: str) -> None:
    """Sign the one terminal certificate for a finished job. A no-op unless the gate is on.

    Fail-soft for the Hub, fail-closed for the certificate (plan Part 2 §2.3): the issuer is
    observational at this stage, so a refusal -- most commonly `BLOCKED_UNKNOWN_USAGE`, because
    the Hub's token regex found nothing in the logs and an unknown spend must never be
    certified as free -- is recorded as an event and changes nothing about the job. It must not
    be allowed to damage a receipt that is already written and correct.

    Called only after `receipt.json` has stopped being rewritten (base receipt, then token
    attribution, then the report path), so the bytes the issuer hashes are the final ones.
    """
    if not seshat_prepaid_gate_enabled(root):
        return
    from seshat_g1.errors import SeshatIssuerBlocked
    try:
        if _seshat_service_mode(root):
            result = _seshat_client(root).issue_terminal(
                job_id=jid, max_age_seconds=seshat_admission_max_age_seconds())
            if result["issued"]:
                event(root, "SESHAT_TERMINAL_CERTIFIED", jid)
            return
        issuer = _seshat_issuer(root)
        admission = issuer.load_admission(job_id=jid)
        if admission is None:
            return          # never admitted: there is no dispatch for a terminal to settle
        issuer.issue_terminal(admission=admission, job_id=jid,
                              max_age_seconds=seshat_admission_max_age_seconds())
        event(root, "SESHAT_TERMINAL_CERTIFIED", jid)
    except SeshatIssuerBlocked as exc:
        if _seshat_relaxed_mode(root):
            _seshat_relaxed_error(root, jid, exc)
            return
        event(root, "SESHAT_TERMINAL_BLOCKED", jid, code=exc.code, reason=str(exc.reason)[:240])
    except Exception as exc:  # noqa: BLE001 - an attestation failure never breaks a finished job
        if _seshat_relaxed_mode(root):
            _seshat_relaxed_error(root, jid, exc)
            return
        event(root, "SESHAT_TERMINAL_FAILED", jid, error_type=type(exc).__name__, error=str(exc)[:240])


def seshat_unreconciled_dispatch(root: Path, jid: str, spec: dict[str, Any]) -> str:
    """Why this job's lineage may not mint another paid attempt, or "" when it may.

    The dispatch claim is written immediately before the provider subprocess starts, and the
    job's own `receipt.json` is what settles it: a receipt says what happened, whatever the
    outcome was. A claim with NO receipt is the one genuinely ambiguous state -- the supervisor
    died somewhere around the paid call and nobody knows whether the provider was charged.
    The issuer's `BLOCKED_AMBIGUOUS_DISPATCH` rule says that is a hard stop, deliberately
    stricter than retrying, until a human reconciles it against the provider's own state
    (docs/SESHAT_ISSUER_REVIEW_AND_PLAN.md, 2026-10-20 issuer-safety correction: certificate
    deduplication alone never proves provider-side exactly-once execution).

    This is the `autorepair()` half of that rule. `execute()` always writes a receipt before it
    reaches `autorepair()`, so an ordinary failure retries exactly as it does today; the case
    this stops is `resume_interrupted()`, which retries a job a supervisor restart left with no
    receipt at all -- precisely the lineage that could double-charge.
    """
    if not seshat_prepaid_gate_enabled(root):
        return ""
    if _seshat_relaxed_mode(root):
        # The claim remains durable evidence, but relaxed mode is explicitly observational:
        # neither an old claim nor a read-back problem may gate a Hub retry.
        return ""
    request_digest = str(spec.get("seshat_request_digest") or "")
    if not request_digest:
        return ""                                        # enqueued before the gate: nothing was claimed
    receipt = json_read_safe(job_dir(root, jid) / "receipt.json")
    if receipt is not None:
        if "BLOCKED_AMBIGUOUS_DISPATCH" in str(receipt.get("reason") or ""):
            # This job refused its OWN dispatch as already claimed. Its receipt says what this
            # attempt did (nothing), not what the earlier, unaccounted-for one did, so the
            # ambiguity is inherited rather than settled: the lineage stops here too.
            return (f"{jid} refused to dispatch because a paid call for the same request was "
                    "already claimed; that earlier call is still unreconciled")
        return ""                                        # the Hub's own terminal evidence settles it
    try:
        claimed = (_seshat_client(root).dispatch_claimed(request_digest=request_digest)["claimed"]
                   if _seshat_service_mode(root) else
                   _seshat_issuer(root).dispatch_claimed(request_digest=request_digest))
        if not claimed:
            return ""
    except Exception as exc:  # noqa: BLE001 - unreadable dispatch state is not permission to spend again
        if _seshat_relaxed_mode(root):
            _seshat_relaxed_error(root, jid, exc)
            return ""
        error_code = getattr(exc, "code", None) or type(exc).__name__
        return (f"the SESHAT dispatch ledger could not be read ({error_code}); refusing to "
                "mint another paid attempt while it is unknown whether one is already in flight")
    return (f"a paid dispatch was durably claimed for {jid} and no receipt settles it: reconcile "
            "the provider's own state (or obtain explicit new owner authorization) before any "
            "further paid attempt in this lineage")


import hub_kanban as kanban


def submit(root: Path, raw: dict[str, Any], internal: bool = False, *,
           external_job_id: str | None = None,
           external_request_sha256: str | None = None,
           external_transport: str = "GITHUB_ISSUE") -> str:
    """Enqueue a task; bridge-only deterministic id is reserved before external ACK.

    Existing CLI/MCP callers retain randomly allocated job IDs. The external ID
    never creates execution rights and an existing folder is never overwritten.
    """
    if external_job_id is not None:
        job_dir(root, external_job_id)  # reject malformed IDs
        if not external_request_sha256 or not re.fullmatch(r"[0-9a-f]{64}", external_request_sha256):
            raise ValueError("external_request_sha256 must be SHA256")
        if internal or os.environ.get("AIYE_EXEC_JOB_ID"):
            raise ValueError("external id is only for top-level bridge transport")
    if not internal and any(raw.get(k) for k in ("loop_key", "loop_source", "loop_review_of")):
        raise ValueError("plan repair lineage fields are hub-internal")
    if (internal and not raw.get("_restart_resume")
            and (raw.get("retry_of") or raw.get("fix_for") or raw.get("_hub_coding_child"))):
        # Owner approval is scoped to one submitted job. A retry, repair,
        # hand-over, or other coding child created by the Hub is a new job and
        # must be re-authorized separately if it is to use a top model.  A
        # supervisor-restart continuation is the same unit of work, not a new
        # child, and is marked explicitly by autorepair so its local authority
        # and tier survive the process restart.
        child_kind = str(raw.get("kind") or "unknown").lower()
        child_mode = str(raw.get("mode") or "audit").lower()
        child_role, _ = resolve_role(raw, child_kind, child_mode)
        if is_coding_work(child_role, child_kind, child_mode, bool(raw.get("edits_source"))):
            raw = {**raw, "owner_approved": None, "_hub_coding_child": True}
    parent = None if internal else os.environ.get("AIYE_EXEC_JOB_ID")
    if parent:
        raw = spawn_context(root, raw, parent)
    elif not raw.get("caller"):
        # the chat is whoever's shell called us; a hub-made job (retry without a recorded caller, evolution cycle) says so instead
        raw = {**raw, "caller": callerinfo.HUB_INTERNAL if internal else callerinfo.capture(label=str(raw.get("chat") or ""))}
    nested = bool(parent) or internal
    if not nested and ticket_gate.required() and not raw.get("order_id") and not raw.get("fix_for"):
        predecessor = str(raw.get("after") or "")
        inherited = json_read_safe(job_dir(root, predecessor) / "spec.json") if predecessor else None
        if not _ticket_for(raw, str(raw.get("prompt") or ""), inherited):
            raise ValueError("TICKET_REQUIRED: " + ticket_gate.HELP)
    import server_dependency_guard
    plan = server_dependency_guard.check(raw, str(raw.get("prompt") or ""))
    if (not nested and not external_job_id and not raw.get("fix_for")
            and (raw.get("order_id") or (raw.get("mode")=="code" and raw.get("agent")==AUTO))):
        import swarm_native
        pending_id = swarm_native.chain_submit(root,raw,sys.modules[__name__])
        if pending_id:
            return pending_id
    clean = validate(raw, root, internal=internal)
    if plan:
        clean["declared_server_plan"] = plan
    if clean.get("mode") == "code" and (clean.get("repo") or clean.get("new_repo")):
        import branch_manager
        requested_by = str(clean.get("branch_requested_by") or clean.get("client") or "hub")
        repository_value = str(clean.get("repo") or clean.get("new_repo"))
        try:
            repository_path = Path(repository_value).resolve()
            transient_runtime_repo = not clean.get("new_repo") and repository_path.is_relative_to(root.resolve())
        except (OSError, RuntimeError, ValueError):
            transient_runtime_repo = False
        try:
            admission = branch_manager.manager().admit_hub_write(
                repository=repository_value,
                requested_by=requested_by,
                exception_id=str(clean.get("branch_exception_id") or ""),
                work_id=str(clean.get("branch_work_id") or ""),
                ticket=str(clean.get("ticket") or ""),
                branch_ref=str(clean.get("ref") or ""),
                paths=list(clean.get("path_scope") or []),
                consume=True,
                new_repository=bool(clean.get("new_repo")) or transient_runtime_repo,
            )
        except branch_manager.BranchManagerError as exc:
            raise ValueError(f"{exc.code}: {exc.detail}") from exc
        clean["branch_policy"] = admission
        admitted_scope = list(admission.get("path_scope") or (admission.get("exception") or {}).get("paths") or [])
        if admitted_scope:
            clean["path_scope"] = admitted_scope
            clean["in_place"] = None
        if admission.get("decision") == "OBSERVE":
            clean.setdefault("advice", []).append({
                "code": "branch_policy_observe", "level": "warn",
                "message": ("Repository is registered but not consolidated under Branch Manager yet; "
                            "this legacy Hub write is audited and remains eligible for later consolidation."),
                "policy": admission.get("policy"),
            })
        if admission.get("decision") == "PATH_SCOPE":
            clean.setdefault("advice", []).append({
                "code": "path_scoped_unmanaged_repository", "level": "info",
                "message": ("Unmanaged repository admitted only in an isolated worktree; changed paths are checked "
                            "before a snapshot and no push or merge is performed."),
                "path_scope": admitted_scope,
            })
    if (not nested and ticket_gate.required() and not clean.get("ticket")
            and not clean.get("order_id") and not clean.get("fix_for")):
        raise ValueError("TICKET_REQUIRED: " + ticket_gate.HELP)
    source_advice = submit_source_guard(root)
    if source_advice:
        clean.setdefault("advice", []).append(source_advice)
    stale_advice = stale_base_guard(clean, raw, internal=internal, nested=nested, root=root)
    if stale_advice:
        clean.setdefault("advice", []).append(stale_advice)
    # SESHAT-only exact-SHA read-only/mutate policy (owner-protected Hub root).
    # Refuse archived refs before any planner/retry can create a job.
    seshat_archive_guard.check_submit(clean, root=root)
    plan_request = raw
    if (kanban.enabled(root) and root.resolve()==DEFAULT_ROOT.resolve()
            and not (root / "auto_plan.json").exists() and not os.environ.get("AIYE_AUTO_PLAN")
            and "auto_plan_if_oversized" not in raw and not external_job_id
            and raw.get("agent") == AUTO and not raw.get("sensitive") and not clean.get("in_place")):
        plan_request = dict(raw, auto_plan_if_oversized=True)
    want_auto_plan = toobig.should_auto_plan(root, plan_request, clean, nested=nested, internal=internal)
    size_mode = toobig.mode(root)
    # Auto-handover to the planner beats a hard refuse when the owner asked for it (advice + plan).
    if (size_mode == "refuse" and not nested and not internal and not want_auto_plan
            and toobig.triggers(clean, max_turns_explicit="max_turns" in raw)):
        event(root, "TOO_BIG_REFUSED", "", ticket=clean.get("ticket"), client=clean.get("client"),
              prompt_chars=len(clean["prompt"]), max_seconds=clean["max_seconds"], max_turns=clean["max_turns"])
        raise ValueError(toobig.REFUSAL)
    if want_auto_plan:
        import plan
        import pipeline
        advice = list(clean.get("advice") or [])
        rec = plan.create_plan(root, toobig.handover_request(clean),
                               lambda r, s: submit(r, s, internal=True), pipeline.GoalRequired)
        event(root, "AUTO_PLAN_HANDOVER", rec["planner_job"], plan_id=rec["plan_id"],
              ticket=clean.get("ticket"), client=clean.get("client"),
              prompt_chars=len(clean["prompt"]), max_seconds=clean["max_seconds"], max_turns=clean["max_turns"])
        raise toobig.AutoPlanHandover(rec, advice)
    gate = dupgate.mode(root)
    if gate != "off" and not dupgate.exempt(clean, internal, nested):
        hit = dupgate.find_duplicate(root, clean, clean["prompt"], json_read_safe)
        if hit and gate == "refuse":
            event(root, "DUPLICATE_REFUSED", "", duplicate_of=hit["job_id"], ticket=clean.get("ticket"), client=clean.get("client"), similarity=hit["similarity"])
            raise ValueError(dupgate.refusal(hit))
        if hit:
            clean.setdefault("advice", []).append({"code": "possible_duplicate", "level": "warn", "message": dupgate.refusal(hit).replace("Nothing was queued. ", "")})
    paused = _treasurer_paused(root, str(clean.get("client") or ""))
    if paused:
        until_txt = str(paused.get("until") or "")[:16].replace("T", " ")
        event(root, "PAUSED_BY_TREASURER", "", client=clean.get("client"), ticket=clean.get("ticket"), until=paused.get("until"))
        raise ValueError(f"PAUSED_BY_TREASURER: {clean.get('client')} is paused by Harpagon (hub treasurer) until {until_txt} UTC - "
                         f"{paused.get('reason', '')}. Owner can lift it now: treasurer.py release {clean.get('client')}.")
    clean["depth"] = int(raw.get("depth") or 0) if nested else 0
    clean["parent"] = raw.get("parent") if nested else None
    clean["chain"] = list(raw.get("chain") or []) if nested else []
    root_init(root)
    jid = external_job_id or ("jx-" + uuid.uuid4().hex[:12])
    if external_job_id:
        clean["external_request_sha256"] = external_request_sha256
        if external_transport not in ("GITHUB_ISSUE", "SWARM"):
            raise ValueError("unknown transport")
        clean["external_transport"] = external_transport
    # Approval is authority for exactly one job, so callers cannot provide or
    # copy its proof marker.  Stamp it only after this submit has minted the job
    # id.  A supervisor-restart continuation is the same unit of work and may
    # retain its approval; ordinary Hub children and nested agent submissions
    # must obtain their own approval through an owner-facing submit.
    if clean.get("owner_approved") and (not nested or raw.get("_restart_resume")):
        clean["owner_approved_by_job"] = jid
    prompt_sha256 = hashlib.sha256(clean["prompt"].encode()).hexdigest()
    if external_job_id and external_transport=="SWARM" and (root/"swarm-live"/jid/"board.json").exists():
        clean["swarm_call"]=dict(phase="bound")
    if seshat_prepaid_gate_enabled(root):
        # Written INTO spec.json, so the worker that dispatches this job later (possibly in
        # another process, after a restart) can find its launch certificate and dispatch claim.
        clean["seshat_request_digest"] = seshat_request_digest(clean, jid, prompt_sha256)
    path = job_dir(root, jid)
    with ecology_preflight._creation_guard(_publication_lock(path)):
        path.mkdir()
        creation = (ecology_preflight.repo_creation(clean["new_repo"], marker=path / "repo-intake.json")
                    if clean.get("new_repo") else contextlib.nullcontext(None))
        try:
            with creation as initialized:
                if initialized:
                    repo, state = initialized
                    clean["repo"], clean["repo_state"] = str(repo), state
                    if state == "created":
                        clean["initial_repo_head"] = (json_read_safe(path / "repo-intake.json", {}) or {}).get("initial_head")
                    registry_name = str(clean.get("new_repo") or Path(str(repo)).name)
                    registry_note = f"created by job {jid} ({clean.get('order_source') or clean.get('client') or '?'})"
                    if project_registry.CONFIGURED_REGISTRY:
                        try:
                            if state == "created":
                                project_registry.register(registry_name, str(repo), note=registry_note)
                            # Existing checkouts may be genuine new_repo replays, but a path
                            # alone is not authority to silently add a preexisting repository.
                            registered = project_registry.checkout_identity(registry_name) or {}
                            canonical = registered.get("path")
                            if (not registered.get("confirmed", True) or not canonical
                                    or Path(canonical).resolve() != Path(repo).resolve()):
                                raise ValueError("PROJECT_REGISTRY_NOT_CONFIRMED: reconcile the retained intake checkout through the canonical registry")
                        except OSError as exc:
                            raise ValueError("PROJECT_REGISTRY_UNAVAILABLE: checkout kept; no job was queued") from exc
                        except ValueError as exc:
                            raise ValueError(f"{exc}. Checkout kept; no job was queued.") from exc
                    elif state == "created":
                        with contextlib.suppress(Exception):   # legacy tracked seed; do not require test/scratch registration
                            project_registry.register(registry_name, str(repo), note=registry_note)
                preflight = ecology_preflight.run_preflight(clean, root=root, phase="submit")
                # A new repository has no commit to pin during validate(); pin its initial
                # commit now, before publishing the queued job.  Existing repositories were
                # already pinned above, so this is a no-op for them.
                _pin_observed_ref(clean, preflight, "hub_submit_observation")
                ecology_preflight.assert_runnable(preflight)
                clean["ecology_preflight"] = preflight
                # Freeze a moving branch at the commit that passed intake. Execution may
                # happen much later, after HEAD advances, and must use this verified commit.
                if clean.get("repo") and clean.get("ref") != "@after" and not clean.get("ref_sha"):
                    clean["ref_sha"] = ((preflight.get("sources") or {}).get("git") or {}).get(
                        "ref_resolved_sha")
                prompt = clean.pop("prompt")
                (path / "prompt.txt").write_text(prompt, encoding="utf-8")
                clean.update({"schema": "AIYE_LOCAL_EXEC_TASK_v0.1", "publication_protocol": 1, "job_id": jid,
                              "created_at": utc(), "prompt_sha256": prompt_sha256})
                json_write(path / "spec.json", clean)
                # Pre-enqueue authorization seam (docs/SESHAT_ISSUER_REVIEW_AND_PLAN.md Part 2):
                # a no-op unless AIYE_SESHAT_PREPAID_GATE is explicitly turned on. spec.json
                # exists so the launch certificate can sign its exact bytes, but published.json
                # does not, so a block here leaves a job that can never be scheduled, and the
                # handler below removes its folder.
                seshat_prepaid_authorize(root, raw, clean, jid)
                json_write(path / "ecology_preflight.json", clean["ecology_preflight"])
                event(root, "AGENTS-SPAWN" if parent else "ENQUEUED", jid, agent=clean["agent"], client=clean["client"],
                      parent=clean["parent"], depth=clean["depth"],
                      ecology_verdict=clean["ecology_preflight"].get("verdict"))
                if clean.get("surplus"):
                    event(root, "SURPLUS_PROMOTED", jid, **clean["surplus"])
                if clean.get("owner_approved_by_job") == jid:
                    event(root, "MODEL_GUARD_OWNER_APPROVED", jid, reason=clean["owner_approved"], role=clean["role"], model=clean["model"])
                json_write(path / "status.json", {"job_id": jid, "state": "QUEUED",
                                                  "updated_at": utc(), "agent": clean["agent"], "mode": clean["mode"],
                                                  "host": clean.get("host") or "local"})
                # This is the last durable write. Neither schedule nor recovery may
                # treat the job as queued until publication is complete.
                json_write(path / "published.json", {"job_id": jid})
                kanban.observe(root,jid,sys.modules.get(__name__))
                (path / "repo-intake.json").unlink(missing_ok=True)
            return jid
        except BaseException:
            # A new repository may already be visible at its final path. Keep
            # its intake and job evidence so recovery can account for it.
            if path.exists() and not clean.get("new_repo"):
                shutil.rmtree(path)
            raise
    return jid



def defer_queued_job(root: Path, jid: str, route_hint: str = "deferred") -> dict[str, Any]:
    """Atomically take a not-started ChatGPT job out of scheduling and turn it into a delivered order."""
    folder = job_dir(root, jid)
    state = job_status(root, jid)
    if state.get("state") != "QUEUED" or state.get("started_at"):
        raise ValueError("web-order defer requires a QUEUED job that has not started")
    spec = json_read(folder / "spec.json")
    if str(spec.get("client") or "").upper() != "CHATGPT":
        raise ValueError("web-order defer requires caller CHATGPT")
    spec["prompt"] = (folder / "prompt.txt").read_text(encoding="utf-8")
    rec = web_order.from_job(root, spec, jid, route_hint=route_hint)
    set_status(root, jid, "CANCELLED", reason="DEFER_TO_CALLER")
    spec.pop("prompt", None)
    spec["deferred_order_id"] = rec["order_id"]
    json_write(folder / "spec.json", spec)
    json_write(folder / "web-order.json", {"order_id": rec["order_id"], "status": rec["status"]})
    event(root, "DEFER_TO_CALLER", jid, order_id=rec["order_id"], ticket=rec["ticket"])
    return rec


def maybe_defer(root: Path, jid: str, defer_ok: bool = False,
                prefer_queue: bool = False) -> dict[str, Any] | None:
    folder = job_dir(root, jid)
    spec = json_read(folder / "spec.json")
    spec["prompt"] = (folder / "prompt.txt").read_text(encoding="utf-8")
    eligible, reason = web_order.defer_decision(root, spec, defer_ok, prefer_queue,
                                                exclude_job_id=jid)
    if prefer_queue:
        event(root, "DEFER_REFUSED_BY_CALLER", jid, ticket=spec.get("ticket"))
    if not eligible:
        return None
    rec = defer_queued_job(root, jid)
    return {"decision": "DEFER_TO_CALLER", "order_id": rec["order_id"],
            "brief": web_order.brief(rec), "reason": reason}


WEB_ORDER_SWEEP_INTERVAL_S = 30.0


def sweep_web_orders_if_due(root: Path, requeue, last_sweep: float,
                            now: float | None = None) -> float:
    """Run the order-store scan at most once per interval; return the updated clock."""
    current = time.monotonic() if now is None else now
    if current - last_sweep < WEB_ORDER_SWEEP_INTERVAL_S:
        return last_sweep
    web_order.sweep_expired(root, requeue)
    return current


def tool_path(agent: str) -> str:
    names = {"claude": ["claude.exe", "claude"],
             "cursor": ["cursor-agent.cmd", "cursor-agent"],
             "codex": ["codex.cmd", "codex"],
             "codex2": ["codex.cmd", "codex"],
             "opencode": ["opencode.cmd", "opencode"],
             "openrouter": ["opencode.cmd", "opencode"],
             "tyumgu": ["opencode.cmd", "opencode"],
             "anthropic": ["opencode.cmd", "opencode"],
             "kimi": ["kimi.cmd", "kimi"],
             "gemini": ["gemini.cmd", "gemini"],
             "mai": ["opencode.cmd", "opencode"],
             "gemini_web": ["python.exe", "python"], "deepseek_web": ["python.exe", "python"], "qwen_web": ["python.exe", "python"], "zai_web": ["python.exe", "python"],      # never launched: direct.py runs it through direct_run.py with sys.executable; this only satisfies the lookup
             "local": ["opencode.cmd", "opencode"],
             "agy": ["agy.exe", "agy"]}[agent]
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    raise RuntimeError("CLI executable unavailable: " + agent)


_SEMVER_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)")


def _semantic_version(text: str) -> tuple[int, int, int] | None:
    """Return the first three-part numeric version from a CLI banner."""
    match = _SEMVER_RE.search(text)
    return tuple(int(part) for part in match.groups()) if match else None


def assert_cli_model_compatible(agent: str, model: str, cli: str) -> None:
    """Fail before provider dispatch when a catalogued model needs a newer CLI.

    Only catalogued model ids are gated.  This keeps unknown ids and provider
    aliases under their existing provider-side validation while making known
    host/model incompatibilities deterministic and token-free.
    """
    required_text = ((json_read(MODEL_TIERS).get("cli_min_versions") or {}).get(agent) or {}).get(model)
    if not required_text:
        return
    required = _semantic_version(str(required_text))
    if required is None:
        raise RuntimeError(
            f"CLI_MODEL_CATALOG_INVALID: {agent} model {model} has invalid min_cli_version {required_text!r}"
        )
    try:
        result = subprocess.run(
            [cli, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, check=False, shell=False, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"CLI_VERSION_PREFLIGHT_FAILED: cannot read {agent} CLI version for model {model}: "
            f"{type(exc).__name__}: {str(exc)[:160]}"
        ) from exc
    banner = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    installed = _semantic_version(banner)
    if result.returncode != 0 or installed is None:
        detail = banner[:160] or f"exit {result.returncode}"
        raise RuntimeError(
            f"CLI_VERSION_PREFLIGHT_FAILED: cannot parse {agent} CLI version for model {model}: {detail}"
        )
    if installed < required:
        installed_text = ".".join(map(str, installed))
        raise RuntimeError(
            f"CLI_MODEL_INCOMPATIBLE: {agent} model {model} requires CLI >= {required_text}; "
            f"installed {installed_text}. Upgrade the host CLI or choose a supported model"
        )


# Codex's sandbox keeps every `.git` path read-only BY DESIGN (verified live 2026-10-13: even with the worktree's git directories added as
# writable roots, `git commit` fails with "Permission denied ... index.lock"). That is why Codex jobs always ended as hub snapshots, and why
# a task that said "first make a git commit" made Codex 2 stop after 5 minutes. The hub commits for it; the agent must simply carry on.
CODEX_NO_GIT_NOTE = (
    "[HUB NOTE for this job]\n"
    "Your sandbox cannot write Git metadata, so `git add` / `git commit` / `git push` will fail: DO NOT try them and do NOT stop because of it. "
    "Leave your work as files in the working tree; the hub commits a snapshot after you finish (that satisfies any instruction in the task that "
    "asks you to commit). Read and edit files normally and continue with the rest of the task.\n"
    "---\n\n")

LEASE_GIT_NOTE = (
    "[BRANCH MANAGER LEASE]\n"
    "This workspace is the single leased work/<WORK_ID> branch for the task. Use ordinary Git yourself: "
    "git add, git commit, git fetch, git pull and git push. Push only the current leased branch; the worktree-local "
    "guard rejects other refs, non-fast-forward updates and deletion. No lease password is required.\n"
    "---\n\n")


def branch_lease(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    policy = (spec or {}).get("branch_policy")
    if isinstance(policy, dict) and policy.get("decision") == "LEASE" and isinstance(policy.get("lease"), dict):
        return policy["lease"]
    return None

CURSOR_HEADLESS_NOTE = (
    "[HUB NOTE for Cursor code jobs]\n"
    "Cursor is headless. Run one shell command per tool call: do not join commands with `&&`, `;`, pipes, or command substitution. "
    "The Hub pre-authorizes only a small set of exact read-only orientation commands; other commands still go through Cursor's normal safety review. "
    "If a call is rejected, treat it as a tool error and continue with a separate permitted command or the built-in read/search tools. "
    "Never bypass a permission check.\n"
    "---\n\n")

# cursor-agent self-updates mid-job and its updater (node -> cmd /c *.pending.replace.cmd looping `tasklist | find`) opens
# ~100 visible console windows in minutes (2026-10-22 21:26-21:32). Updates are allowed only while the owner sleeps.
CURSOR_UPDATE_WINDOW = (5, 8)   # local hours: [05:00, 08:00)


def cursor_update_allowed(now: datetime | None = None) -> bool:
    hour = (now or datetime.now()).hour
    return CURSOR_UPDATE_WINDOW[0] <= hour < CURSOR_UPDATE_WINDOW[1]


def _effort_args(agent: str, spec: dict[str, Any] | None, prompt_file: Path) -> list[str]:
    """Extra CLI args for the requested reasoning effort; the plan (requested/applied/reason) is kept next to the prompt for the receipt."""
    plan = completion_contract.effort_plan(agent, (spec or {}).get("effort"))
    if plan["requested"]:
        with contextlib.suppress(OSError):
            json_write(prompt_file.parent / "effort.json", {k: plan[k] for k in ("requested", "applied", "reason")})
    return plan["argv"]


def _attached_tools(spec: dict[str, Any] | None) -> list[str]:
    """Job tools execute() attached (launch spec 'job_tools'); an old/direct spec with drive_tools=true means drive."""
    spec = spec or {}
    if spec.get("job_tools") is not None:
        return list(spec["job_tools"])
    return ["drive"] if spec.get("drive_tools") else []


def _runner_info(argv: list[str], host: str, spec: dict[str, Any], launch_spec: dict[str, Any], prompt_path: Path) -> dict[str, Any]:
    """Which runner this job really uses, recorded BEFORE it starts. `direct_blocked_by` names what turned a job that the SUBMITTED spec
    would run direct into an agent-CLI run: tools the hub attached at launch (a Drive/`gdrive:` mention in the prompt attaches Drive)."""
    kind = "direct_run" if len(argv) > 1 and Path(argv[1]).name == "direct_run.py" else "cli"
    info: dict[str, Any] = {"kind": kind}
    if kind == "cli" and host == "local" and spec.get("agent") in direct.DIRECT_AGENTS:
        with contextlib.suppress(Exception):
            n = len(prompt_path.read_text(encoding="utf-8"))
            if direct.eligible(spec["agent"], str(spec.get("mode") or "audit"), spec, n) and not direct.eligible(spec["agent"], str(spec.get("mode") or "audit"), launch_spec, n):
                info["direct_blocked_by"] = [k for k in ("drive_tools", "job_tools", "tools") if launch_spec.get(k) and not spec.get(k)]
                info["hint"] = "pass drive_tools=false (or tools=[]) if the prompt only quotes Drive ids as data and the model needs no tools"
    return info


def agent_args(agent: str, mode: str, max_turns: int,
               workspace: Path, prompt_file: Path, model: str,
               spec: dict[str, Any] | None = None) -> tuple[list[str], bytes | None]:
    result = _agent_args(agent, mode, max_turns, workspace, prompt_file, model, spec)
    requested = (spec or {}).get("effort")
    if requested and not (prompt_file.parent / "effort.json").exists():
        # a path that never reaches a CLI with an effort switch (direct API answer, hub mini-agent, organ, hunt)
        with contextlib.suppress(OSError):
            json_write(prompt_file.parent / "effort.json", {"requested": requested, "applied": None,
                                                            "reason": f"this run path ({agent}) has no reasoning-effort switch"})
    return result


def _agent_args(agent: str, mode: str, max_turns: int,
                workspace: Path, prompt_file: Path, model: str,
                spec: dict[str, Any] | None = None) -> tuple[list[str], bytes | None]:
    prompt_text = prompt_file.read_text(encoding="utf-8")
    if indago_job.eligible(spec):
        return indago_job.hunt_argv(spec or {}, prompt_file), None
    if (spec or {}).get("host", "local") == "local" and direct.eligible(agent, mode, spec, len(prompt_text)):
        # answer-only task: the model API alone, no agent CLI, no tool schemas, no handoff (see direct.py): ~0.3k tokens instead of 8-11k
        return direct.argv(agent, model), prompt_text.encode("utf-8")
    if (agent == "mai" and mode == "code" and os.environ.get("AIYE_MAI_MINIAGENT", "on") != "off"
            and mai_agent.eligible(spec, prompt_text)):
        # SMALL well-specified code unit (routing_rules.json: mai_miniagent): compact tool loop,
        # SecretRef resolved inside mai_agent.py, never opencode, never ecology/policy handoff.
        return mai_agent.argv(model, workspace, spec), prompt_text.encode("utf-8")
    if agent == "mai" and (spec or {}).get("sensitive"):
        raise ValueError("MAI_NOT_FOR_SENSITIVE: mai is an external university server")
    # everything else on MAI runs the opencode agent below (owner 2026-12-20; provider block in agent_env)
    cli = tool_path(agent)
    if (agent == "tyumgu" and mode == "code" and os.environ.get("AIYE_TYUMGU_MINIAGENT", "on") != "off"
            and tyumgu_agent.eligible(spec, prompt_text)):
        # a SMALL, well-specified code unit (routing_rules.json: tyumgu_miniagent): the hub's own compact tool loop,
        # no opencode CLI, no ecology/policy handoff (see tyumgu_agent.py and direct.py's same bypass for audit jobs).
        # AIYE_TYUMGU_MINIAGENT=off or a bigger/less-specified unit keeps using the opencode CLI below.
        return tyumgu_agent.argv(model, workspace, spec), prompt_text.encode("utf-8")
    body = ecology_cold_entry.build_task_body(prompt_text, spec)
    if agent == "claude":
        # A delegated worker must not inherit the owner's personal MCP servers (Plaud, Linear, Drive...):
        # each is a start-up dependency that can hang the job, and a connector the task never asked for.
        # METAXY structured semantic jobs require a single JSON answer.
        # Claude's Plan Mode cannot finish with that answer: it insists on
        # AskUserQuestion/ExitPlanMode instead. Use the read-only dontAsk
        # permission mode for METAXY audit+structured ONLY, retaining the
        # restricted tool allowlist below. Other projects keep their mode.
        semantic_json = (mode == "audit" and (spec or {}).get("client") == "METAXY"
                         and (spec or {}).get("kind") == "structured")
        permission_mode = ("dontAsk" if semantic_json else
                           "plan" if mode == "audit" else "acceptEdits")
        args = [cli, "-p", "--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns),
                "--permission-mode", permission_mode,
                "--no-session-persistence",
                # only the hub's job tools (job_tools.json), never the owner's own servers
                *job_tools.claude_args(prompt_file.parent, _attached_tools(spec), mode)]
        granted = list((spec or {}).get("allow_commands") or [])
        # Exact task-mandated, pre-existing repo preflights are role policy,
        # not owner prefix grants.  No wildcard means arguments/suffixes remain
        # subject to the normal permission layer.
        for command in (spec or {}).get("task_preflight_commands") or []:
            args += ["--allowedTools", "Bash(" + command.replace(chr(92), "/") + ")"]
        if mode == "code" and command_grants.safe_shell_enabled():
            # AIYE_SAFE_SHELL (default on): a code-mode job in its own isolated worktree may commit and test
            # without an owner grant (HUB-SAFE-SHELL-001); mode == "code" keeps this out of audit jobs entirely.
            for prefix in (spec or {}).get("safe_shell_prefixes") or []:
                if prefix not in granted:
                    granted.append(prefix)
        if mode == "audit":
            args += ["--tools", "Read,Glob,Grep" + (",Bash" if granted else "")]
        for prefix in granted:                  # owner-granted or safe-shell-default prefixes only; anything else stays unapprovable and blocked
            args += ["--allowedTools", "Bash(" + prefix.replace(chr(92), "/") + ":*)"]      # verified live: a rule with backslashes never matches, the forward-slash one does
        args += _effort_args(agent, spec, prompt_file)
        if model:
            args += ["--model", model]
        return args, body.encode("utf-8")
    if agent in ("codex", "codex2"):
        if mode == "code":
            body = (LEASE_GIT_NOTE if branch_lease(spec) else CODEX_NO_GIT_NOTE) + body
        args = [cli, "exec", "-C", str(workspace),
                "--sandbox", "read-only" if mode == "audit" else "workspace-write", "-"]
        if not (workspace / ".git").exists():
            # a job without a repository runs in an isolated empty workspace the executor just created: codex refuses an
            # untrusted non-Git directory unless told (2026-10-12: every repo-less codex job failed in 1 s)
            args[-1:-1] = ["--skip-git-repo-check"]
        if agent == "codex" and codex1_home():
            args[2:2] = ["-c", 'windows.sandbox="unelevated"']       # the pinned Business home has no elevated sandbox setup (as the codex2 home)
        shell = windows_shell.canonical_windows_shell()
        if shell and windows_shell.codex_cli_accepts_shell_flag():
            # Only when the Codex CLI itself understands --shell; otherwise the shell is routed
            # through the environment (codex_child_shell_env). Inserted before the trailing "-" prompt arg.
            args[-1:-1] = ["--shell", shell]
        args[2:2] = _effort_args(agent, spec, prompt_file)
        # the hub's job tools; servers of that CODEX_HOME's own config.toml are switched off (job_tools.py)
        args[2:2] = job_tools.codex_args(_attached_tools(spec), mode,
                                         CODEX2_HOME if agent == "codex2" else codex1_home())
        if model:
            args[2:2] = ["-m", model]
        if (agent == "codex" and mode == "audit" and (spec or {}).get("ticket") in
                ("ART-MODE-04", "PROJECTD-LIFECYCLE-BATCH") and not _attached_tools(spec)):
            args[2:2] = ["-c", "features.shell_tool=false"]
        return args, body.encode("utf-8")
    if agent == "cursor" and mode == "code":
        body = CURSOR_HEADLESS_NOTE + body
    # Batch .cmd scripts get only constant user-independent arguments,
    # never untrusted prompt body on a Windows shell command line.
    handoff = workspace / "AIYE_EXECUTOR_TASK.md"
    handoff.write_text(body, encoding="utf-8")
    instruction = "Read AIYE_EXECUTOR_TASK.md in this workspace and execute its bounded instructions."
    if agent == "cursor":
        # --trust only trusts the isolated workspace this executor just created; it is not a permission bypass.
        # cursor --mode accepts only plan|ask: plan prints nothing, ask is the read-only answering
        # mode; code mode omits --mode to get the default editing agent.
        # Code mode adds --auto-review: Cursor's server-side classifier runs commands it judges safe
        # (tests, git status/diff/commit in this worktree) and refuses the rest. Without it headless
        # code jobs write files but can never run tests or commit. It is not --force/--yolo.
        args = [cli, "--print", "--trust", *(["--mode", "ask"] if mode == "audit" else ["--auto-review"]),
                "--output-format", "text", "--workspace", str(workspace), instruction]
        if not cursor_update_allowed():
            args.insert(1, "--disable-auto-update")
        if job_tools.mcp_only(_attached_tools(spec)):          # <workspace>/.cursor/mcp.json is written (and restored) by execute()
            args.insert(1, "--approve-mcps")
        if model:
            args += ["--model", model]
        return args, None
    if agent == "gemini":
        # Gemini CLI (`gemini -p`, AI Studio FREE key, owner 2026-12-08) through gemini_run.py: it picks GEMINI_API_KEY, repeats the request on
        # GEMINI_API_KEY_2 after a quota/auth refusal, reads the exact token stats of `--output-format json` into <root>/direct_usage.jsonl (one row per
        # key, so the panel shows usage per key) and keeps <root>/gemini_status.json for the dashboard health line. Only the constant instruction goes
        # on the command line; the task body stays in the handoff file. audit = approval mode `plan` (the CLI's read-only mode: the explicit read-only marker
        # every audit command carries), code = auto_edit (edits run, shell commands are not auto-approved). No yolo, no paid fallback.
        args = [sys.executable, str(Path(__file__).resolve().with_name("gemini_run.py")), "--root", str(prompt_file.parent.parent.parent),
                "--job", prompt_file.parent.name, "--mode", mode, "--approval-mode", gemini_run.default_approval(mode),
                "--instruction", instruction, "--cli", cli]
        if model:
            args += ["--model", model]
        return args, None
    if agent == "agy":
        # Antigravity CLI (`agy --print`, OAuth through ~/.gemini/oauth_creds.json, owner 2026-12-19) through agy_run.py: Hydrogen Low/Medium
        # only (anything else burns the subscription in a day); writes one direct_usage.jsonl row (agent=agy) and keeps <root>/agy_status.json
        # for the dashboard health line. audit = `--mode plan` (the CLI's read-only mode), code = `--mode auto` (edits and shell run in the job's worktree; accept-edits denied shell headless, fixed 2026-12-24).
        # No yolo, no paid fallback.
        args = [sys.executable, str(Path(__file__).resolve().with_name("agy_run.py")), "--root", str(prompt_file.parent.parent.parent),
                "--job", prompt_file.parent.name, "--mode", mode, "--instruction", instruction,
                "--workspace", str(workspace), "--cli", cli]
        if model:
            args += ["--model", model]
        return args, None
    if agent == "kimi":
        # Kimi Code CLI (`kimi -p`, subscription Kimi Pro, owner 2026-11-07). Non-interactive: the prompt is an ARGUMENT (no stdin), so only the constant
        # instruction goes on the command line and the task body stays in the handoff file. --plan/--yolo/--auto cannot be combined with -p: the
        # config's default_permission_mode (Ask When Needed) applies; routine edits and commands run, which is what a job in its own worktree needs.
        # Read-only intent for audit jobs rests on the hub's isolated worktree + the preamble, as for any agent without a read-only switch.
        args = [cli, "-p", instruction, "--output-format", "text"]
        if mode == "audit":
            # audit = read-only: a profile that removes every write/shell/sub-agent tool (verified live 2026-11-07: with it Kimi answers CANNOT to "create a file").
            # It lives in the job folder, never in the workspace, so a repository under audit stays clean.
            profile = prompt_file.parent / "kimi-readonly.md"
            profile.write_text("---\nname: aiye-readonly\ndescription: Read-only auditor for hub audit jobs\n"
                               "disallowedTools: Write, Edit, StrReplace, WriteFile, Shell, Bash, Task, Agent, Subagent\n---\n"
                               "You are a read-only auditor. Never modify, create or delete files and never run commands that change anything. "
                               "Read, search and report only.\n", encoding="utf-8")
            args += ["--agent-file", str(profile)]
        if model:
            args += ["-m", model]
        return args, None
    # The message must precede --file: --file is an array option and swallows trailing words.
    # Read-only work runs the hub's own agent (OPENCODE_REVIEW_AGENT, defined in agent_env), never opencode's `plan`: `plan` drafts a plan
    # and stops for confirmation nobody can give, so 3 of 4 opencode reviews ended with an intent and no verdict (2026-10-13, issue #24).
    args = [cli, "run", instruction, "--agent", (OPENCODE_REVIEW_AGENT if (spec or {}).get("repo") else OPENCODE_READ_AGENT) if mode == "audit" else (OPENCODE_SLIM_CODE_AGENT if agent == "tyumgu" else "build"),
            "--dir", str(workspace), "--file", str(handoff)]
    if model:
        args += ["--model", model]
    return args, None

OPENCODE_REVIEW_AGENT = "aiye_review"
OPENCODE_SLIM_CODE_AGENT = "aiye_code_slim"
OPENCODE_READ_AGENT = "aiye_read"            # read-only work WITHOUT a repository: no bash tool (it is the heaviest tool schema and has nothing to run git on)
# opencode lists EVERY skill of ~/.claude/skills (and a todo tool) in each request: measured 2026-10-14 with a fake server, the same trivial task cost
# ~26k tokens on the stock `build` agent and ~21k on our review agent, ~4.8-5.7k once `skill` and the todo tools are denied. A 32k window (TyumGU Qwen) is
# unusable otherwise, and every other opencode model pays for the waste in time and money.
OPENCODE_NO_NOISE = {"skill": "deny", "todowrite": "deny", "todoread": "deny"}
OPENCODE_READ_AGENT_CFG = {
    "mode": "primary",
    "description": "AIYE hub read-only analyst without a repository: reads, searches, never edits, never runs commands, never stops to ask",
    "prompt": ("You run headless inside an automated hub: nobody can answer questions or approve a plan. Do the whole task now in this one turn: "
               "read what you need, then give the complete answer. Never stop at a plan, never ask for confirmation. You may not edit files or run commands: you have no shell at all. "
               "You can read and search only inside the working directory. A refusal is a normal result: do not retry the same path, carry on with what you can read, and say in the answer what you could not check."),
    "permission": {"edit": "deny", "webfetch": "deny", "task": "deny", "bash": "deny", **OPENCODE_NO_NOISE},
}
OPENCODE_SLIM_CODE_AGENT_CFG = {
    "mode": "primary",
    "description": "AIYE hub slim code agent for small-window models: read, search, edit, write, bash; no skills, no todo list, no web, no subagents",
    "prompt": ("You run headless inside an automated hub: nobody can answer questions or approve a plan. Do the whole task now in this one turn, "
               "keep tool output small (read only the parts you need), then give a short answer. Never stop at a plan, never ask for confirmation. "
               "Work only inside the working directory; a refusal is a normal result: do not retry the same path or command, carry on and say what you could not do."),
    "permission": {**OPENCODE_NO_NOISE, "webfetch": "deny", "task": "deny"},
}
# Verified live 2026-10-14 (opencode 1.18.34): a full review ending in REVIEW_VERDICT, no file written when asked to write one, code untouched.
# Later rules win over the inherited "* allow"; `task` is denied because a subagent would not carry these limits.
OPENCODE_REVIEW_AGENT_CFG = {
    "mode": "primary",
    "description": "AIYE hub read-only reviewer/analyst: reads and runs read-only git, never edits, never stops to ask",
    "prompt": ("You run headless inside an automated hub: nobody can answer questions or approve a plan. Do the whole task now in this one turn: "
               "read what you need, then give the complete answer. Never stop at a plan, never ask for confirmation. You may not edit files. "
               "You can read and search only inside the working directory; the only shell commands that work are git diff, git log, git show, git status, git ls-files and git rev-parse "
               "(no PowerShell, no cmd). A refusal is a normal result: do not retry the same path or command, carry on with what you can read, and say in the answer what you could not check."),
    "permission": {"edit": "deny", "webfetch": "deny", "task": "deny", **OPENCODE_NO_NOISE,
                   "bash": {"*": "deny", "git diff*": "allow", "git log*": "allow", "git show*": "allow", "git status*": "allow",
                            "git ls-files*": "allow", "git rev-parse*": "allow"}},
}


def resolve_default_base(repo: Path | None, root: Path | None) -> tuple[str, str, str]:
    """Resolve the default base ref for a repository, following the specification:
    
    1. Check for configured default base (<root>/default_ref.json or AIYE_DEFAULT_REF env)
    2. If not configured, use the repository's default branch (origin/HEAD, else master/main if present)
    3. If the repo has a local branch that's newer than origin/<name>, use that local branch
    4. Only after all these steps, use HEAD if nothing else
    
    Returns: (resolved_ref, resolved_sha, source)
    """
    import json

    def _legacy_branch_present(name: str) -> bool:
        for candidate in (name, "origin/" + name):
            try:
                git(repo, "rev-parse", candidate + "^{commit}", timeout=10)
                return True
            except RuntimeError:
                continue
        return False

    def _resolve_configured_ref(configured_ref: object, *, setting: str, source: str) -> tuple[str, str, str]:
        if configured_ref is None or (isinstance(configured_ref, str) and not configured_ref.strip()):
            raise ValueError(
                f"{setting} ref is empty; set a resolvable git ref or remove the setting"
            )
        if not isinstance(configured_ref, str):
            raise ValueError(
                f"{setting} ref must be a string, got {type(configured_ref).__name__}"
            )
        if repo and repo.exists():
            try:
                sha = git(repo, "rev-parse", configured_ref + "^{commit}", timeout=10)
                return configured_ref, sha, source
            except RuntimeError as exc:
                raise ValueError(
                    f"{setting} ref {configured_ref!r} does not resolve in {repo}"
                ) from exc
        raise ValueError(f"{setting} ref {configured_ref!r} cannot be resolved without a repository")
    
    # Step 1: Check for configured default base. A present but empty / non-string /
    # unresolvable setting must fail — never silently fall through to another base.
    # Explicit {"ref": "HEAD"} is allowed and means the shared checkout's HEAD at submit.
    default_ref_path = root / "default_ref.json" if root is not None else None
    if default_ref_path is not None and default_ref_path.exists():
        try:
            config = json.loads(default_ref_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"default_ref.json is invalid and cannot be read: {exc}") from exc
        if not isinstance(config, dict):
            raise ValueError("default_ref.json must be a JSON object with a string 'ref'")
        configured_ref = config.get("ref")
        # Present file with empty / non-string ref always fails, even if repo field differs.
        if configured_ref is None or (isinstance(configured_ref, str) and not configured_ref.strip()):
            raise ValueError(
                "default_ref.json ref is empty; set a resolvable git ref or remove the setting"
            )
        if not isinstance(configured_ref, str):
            raise ValueError(
                f"default_ref.json ref must be a string, got {type(configured_ref).__name__}"
            )
        repo_match = (not config.get("repo") or
                      (repo is not None and Path(config["repo"]).resolve() == repo.resolve()))
        if repo_match:
            return _resolve_configured_ref(
                configured_ref, setting="default_ref.json", source="configured_default"
            )
    
    if "AIYE_DEFAULT_REF" in os.environ:
        env_ref = os.environ.get("AIYE_DEFAULT_REF")
        return _resolve_configured_ref(env_ref, setting="AIYE_DEFAULT_REF", source="env_default")
    
    # Step 2: Use the remote's declared default branch, then the local legacy default.
    if repo and repo.exists():
        # HEAD is the current checkout, not the repository's default branch.
        try:
            origin_head = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", timeout=10).strip()
            if origin_head.startswith("refs/remotes/origin/"):
                branch_name = origin_head.removeprefix("refs/remotes/origin/")
                remote_ref = "origin/" + branch_name
                remote_sha = git(repo, "rev-parse", remote_ref + "^{commit}", timeout=10)
                try:
                    local_sha = git(repo, "rev-parse", branch_name + "^{commit}", timeout=10)
                    if local_sha != remote_sha and git(repo, "merge-base", branch_name, remote_ref, timeout=10) == remote_sha:
                        return branch_name, local_sha, "local_default_branch"
                except RuntimeError:
                    pass
                return remote_ref, remote_sha, "origin_default_branch"
        except RuntimeError:
            pass
        
        # Without origin/HEAD, a single legacy default is fine; both master and main
        # is ambiguous — fail rather than silently prefer master.
        present_legacy = [name for name in ("master", "main") if _legacy_branch_present(name)]
        if len(present_legacy) > 1:
            raise ValueError(
                "origin/HEAD is absent and both 'master' and 'main' exist; "
                "set default_ref.json (or AIYE_DEFAULT_REF) to choose the default base"
            )
        for branch_name in present_legacy or ("master", "main"):
            remote_ref = "origin/" + branch_name
            try:
                remote_sha = git(repo, "rev-parse", remote_ref + "^{commit}", timeout=10)
                try:
                    local_sha = git(repo, "rev-parse", branch_name + "^{commit}", timeout=10)
                    common_sha = git(repo, "merge-base", local_sha, remote_sha, timeout=10)
                    if local_sha == remote_sha or common_sha == local_sha:
                        return remote_ref, remote_sha, "origin_legacy_default_branch"
                    if common_sha == remote_sha:
                        return branch_name, local_sha, "legacy_default_branch"
                except RuntimeError:
                    pass
                return remote_ref, remote_sha, "origin_legacy_default_branch"
            except RuntimeError:
                try:
                    sha = git(repo, "rev-parse", branch_name + "^{commit}", timeout=10)
                    return branch_name, sha, "legacy_default_branch"
                except RuntimeError:
                    continue
    
    # Step 3: Fall back to HEAD if no default branch exists.
    if repo and repo.exists():
        try:
            sha = git(repo, "rev-parse", "HEAD^{commit}", timeout=10)
            return "HEAD", sha, "fallback_head"
        except RuntimeError:
            pass
    
    return "HEAD", "", "no_repo"
def create_default_ref_file(root: Path, repo: Path | None = None) -> None:
    """Create a default_ref.json file in the executor root if it doesn't exist.
    The file should contain the default branch for this repository."""
    if repo is None:
        return
    default_ref_path = root / "default_ref.json"
    if default_ref_path.exists():
        return
    
    import json
    
    # Use the same resolver as validation; the current checkout may be a feature branch.
    default_branch, _, source = resolve_default_base(repo, None)
    config = {"ref": default_branch, "source": source}
    if repo is not None:
        config["repo"] = str(repo.resolve())
    json_write(default_ref_path, config)
def agent_env(agent: str, mode: str = "audit", safe_shell_prefixes: list[str] | None = None,
              spec: dict[str, Any] | None = None) -> dict[str, str]:
    """Extra environment for one agent's process (never global). mode/safe_shell_prefixes only affect the
    opencode-family 'build'/slim code agents' bash permission (HUB-SAFE-SHELL-001); every other caller keeps
    the pre-feature defaults by leaving them unset."""
    if agent == "codex" and codex1_home():
        # same Windows-sandbox / WindowsApps situation as codex2 (the profile folder has no elevated sandbox setup; the unelevated mode is passed in argv)
        path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if "windowsapps" not in p.lower())
        return {"CODEX_HOME": str(CODEX1_HOME), "PATH": path}
    if agent == "codex2":
        # A second CODEX_HOME has none of the first one's Windows sandbox setup (.sandbox*, needs elevation): Codex then falls back to a
        # read-only environment and rejects every command ("blocked by policy": WORLD-AI-IN-SRT-001 on codex2 died in 17 s, 2026-10-13).
        # The unelevated restricted-token sandbox needs no setup; verified live: a workspace-write job created a file.
        cfg = CODEX2_HOME / "config.toml"
        if CODEX2_HOME.is_dir() and not cfg.exists():
            cfg.write_text('[windows]' + chr(10) + 'sandbox = "unelevated"' + chr(10), encoding="utf-8")
        # The restricted-token sandbox cannot start the Store app-execution alias pwsh.exe in ...\WindowsApps ("CreateProcessAsUserW failed: 5");
        # without WindowsApps on PATH Codex falls back to Windows PowerShell 5.1, which works (verified live in a job worktree, 2026-10-13).
        path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if "windowsapps" not in p.lower())
        return {"CODEX_HOME": str(CODEX2_HOME), "PATH": path}
    if agent in ("opencode", "openrouter", "tyumgu", "anthropic", "local", "mai"):
        # opencode runs headless and AUTO-REJECTS reads outside the workspace; the hub's own cold-entry preamble tells every agent to read
        # the ecosystem entry in ~/.aiye/world/bootstrap, so that one directory is allowed (2026-10-13: WORLD-AI-IN-SRT-001 died in 54 s on it).
        # Verified live: with this rule the read succeeds, without it the turn ends. Forward slashes work on Windows.
        entry = (Path.home() / ".aiye" / "world" / "bootstrap").as_posix() + "/**"
        # Everything outside the workspace is DENIED BY RULE (last match wins, so the catch-all comes first). Left unlisted it is "ask", which a headless run
        # auto-rejects, and opencode treats a rejection as the user stopping the session: the model gets no further turn and the job ends with no answer
        # (reproduced 2026-10-15 with a fake model; ChatGPT's Sonnet reviews ended 'suspect_empty' this way). A rule denial is an ordinary tool error: the model reads it and carries on.
        cfg = {"permission": {"external_directory": {"*": "deny", entry: "allow"}},
               "agent": {OPENCODE_REVIEW_AGENT: OPENCODE_REVIEW_AGENT_CFG, OPENCODE_READ_AGENT: OPENCODE_READ_AGENT_CFG, "build": {"permission": dict(OPENCODE_NO_NOISE)},
                         OPENCODE_SLIM_CODE_AGENT: OPENCODE_SLIM_CODE_AGENT_CFG}}
        if mode == "code" and command_grants.safe_shell_enabled():
            # The stock opencode build agent does NOT default bash to 'ask': with no bash rule it already
            # runs commands (verified with a fake model on 1.18.34). After HUB-SAFE-SHELL-001 a catch-all
            # of 'ask' plus last-match-wins made every unlisted command (ls, Get-ChildItem, git -C, cargo
            # test, node --test) auto-reject and end the headless session with no further model turn.
            # Grant the safe-shell deny/allow map with catch-all 'allow' for the "build" and slim code
            # agents only (never the read-only or review agents used in audit mode).
            bash_perm = command_grants.opencode_bash_permission(safe_shell_prefixes or [])
            cfg["agent"]["build"] = {"permission": {**OPENCODE_NO_NOISE, "bash": bash_perm}}
            cfg["agent"][OPENCODE_SLIM_CODE_AGENT] = {**OPENCODE_SLIM_CODE_AGENT_CFG,
                                                       "permission": {**OPENCODE_SLIM_CODE_AGENT_CFG["permission"], "bash": bash_perm}}
        preflights = list((spec or {}).get("task_preflight_commands") or [])
        if preflights:
            # OpenCode otherwise leaves bash at "ask"; in a headless run that
            # is auto-rejected and ends the turn.  These are exact matches only.
            exact = {command: "allow" for command in preflights}
            cfg["agent"]["build"] = {"permission": {**OPENCODE_NO_NOISE, "bash": exact}}
            slim = dict(OPENCODE_SLIM_CODE_AGENT_CFG["permission"])
            slim["bash"] = exact
            cfg["agent"][OPENCODE_SLIM_CODE_AGENT] = {**OPENCODE_SLIM_CODE_AGENT_CFG, "permission": slim}
        if agent == "tyumgu":
            # the agent talks to the local adapter (tyumgu_proxy.py): the queue API refuses streaming, and the token never leaves the supervisor
            cfg["provider"] = {"tyumgu": {"npm": "@ai-sdk/openai-compatible", "name": "TyumGU Qwen (shared university server, via the local adapter)",
                                          "options": {"baseURL": f"http://127.0.0.1:{tyumgu_proxy.PORT}/v1", "apiKey": "local"},
                                          "models": {TYUMGU_MODEL: {"name": "Qwen 3.8 27B (AWQ)", "limit": {"context": tyumgu_proxy.CONTEXT, "output": tyumgu_proxy.MAX_OUTPUT}}}}}
        if agent == "local":
            # LOCAL = llama.cpp on this machine. The advertised context must match one actual server slot.
            # The provider is declared here (not only in ~/.config/opencode) so a job never depends on the owner's personal config. Sampling is fixed to the
            # values the battery was measured with (temperature 0.3): opencode's default sent 1.0 (llama-server /slots, 2026-11-24).
            cfg["provider"] = {"local": {"npm": "@ai-sdk/openai-compatible", "name": "Local Qwen4 35B-A3B (llama.cpp on AORUS)",
                                         "options": {"baseURL": LOCAL_BASE_URL, "apiKey": "local"},
                                         "models": {LOCAL_MODEL.split("/", 1)[1]: {"name": "Qwen4 35B-A3B Uncensored (local)", "limit": {"context": local_llm.context_per_slot(), "output": 8192},
                                                                                   "options": {"temperature": LOCAL_TEMPERATURE, "top_p": 0.9}}}}}
            for agent_cfg in cfg["agent"].values():
                agent_cfg["temperature"] = LOCAL_TEMPERATURE
            # opencode sends a SECOND, small request per run (session title) and the summary agent another: on a one-slot llama-server they evict each other's
            # prompt cache, so every agent step re-reads the whole 20-45K-token context (50-100 s per step; two 15-minute jobs did ~10 steps, 2026-11-24).
            # Verified with a fake server: 2 requests by default, 1 with both disabled. Keep background title/summary requests off even with multiple slots.
            cfg["agent"].update({"title": {"disable": True}, "summary": {"disable": True}})
        if agent == "mai":
            # MAI as a full opencode agent (owner 2026-12-20). The key reaches the child as AIYE_MAI_OPENCODE_KEY only on the
            # opencode path (mai_opencode_env at launch); the direct runner and mai_agent.py still resolve it themselves.
            import mai_endpoint
            models = {}
            for mid, card in MAI_MODELS.items():
                limits = None
                with contextlib.suppress(Exception):
                    limits = provider_catalog.model_limits(DEFAULT_ROOT, "mai", "mai/" + mid)
                ctx = (limits or {}).get("context")       # the catalog reports output == context; keep the card's output cap
                models[mid] = {**card, "limit": {**card["limit"], **({"context": int(ctx)} if ctx else {})}}
            for mid in (json_read(MODEL_TIERS).get("tiers", {}).get("mai", {}) or {}).values():
                if isinstance(mid, str) and mid.startswith("mai/") and mid[4:] not in models:
                    models[mid[4:]] = {"name": mid[4:]}
            cfg["provider"] = {"mai": {"npm": "@ai-sdk/openai-compatible", "name": "MAI (university LiteLLM proxy)",
                                       "options": {"baseURL": mai_endpoint.base_url(), "apiKey": "{env:AIYE_MAI_OPENCODE_KEY}"},
                                       "models": models}}
        if agent == "anthropic":
            # the price table makes opencode record an exact USD cost per message (spendcap.py adds it up); 1M context, output capped to keep one job cheap
            cfg["provider"] = {"anthropic": {"models": {ANTHROPIC_MODEL.split("/", 1)[1]: {
                "name": "Claude Sonnet 5.5", "cost": {"input": 2, "output": 10, "cache_read": 0.1, "cache_write": 2.5},
                "limit": {"context": 1000000, "output": 32000}}}}}
        if agent == "opencode":
            # undeclared MiniMax ids fall back to models.dev Anthropic protocol against the owner's
            # openai-compatible baseURL (POST /v1/messages -> 404). Overlay every ladder + coding
            # MiniMax id so opencode uses @ai-sdk/openai-compatible (HUB-OPENCODE-FLASH-404-001).
            models = {}
            table = json_read(MODEL_TIERS)
            for mid in list(table["tiers"]["opencode"].values()) + list(table["coding_ceiling"]["opencode"]["models"]):
                if isinstance(mid, str) and mid.startswith("minimax/"):
                    short = mid.split("/", 1)[1]
                    models[short] = {"name": short}
            cfg["provider"] = {"minimax": {"npm": "@ai-sdk/openai-compatible",
                                           "options": {"baseURL": MINIMAX_BASE_URL},
                                           "models": models}}
        # opencode also reads the Claude Code files of the OWNER (~/.claude/CLAUDE.md and ~/.claude/skills) and put them into every request: measured 2026-10-15 with a fake server,
        # the system prompt was 7,418 chars with the owner's private global instructions and 628 chars without. They are for the owner's own sessions, not for a worker of
        # another provider (TyumGU, MiniMax, ...): 1.9k tokens per job and a leak of the owner's instructions to external servers. This switch turns that reading off.
        cfg.update(job_tools.opencode_config(_attached_tools(spec), mode))      # the hub's job tools (job_tools.json)
        # The agent's own helper scripts (python -c / stdin) run on the Windows cp1251 console and died with UnicodeEncodeError on an arrow or a
        # Cyrillic letter (77 MiniMax code jobs, Oct-Nov 2026; the agent then often stopped). UTF-8 mode removes that whole class.
        env = {"OPENCODE_CONFIG_CONTENT": json.dumps(cfg), "OPENCODE_DISABLE_CLAUDE_CODE": "1",
               "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if agent == "anthropic":
            from aorus_llm import secrets as llm_secrets
            env["ANTHROPIC_API_KEY"] = llm_secrets.resolve(ANTHROPIC_KEY_URI)       # reaches this one process only
        if agent == "openrouter":
            from aorus_llm import secrets as llm_secrets      # the key lives only in the Proteus broker; it reaches this one process by env
            env["OPENROUTER_API_KEY"] = llm_secrets.resolve(OPENROUTER_KEY_URI)
        return env
    return {}


def mai_opencode_env(agent: str, argv: list[str]) -> dict[str, str]:
    """The MAI key and CA for an opencode MAI run only (owner 2026-12-20). Direct and mai_agent runs get nothing here."""
    if agent != "mai" or not argv or not Path(str(argv[0])).name.lower().startswith("opencode"):
        return {}
    import mai_endpoint
    from aorus_llm import secrets as llm_secrets
    env = {"AIYE_MAI_OPENCODE_KEY": llm_secrets.resolve(MAI_KEY_URI)}
    ca = mai_endpoint.cafile(mai_endpoint.base_url())
    if ca:
        env["NODE_EXTRA_CA_CERTS"] = str(ca)
    return env


def scrub_agent_secrets(agent: str, env: dict[str, str]) -> dict[str, str]:
    """Drop inherited MAI credentials from the child environment. The DIRECT runner reads SecretRef itself."""
    if agent != "mai":
        return env
    clean = dict(env)
    for name in MAI_CHILD_SECRET_ENV:
        clean.pop(name, None)
    return clean


CURSOR_HEADLESS_ALLOW = [
    "Shell(git:status)",
    "Shell(git:status --short)",
    "Shell(git:log --oneline -5)",
    "Shell(git:log --oneline --decorate -5)",
    "Shell(git:diff)",
    "Shell(git:diff --stat)",
    "Shell(git:rev-parse HEAD)",
    "Shell(rg:--files)",
]
CURSOR_HEADLESS_DENY = [
    "Shell(git:push*)",
    "Shell(git:reset*)",
    "Shell(git:clean*)",
    "Shell(git:checkout*)",
]


def cursor_job_env(folder: Path) -> dict[str, str]:
    """Create a per-job Cursor CLI config with bounded, non-interactive reads.

    Cursor's ``--auto-review`` is a classifier, not a CLI allowlist.  In a
    headless run an approval request is automatically rejected, and a model can
    treat that rejection as the end of the session.  A private config directory
    keeps the worker independent of mutable owner settings while allowing only
    exact repository-orientation commands.  In particular, the exact entries do
    not approve a shell chain such as ``git status; git log``.
    """
    config_dir = folder / "cursor-config"
    config_dir.mkdir(parents=True, exist_ok=True)
    json_write(config_dir / "cli-config.json", {
        "version": 1,
        "editor": {"vimMode": False},
        "permissions": {
            "allow": CURSOR_HEADLESS_ALLOW,
            "deny": CURSOR_HEADLESS_DENY,
        },
    })
    return {"CURSOR_CONFIG_DIR": str(config_dir)}


def launch_agent_env(agent: str, mode: str, folder: Path,
                     safe_shell_prefixes: list[str] | None = None,
                     spec: dict[str, Any] | None = None) -> dict[str, str]:
    """Environment for the child process: the agent's own env plus a per-job Cursor config.

    Cursor's ``--auto-review`` is a classifier, not a CLI allowlist.  In a headless run an
    approval request is automatically rejected, and a model can treat that rejection as the
    end of the session.  A private config directory keeps the worker independent of mutable
    owner settings while allowing only exact repository-orientation commands.
    """
    env = agent_env(agent, mode, safe_shell_prefixes or [], spec)
    if agent == "cursor" and mode == "code":
        env.update(cursor_job_env(folder))
    if hydra_scoped_job(spec):
        # A scoped Hub job cannot publish an unreviewed checkpoint. The existing
        # HYDRA post-commit hook skips sync with this process-local marker.
        env["HYDRA_SYNC_RUNNING"] = "1"
    return env


def child_env(job_vars: dict[str, str] | None = None, agent: str | None = None) -> dict[str, str]:
    # User env vars set after the supervisor's ancestor started (e.g. MINIMAX_API_KEY for
    # opencode) are invisible to it; fill only the missing ones from HKCU\Environment.
    env = os.environ.copy()
    env.update(job_vars or {})
    if os.name == "nt" and str(agent or "").lower().startswith("codex"):
        # The Codex CLI has no --shell flag in the shipped build, so the real PowerShell is routed
        # through CODEX_SHELL/SHELL instead of the WindowsApps execution-alias stub (2026-10-13).
        env.update(windows_shell.codex_child_shell_env(env))
    if os.name != "nt":
        return env
    import winreg
    skip = {"PATH", "PATHEXT", "TEMP", "TMP"}
    with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        i = 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, i)
            except OSError:
                break
            i += 1
            if name.upper() not in skip and name not in env and isinstance(value, str):
                env[name] = value
    return env

def job_status(root: Path, jid: str) -> dict[str, Any]:
    return json_read(job_dir(root, jid) / "status.json")

def set_status(root: Path, jid: str, state: str, **extra: Any) -> None:
    path = job_dir(root, jid) / "status.json"
    prev = json_read(path)
    prev.update({"state": state, "updated_at": utc(), **extra})
    json_write(path, prev)
    kanban.observe(root,jid,sys.modules.get(__name__))
    event(root, "STATE_" + state, jid, **{k: v for k, v in extra.items() if k in ("exit_code", "reason")})

def stop_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=20,
                       creationflags=NO_WINDOW)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)

def _plan_repairable(root: Path, plan_id: str) -> bool:
    """Same eligibility as hub_plan_loop.tick: only an ACCEPTED plan with a repo ever gets a repair loop.
    2026-11-18: the MIP research plan (no repo) had two reviews end with verdict FAIL; resolve_dependency waited for a
    repair loop that tick never creates, and 7 dependent jobs sat QUEUED for 10 days."""
    plan = json_read_safe(Path(root) / "plans" / (plan_id + ".json"), {}) or {}
    return plan.get("state") == "ACCEPTED" and bool(plan.get("repo"))


def snapshot_continuation(root: Path, jid: str) -> str:
    """The snapshot SHA a follow-up job may continue from when the job itself failed or was killed ('' = none).

    K12 (owner 2026-12-22, 'zero waste: never discard work'): a code job that ended FAILED, or that was
    killed (idle / wall clock / cancel), may still have left real edits. The hub snapshots them
    on the job's own branch; a follow-up job with `--after` + `--ref @after` must start from that snapshot
    instead of being cancelled. A plain failure without a snapshot is still a failure.
    """
    folder = job_dir(root, jid)
    status = json_read_safe(folder / "status.json", {}) or {}
    receipt = json_read_safe(folder / "receipt.json", {}) or {}
    outcome = receipt.get("outcome") or {}
    snapshot = str(outcome.get("snapshot_by_hub") or "")
    if not re.fullmatch(r"[0-9a-f]{40,64}", snapshot):
        return ""
    if str(receipt.get("git_head") or "") != snapshot:
        return ""                 # the branch tip is not the snapshot: the artifact is not the job's own work
    state = str(status.get("state") or receipt.get("state") or "")
    if state not in ("FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED"):
        return ""
    return snapshot


CONTINUE_PROMPT_TAIL = 6000


def continue_job(root: Path, jid: str, *, path_scope: list[str] | None = None, ticket: str | None = None,
                 agent: str = "", model: str = "", max_seconds: int | None = None,
                 extra_prompt: str = "") -> dict[str, Any]:
    """Submit a new author job that continues from a failed or killed job's snapshot.

    K12 (owner 2026-12-22, 'zero waste: never discard work, always repair on top'): the predecessor's work
    is never thrown away. Its snapshot commit stays on the job's own branch (never merged, never pushed) and
    the new job starts from exactly that commit. The scope is widened by the paths the predecessor touched
    outside its scope, or replaced by the scope the caller gives. The usual hub tests / fix rounds / review
    chain apply to the new job as to any other author job.
    """
    folder = job_dir(root, jid)
    if not folder.is_dir():
        raise ValueError(f"unknown job: {jid}")
    snapshot = snapshot_continuation(root, jid)
    if not snapshot:
        raise ValueError("NO_SNAPSHOT_TO_CONTINUE: " + jid + " left no continuable snapshot")
    spec = json_read_safe(folder / "spec.json", {}) or {}
    receipt = json_read_safe(folder / "receipt.json", {}) or {}
    outcome = receipt.get("outcome") or {}
    state = str(receipt.get("state") or (json_read_safe(folder / "status.json", {}) or {}).get("state") or "")
    reason = str(receipt.get("reason") or "")
    offending = [str(p) for p in (outcome.get("scope_quarantine") or [])]
    old_scope = [str(p) for p in (spec.get("path_scope") or [])]
    scope = normalize_path_scope(path_scope) if path_scope else normalize_path_scope([*old_scope, *offending])
    previous = ""
    prompt_file = folder / "prompt.txt"
    if prompt_file.is_file():
        previous = prompt_file.read_text(encoding="utf-8", errors="replace")[-CONTINUE_PROMPT_TAIL:]
    brief = (
        f"CONTINUE the work of job {jid} (it ended {state or 'FAILED'}"
        + (f": {reason[:200]}" if reason else "") + ").\n"
        f"Its work is NOT lost: the hub committed it as the snapshot {snapshot} on that job's own branch, and THIS job "
        "starts from exactly that commit (git log -3, git show --stat HEAD).\n"
        + (f"The paths it touched outside its scope are now IN scope for this job: {', '.join(offending)}.\n" if offending else "")
        + (f"You may edit only these repository-relative paths: {', '.join(scope)}.\n" if scope else "")
        + "Do not start over and do not redo finished work: keep the existing changes, finish what is missing, and stop.\n"
        + (extra_prompt.strip() + "\n" if extra_prompt and extra_prompt.strip() else "")
        + "\n--- the original task ---\n" + previous)
    raw: dict[str, Any] = {
        "agent": agent or spec.get("agent") or "auto",
        "kind": "code", "role": "implement", "mode": "code", "allow_edits": True,
        "repo": spec.get("repo"), "ref": "@after", "after": jid,
        "continues_from": jid,
        "path_scope": scope or None,
        "ticket": ticket or spec.get("ticket"),
        "client": spec.get("client") or "AIYE",
        "purpose": f"Continuation of {jid}",
        "prompt": brief,
        "run_tests": bool(spec.get("run_tests", True)),
        "fix_cycles_left": spec.get("fix_cycles_left", 0),
        "idle_kill": spec.get("idle_kill", True),
    }
    if not agent and spec.get("model"):
        raw["model"] = spec["model"]
    if model:
        raw["model"] = model
    if max_seconds:
        raw["max_seconds"] = int(max_seconds)
    new_id = submit(root, raw)
    return {"job_id": new_id, "continued_from": jid, "snapshot": snapshot, "path_scope": scope,
            "offending_paths": offending, "state": "QUEUED"}


def continuation_verdict(root: Path, dep: str, spec: dict[str, Any] | None = None) -> tuple[str, str | None]:
    """The dependency verdict for a job that explicitly continues from `dep` (spec.continues_from).

    An explicit continuation does not wait for the hub's own pending retry of that job: the caller asked
    for a job on that snapshot NOW (K12, owner 2026-12-22). Without the flag this is plain
    resolve_dependency, so the ordinary chain keeps following the retry lineage.
    """
    verdict, effective = resolve_dependency(root, dep)
    if verdict == "WAIT" and (spec or {}).get("continues_from") == dep:
        if snapshot_continuation(root, dep):
            return CONTINUABLE, dep
    return verdict, effective


def resolve_dependency(root: Path, initial: str) -> tuple[str, str | None]:
    """Resolve terminal status across retry lineage; never release downstream on a false green.

    A predecessor that failed but left a snapshot resolves to CONTINUABLE: that is not a green result
    (a reader still waits for one), but a continuation may start from the snapshot (K12, owner 2026-12-22).
    """
    seen: set[str] = set()
    jid = initial
    # A plan repair can add code and review for each bounded round on top of ordinary retries.
    for _ in range(32):
        if jid in seen:
            return "FAILED", None
        seen.add(jid)
        folder = job_dir(root, jid)
        status_path = folder / "status.json"
        if not status_path.is_file():
            return "FAILED", None
        status_obj = json_read(status_path)
        state = status_obj.get("state")
        if state not in TERMINAL:
            return "WAIT", None
        cont_path = folder / "continuation.json"
        if not cont_path.exists() and (folder / "receipt.json").exists():
            # Receipt written but finalize/autorepair has not written continuation yet: wait, do not
            # cancel the dependent (the order's review) as 'dependency exhausted'.
            try:
                updated = datetime.fromisoformat(status_obj["updated_at"])
                if (datetime.now(timezone.utc) - updated).total_seconds() < DEPENDENCY_SETTLE_GRACE_SECONDS:
                    return "WAIT", None
            except (KeyError, ValueError):
                pass
        continuation = json_read(cont_path) if cont_path.is_file() else {}
        retry_jid = continuation.get("retry_job")
        if retry_jid:
            jid = retry_jid
            continue
        if continuation.get("repair_pending"):
            return "WAIT", None
        spec = json_read_safe(folder / "spec.json", {}) or {}
        if (self_repair_enabled(root) and str(spec.get("order_id") or "").startswith("pl-")
                and not spec.get("loop_key") and state in TERMINAL and _plan_repairable(root, spec["order_id"])):
            if (root / "state" / "plan_loops" / (spec["order_id"] + ".blocked.json")).exists():
                return "FAILED", None
            rec = json_read_safe(folder / "receipt.json", {}) or {}
            tests = rec.get("tests") or {}
            failed = (state != "SUCCEEDED" or rec.get("quality") in ("SUSPECT_EMPTY", "NO_CODE_DELIVERABLE", "TESTS_FAILED")
                      or (spec.get("run_tests") and tests.get("verdict") != "PASS")
                      or (spec.get("role") == "review" and pipeline.review_verdict_of(root, jid) != "PASS"))
            if failed:
                loop_state = json_read_safe(root / "state" / "plan_loops" / (spec["order_id"] + ".json"), {}) or {}
                rows = [m for m in (loop_state.get("moves") or {}).values() if m.get("source") == jid]
                if not rows or rows[0].get("verdict") == "RUNNING":
                    return "WAIT", None
                if rows[0].get("verdict") in ("SATURATED", "BLOCKED", "NEEDS_OWNER"):
                    return "FAILED", None
        if state != "SUCCEEDED":
            # The predecessor failed. Its work may still be real: a scope violation or a kill left a
            # snapshot on the job's own branch, and a continuation may start from it (K12, owner 2026-12-22).
            snap = snapshot_continuation(root, jid)
            return (CONTINUABLE, jid) if snap else ("FAILED", None)
        rec_path = folder / "receipt.json"
        rec = json_read(rec_path) if rec_path.is_file() else {}
        if rec.get("quality") in ("SUSPECT_EMPTY", "NO_CODE_DELIVERABLE"):
            return "FAILED", None
        spec = json_read_safe(folder / "spec.json", {}) or {}
        if spec.get("loop_key"):
            if (root / "state" / "plan_loops" / (str(spec.get("order_id") or "") + ".blocked.json")).exists():
                return "FAILED", None
            loop_file = root / "state" / "plan_loops" / (str(spec.get("order_id") or "") + ".json")
            loop_state = json_read_safe(loop_file, {}) or {}
            matched = [m for m in (loop_state.get("moves") or {}).values()
                       if m.get("tail") == jid or m.get("code_job") == jid or m.get("review_job") == jid]
            if not matched:
                return "WAIT", None
            if matched[0].get("verdict") in ("SATURATED", "BLOCKED", "NEEDS_OWNER"):
                return "FAILED", None
            if matched[0].get("verdict") != "PASS" or spec.get("role") != "review":
                return "WAIT", None
        if spec.get("loop_key") and spec.get("role") == "review" and pipeline.review_verdict_of(root, jid) != "PASS":
            return "FAILED", None
        if spec.get("loop_key") and spec.get("mode") == "code":
            tests = rec.get("tests") or {}
            if tests.get("verdict") != "PASS" or tests.get("tested_head") != rec.get("git_head") or tests.get("tested_dirty") is not False:
                return "FAILED", None
        return "SUCCEEDED", jid
    return "FAILED", None


def time_floor(agent: str, mode: str, spec: dict[str, Any]) -> int:
    """Shortest wall-clock limit this agent may get for this mode (models.json time_limits.floor_seconds); 0 = none."""
    if os.environ.get("AIYE_TIME_FLOORS", "on").strip().lower() in ("off", "0", "false", "no") or str(spec.get("experiment") or "").strip():
        return 0
    try:
        return int(((json_read(MODEL_TIERS).get("time_limits") or {}).get("floor_seconds") or {}).get(agent, {}).get(mode) or 0)
    except (TypeError, ValueError, OSError):
        return 0


def idle_limit(spec: dict[str, Any]) -> float:
    """Seconds without any log output after which a running job is killed as hung (models.json time_limits.idle_seconds); 0 = off.

    The kill is by live-work signal, not by a blind timer (K12, owner 2026-12-22): the launcher kills only
    when the job's logs did not grow AND its process tree burned no CPU for the whole window. A per-job
    `idle_kill: false` never idle-kills this job; the environment switch AIYE_IDLE_KILL=off still wins.
    """
    if os.environ.get("AIYE_IDLE_KILL", "on").strip().lower() in ("off", "0", "false", "no"):
        return 0.0
    if spec.get("idle_kill") is False:
        return 0.0
    try:
        return float(((json_read(MODEL_TIERS).get("time_limits") or {}).get("idle_seconds") or {}).get(spec.get("agent")) or 0)
    except (TypeError, ValueError, OSError):
        return 0.0


def cleanup_audit_worktree(root: Path, spec: dict[str, Any], worktree: str) -> bool:
    """A finished read-only job has nothing worth keeping in its detached worktree: remove it so the hub folder does not fill up (owner 2026-12-07:
    2 784 worktree folders had piled up). Only audit jobs, only under <root>/worktrees, only when it is clean. Never raises."""
    try:
        if spec.get("mode") != "audit" or not spec.get("repo") or not worktree or spec.get("in_place"):
            return False
        wt = Path(worktree)
        if wt.parent.resolve() != (root / "worktrees").resolve() or not wt.exists():
            return False
        if git(wt, "status", "--porcelain", "--untracked-files=normal", raw=True).strip():
            return False                      # the agent left files in a read-only job: keep them for the janitor to archive
        git(Path(spec["repo"]), "worktree", "remove", "--force", str(wt), timeout=300)
        return True
    except Exception:  # noqa: BLE001 - cleanup must never turn a finished job into a failure
        return False


def hydra_scoped_job(spec: dict[str, Any] | None) -> bool:
    """HYDRA's own branch contract applies only to the registered repo and scoped code jobs."""
    spec = spec or {}
    if spec.get("mode") != "code" or not spec.get("path_scope") or not spec.get("repo") or spec.get("in_place") or branch_lease(spec):
        return False
    try:
        canonical = Path(project_registry.resolve_repo("hydra")).resolve()
        return (Path(spec["repo"]).resolve() == canonical
                and (canonical / "tools" / "hydra-work.ps1").is_file())
    except (ValueError, OSError):
        return False


def create_worktree(root: Path, jid: str, spec: dict[str, Any]) -> tuple[Path, str]:
    repo = spec.get("repo")
    if not repo:
        dest = job_dir(root, jid) / "workspace"
        dest.mkdir()
        return dest, ""
    lease = branch_lease(spec)
    if lease:
        dest = Path(str(lease["worktree_path"]))
        if not dest.is_dir():
            raise RuntimeError("Branch Manager lease worktree is unavailable: " + str(dest))
        branch = git(dest, "branch", "--show-current")
        if branch != lease["branch_ref"]:
            raise RuntimeError(f"Branch Manager lease branch mismatch: expected {lease['branch_ref']}, got {branch}")
        return dest, branch
    if spec.get("in_place"):
        # the project's own folder, on its current branch: no worktree, no new branch (owner 2026-12-02)
        try:
            in_place.acquire(root, str(repo), jid, git, lambda r, j: job_status(r, j).get("state", ""))
            return Path(repo), git(Path(repo), "rev-parse", "--abbrev-ref", "HEAD")
        except ValueError:
            if not spec.get("in_place_default"):
                raise
            spec["in_place"] = False      # the default only: the folder got dirty or busy while the job waited -> the old private worktree
    dest = root / "worktrees" / jid
    hydra = hydra_scoped_job(spec)
    # HYDRA documents a one-off HYDRA_ALLOW_BRANCH for its hw/* parallel workflow.
    # Pin the Hub's exact base (including retry SHAs); unlike interactive start,
    # do not fetch/rebase or silently move to origin's latest tip.
    branch = ("hw/hub-" if hydra else "aiye/exec-") + jid[3:]
    project_prefix = str(spec.get("project_work_ticket_prefix") or "")
    ticket = str(spec.get("ticket") or "")
    if project_prefix and spec.get("mode") == "code":
        if not re.fullmatch(re.escape(project_prefix) + r"-[0-9]{3}", ticket):
            raise RuntimeError("project worktree lacks a valid ticket")
        branch = f"work/{ticket}-hub-{jid[3:]}"
        if dest.exists():
            raise RuntimeError("project worktree already exists; inspect it before retrying: " + str(dest))
    if dest.exists():
        if (job_dir(root, jid) / "launch.json").exists():
            raise RuntimeError("existing worktree path: " + str(dest))
        # a crash after the worktree was created but before the agent launched leaves an unused one: clear it so the job
        # can run under the same id instead of failing forever (2026-10-12: jx-f8de4dff3095)
        with _git_lock:
            with contextlib.suppress(Exception):
                git(Path(repo), "worktree", "remove", "--force", str(dest), timeout=90)
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            with contextlib.suppress(Exception):
                git(Path(repo), "worktree", "prune")
                git(Path(repo), "branch", "-D", branch)
        if dest.exists():
            raise RuntimeError("stale worktree could not be cleared: " + str(dest))
    ref = spec["ref"]
    if ref != "@after":
        ref = spec.get("ref_sha") or ref
    if ref == "@after":  # resolve author across retries; reviewer sees committed changes only
        verdict, final_job = continuation_verdict(root, spec["after"], spec)
        if verdict not in ("SUCCEEDED", CONTINUABLE) or not final_job:
            raise RuntimeError("after dependency is not accepted")
        final_folder = job_dir(root, final_job)
        rec = json_read(final_folder / "receipt.json")
        if rec.get("mode") == "code":
            ev = rec.get("git_evidence") or {}
            if not ev.get("committed_delta") or ev.get("working_tree_dirty"):
                raise RuntimeError("after code job has no clean committed artifact")
        # Pin the predecessor's completed artifact SHA — never a branch name that may have moved.
        ref = rec.get("git_head") or ""
        if not re.fullmatch(r"[0-9a-f]{40,64}", ref):
            raise RuntimeError("after dependency lacks an exact receipt SHA")
        spec["base_ref"] = ref
        spec["base_sha"] = ref
        spec["base_ref_source"] = "after_git_head"
        spec_path = job_dir(root, jid) / "spec.json"
        if spec_path.exists():
            on_disk = json_read(spec_path)
            on_disk["base_ref"] = ref
            on_disk["base_sha"] = ref
            on_disk["base_ref_source"] = "after_git_head"
            json_write(spec_path, on_disk)
    elif spec.get("base_sha"):
        # Submit recorded the promised start commit; do not re-resolve a branch tip that may have moved while queued.
        ref = spec["base_sha"]
    with _git_lock:  # concurrent `worktree add` on one repo races on its admin files
        if spec.get("mode") == "code":
            if hydra:
                git(Path(repo), "worktree", "add", "-b", branch, str(dest), ref, timeout=90,
                    env={**os.environ, "HYDRA_ALLOW_BRANCH": "1"})
            else:
                git(Path(repo), "worktree", "add", "-b", branch, str(dest), ref, timeout=90)
        else:
            # a read-only audit/review needs a checkout of a pinned commit, not a branch: detached, nothing to merge or delete later (owner 2026-12-07)
            git(Path(repo), "worktree", "add", "--detach", str(dest), ref, timeout=90)
            branch = ""
    return dest, branch

HANDOFF_FILE = "AIYE_EXECUTOR_TASK.md"


def snapshot_commit(workdir: Path, jid: str, *, defer_hydra_publish: bool = False) -> str:
    """Agents are told not to commit, so a finished code job usually leaves its work uncommitted and a follower that
    starts `--after` it from the job's branch would see the OLD code. The hub therefore records a snapshot commit on the
    job's own isolated branch (never merged, never pushed, authored `aiye-executor`). Returns the sha or ''."""
    try:
        git(workdir, "add", "-A", "--", ".", f":(exclude){HANDOFF_FILE}")
        snapshot_guard.apply(workdir, git)           # issue #60: private paths / secrets are unstaged, never committed
        if not git(workdir, "diff", "--cached", "--name-only"):
            return ""
        commit_env = {"env": {**os.environ, "HYDRA_SYNC_RUNNING": "1"}} if defer_hydra_publish else {}
        git(workdir, "-c", "user.name=aiye-executor", "-c", "user.email=aiye-executor@localhost", "commit", "--no-verify", "-q",
            "-m", f"aiye snapshot {jid}: uncommitted work captured by the hub (not reviewed, not tested by the hub)", **commit_env)
        return git(workdir, "rev-parse", "HEAD")
    except Exception:  # noqa: BLE001 - a failed snapshot must not turn a finished job into a failed one
        return ""


def loop_scope_violations(entries: list[str], scope: list[str]) -> list[str]:
    scopes = [p.replace("\\", "/").rstrip("/") for p in scope]
    return [p[3:] for p in entries if len(p) > 3 and p[3:] != HANDOFF_FILE and
            not any(p[3:] == s or p[3:].startswith(s + "/") for s in scopes)]


def loop_changed_paths(worktree: Path, start_sha: str) -> list[str]:
    """Include both uncommitted paths and commits made by the agent since worktree creation."""
    if not start_sha:
        raise ValueError("missing starting commit")
    dirty = git(worktree, "status", "--porcelain", "-z", "--no-renames",
                "--untracked-files=all", raw=True).split("\0")
    committed = git(worktree, "diff", "--name-only", "-z", "--no-renames",
                    start_sha, "HEAD", raw=True).split("\0")
    return dirty + [" M " + path for path in committed if path]


def long_checkpoint_evidence(worktree: Path, start: str, head: str,
                             scopes: list[list[str]]) -> dict[str, Any]:
    """Inspect committed delta and real cleanliness; fail closed on Git errors."""
    try:
        if not start or not head or start == head:
            return {"checkpoint_scope_ok": False, "checkpoint_paths": []}
        paths = [x for x in git(worktree, "diff", "--name-only", "-z", "--no-renames",
                                start, head, raw=True).split(chr(0)) if x and x != HANDOFF_FILE]
        dirty = [x for x in git(worktree, "status", "--porcelain", "-z", "--no-renames",
                                "--untracked-files=all", raw=True).split(chr(0))
                 if x and x[3:] != HANDOFF_FILE]
        ok = bool(paths) and all(not loop_scope_violations([" M " + p for p in paths], scope)
                                 for scope in scopes if scope)
        return {"checkpoint_scope_ok": ok, "checkpoint_paths": paths[:100],
                "working_tree_dirty": bool(dirty)}
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return {"checkpoint_scope_ok": False, "checkpoint_paths": []}


def execute(root: Path, jid: str) -> None:
    folder = job_dir(root, jid)
    spec = json_read(folder / "spec.json")
    state = job_status(root, jid)
    if state["state"] != "QUEUED":
        return
    held = daily_token_cap.project_hold_refusal(root, spec)
    if held:
        set_status(root, jid, "CANCELLED", reason=held)
        return
    if (folder / "cancel.request").exists():
        set_status(root, jid, "CANCELLED", reason="cancelled in queue")
        return
    started = utc()
    agent_pid = None
    exit_code = None
    worktree = ""
    branch = ""
    git_head_at_start = ""
    status = "FAILED"
    reason = ""
    hunt_outcome = None
    safe_shell_prefixes: list[str] = []
    task_preflight_commands: list[str] = []
    output = folder / "stdout.log"
    errors = folder / "stderr.log"
    trace_summary: dict[str, Any] | None = None
    drive_info: dict[str, Any] | None = None
    tools_info: dict[str, Any] | None = None
    runner_info: dict[str, Any] | None = None     # which runner executed the job (receipt field `runner`), bug-01MAAN36KB13PJAR27VX52JD6R
    drive_restore = None
    budget_attempt = None
    try:
        if spec.get("loop_deadline_at") and time.time() >= float(spec["loop_deadline_at"]):
            raise TimeoutError("plan repair total time budget exhausted")
        import server_dependency_guard
        declared_prompt = folder / "prompt.txt"
        server_dependency_guard.check(spec, declared_prompt.read_text(encoding="utf-8")
                                      if declared_prompt.is_file() else "")
        preflight = ecology_preflight.run_preflight(spec, root=root, job_id=jid, phase="execute")
        json_write(folder / "ecology_preflight.json", preflight)
        if preflight.get("verdict") == "BLOCKED":
            raise RuntimeError("ecology preflight BLOCKED: " + "; ".join(preflight.get("blocks") or []))
        # Checked before the worktree/workspace is (re)created: a re-execution of this same job
        # id after an unsettled paid dispatch must refuse here, not collide with the workspace
        # directory create_worktree() already made on the earlier, unaccounted-for attempt.
        ambiguous = seshat_unreconciled_dispatch(root, jid, spec)
        if ambiguous:
            raise RuntimeError(f"BLOCKED_AMBIGUOUS_DISPATCH: {ambiguous}")
        # Re-check at every actual execution, including old queued/restarted jobs.
        seshat_archive_guard.check_launch(spec, root=root)
        workdir, branch = create_worktree(root, jid, spec)
        worktree = str(workdir)
        if spec.get("repo"):
            with contextlib.suppress(Exception):
                git_head_at_start = git(workdir, "rev-parse", "HEAD")
        prompt_path = folder / "prompt.txt"
        if spec.get("in_place"):
            prompt_path = folder / "prompt_with_context.txt"
            prompt_path.write_text(in_place.NOTE + (folder / "prompt.txt").read_text(encoding="utf-8"), encoding="utf-8")
        if spec.get("context_from_after") and spec.get("after"):
            with contextlib.suppress(Exception):  # facts about the previous steps, written by the hub, go in front of the prompt
                blocks = []
                for dep in [spec["after"], *(spec.get("also_after") or [])]:
                    _v, eff = resolve_dependency(root, dep)
                    if not eff:
                        continue
                    rc = json_read_safe(job_dir(root, eff) / "receipt.json", {}) or {}
                    answer = ""
                    if spec.get("role") == "review" and str(spec.get("step_id") or "").startswith(("review-", "review-retry-")):
                        # The fix is not complete when the re-review is queued. Add its
                        # actual report only when the dependent review starts.
                        with contextlib.suppress(OSError):
                            answer = (job_dir(root, eff) / "report.md").read_text(encoding="utf-8", errors="replace")[-3000:]
                            if answer.strip():
                                answer = "Fix job report:\n" + answer
                        if not answer:
                            with contextlib.suppress(OSError):
                                answer = (job_dir(root, eff) / "stdout.log").read_text(encoding="utf-8", errors="replace")[-3000:]
                    elif rc.get("mode") != "code":      # a text step's result is its answer
                        with contextlib.suppress(OSError):
                            answer = (job_dir(root, eff) / "stdout.log").read_text(encoding="utf-8", errors="replace")[-3000:]
                    blocks.append(pipeline.context_block(rc, eff, answer))
                if blocks:
                    prompt_path = folder / "prompt_with_context.txt"
                    prompt_path.write_text("".join(blocks) + (folder / "prompt.txt").read_text(encoding="utf-8"), encoding="utf-8")
        if spec.get("local_direct"):
            # A non-resident local model (vision/Ollama/torch): one direct call through local_backends, which owns the substrate. No agent CLI.
            set_status(root, jid, "RUNNING", started_at=started, supervisor_pid=os.getpid(),
                       worktree=worktree, git_branch=branch, deadline_seconds=spec["max_seconds"])
            try:
                # H02 C2: refuse an over-cap prompt BEFORE a budget claim or any model call,
                # so an oversized job cannot consume a reservation it can never honour.
                prompt_text = (folder / "prompt.txt").read_text(encoding="utf-8")
                local_backends.check_one_call_prompt(prompt_text)
                # owner 2026-12-20: a small model only for its own purpose (no text dialog with an OCR model, no phi4 chats)
                local_backends.check_purpose(str(spec["model"]), spec.get("local_image"), spec.get("local_audio"),
                                             experiment=bool(spec.get("experiment")))
                # Managed local-direct dispatch requires its own verified route.
                budget_attempt = daily_token_cap.reserve_project_dispatch(
                    root, jid, spec, actual_host="local", route_kind="local_direct")
                daily_token_cap.claim_project_dispatch(budget_attempt)
                # H02 C1/C3: one call by precondition, and its meter is kept with the answer.
                answer, local_usage = local_backends.call_with_usage(
                    str(spec["model"]), prompt_text, spec.get("local_image"), spec.get("local_audio"),
                    local_backends.ONE_CALL_MAX_OUTPUT_TOKENS, one_call_only=True)
                json_write(folder / "local_usage.json", local_usage)
                over = local_backends.bound_violation(local_usage)
                if over:                       # measured consumption above the declared bound
                    output.write_text("", encoding="utf-8")
                    errors.write_text(over, encoding="utf-8")
                    status, reason, exit_code = "FAILED", f"LOCAL_BOUND_VIOLATION: {over[:400]}", 1
                else:
                    output.write_text(answer, encoding="utf-8")
                    errors.write_text("", encoding="utf-8")
                    status, reason, exit_code = ("SUCCEEDED", "local model answered", 0) if answer.strip() else ("FAILED", "local model returned an empty answer", 1)
            except local_backends.PromptOverCap as exc:
                output.write_text("", encoding="utf-8")
                errors.write_text(str(exc), encoding="utf-8")
                json_write(folder / "local_usage.json", {"schema": "vazuf.local-usage.v1", "refused": "PROMPT_OVER_CAP",
                                                         "prompt_bytes": exc.prompt_bytes, "input_cap_bytes": exc.cap_bytes})
                status, reason, exit_code = "FAILED", f"PROMPT_OVER_CAP: {str(exc)[:400]}", 1
            except local_backends.PurposeRefused as exc:
                output.write_text("", encoding="utf-8")
                errors.write_text(str(exc), encoding="utf-8")
                status, reason, exit_code = "FAILED", str(exc)[:500], 1
            except local_backends.BackendError as exc:
                output.write_text("", encoding="utf-8")
                errors.write_text(str(exc), encoding="utf-8")
                status, reason, exit_code = "FAILED", f"LOCAL_MODEL_UNAVAILABLE: {str(exc)[:400]}", 1
            agent_pid = 0
        elif spec.get("kind") == "organ":
            # An organ job runs a LOCAL TOOL, not a language model: no agent CLI, no
            # prompt handoff, no provider spend. It still occupies a slot and writes
            # a receipt, so the queue and the caller see the same shape as any job.
            set_status(root, jid, "RUNNING", started_at=started, supervisor_pid=os.getpid(),
                       worktree=worktree, git_branch=branch, deadline_seconds=spec["max_seconds"])
            result = organ_jobs.run_job(spec, folder, workdir)
            json_write(folder / "organ_result.json", result)
            output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            errors.write_text("", encoding="utf-8")
            if result.get("ok"):
                status, reason, exit_code = "SUCCEEDED", "organ completed", 0
            else:
                status, reason, exit_code = "FAILED", str(result.get("reason") or "organ failed")[:500], 1
            agent_pid = 0
        else:
            if spec.get("role") == "review" and spec.get("after"):          # every review that follows an author ends with a machine-readable verdict
                with contextlib.suppress(Exception):
                    text_now = prompt_path.read_text(encoding="utf-8")
                    if "REVIEW_VERDICT" not in text_now:
                        prompt_path = folder / "prompt_with_context.txt"
                        prompt_path.write_text(text_now + "\n\n" + verdicts.VERDICT_SUFFIX, encoding="utf-8")
            launch_spec = spec
            if spec.get("loop_deadline_at"):
                remaining = float(spec["loop_deadline_at"]) - time.time()
                if remaining <= 0:
                    raise TimeoutError("plan repair total time budget exhausted")
                launch_spec = {**spec, "max_seconds": min(spec["max_seconds"], remaining)}
            if (spec.get("mode") == "code" and spec.get("repo") and worktree and command_grants.safe_shell_enabled()
                    and not spec.get("in_place")):      # the auto-grant (git commit) is for a PRIVATE worktree, never the owner's folder
                # Owner decision 2026-10-20 (HUB-SAFE-SHELL-001): a code-mode job in its own isolated worktree may
                # commit and test without an owner grant. Resolve the project's OWN test commands (never audit mode,
                # never a job without a worktree) the same way pipeline.run_tests resolves them after the job.
                try:
                    tests_source = pipeline_tests_ref(
                        spec, git_head_at_start,
                        loop_repair=bool(spec.get("loop_key") or self_repair_enabled(root)))
                    plan_ = pipeline.resolve_commands(Path(spec["repo"]), tests_source, workdir)
                    safe_shell_prefixes = command_grants.safe_shell_prefixes(plan_.get("commands"))
                except Exception:  # noqa: BLE001 - an unresolvable project config must not block the job; fall back to the static defaults
                    safe_shell_prefixes = command_grants.safe_shell_prefixes()
                if branch_lease(spec):
                    for prefix in ("git fetch", "git pull", "git push"):
                        if prefix not in safe_shell_prefixes:
                            safe_shell_prefixes.append(prefix)
                launch_spec = {**launch_spec, "safe_shell_prefixes": safe_shell_prefixes}
            if spec.get("mode") == "code" and spec.get("role") in ("implement", "fix"):
                # Resolve from the original submitted prompt and the freshly made
                # worktree.  Dependency output and files created by the model can
                # never manufacture a permission.
                task_preflight_commands = command_grants.task_preflight_commands(
                    workdir, str(spec.get("prompt") or ""))
                if task_preflight_commands:
                    launch_spec = {**launch_spec, "task_preflight_commands": task_preflight_commands}
            if (spec.get("host") or "local") == "local":
                # Owner 2026-11-26: one tool policy for every agent CLI (job_tools.json / job_tools.py); Drive keeps
                # its selftest and SOURCE_UNAVAILABLE rule (drive_tools.py).
                if spec.get("kind") == indago_job.KIND:
                    # indago-hunt is not an agent CLI: its prompt is the hunt TARGET. The tools note prepended
                    # to it became the hunt's task title/query (jobs of 2026-12-03 hunted "=== GOOGLE DRIVE ===").
                    attached, tools_skipped = [], {}
                else:
                    attached, tools_skipped = job_tools.select(spec, prompt_path.read_text(encoding="utf-8"))
                prefetch_ids = [] if spec.get("kind") == indago_job.KIND else drive_prefetch.needed(spec, prompt_path.read_text(encoding="utf-8"))
                if prefetch_ids:    # agent without MCP tools (mai ...): the hub reads the Drive links itself (bug-01MAA1DCAXFH)
                    pre_text, pre_report = drive_prefetch.block(prefetch_ids)
                    json_write(folder / "drive_prefetch.json", {"files": pre_report})
                    if not all(r["ok"] for r in pre_report) and not spec.get("allow_missing_sources"):
                        bad = "; ".join(f"{r['id']}: {r['error']}" for r in pre_report if not r["ok"])[:400]
                        errors.write_text("SOURCE_UNAVAILABLE: Google Drive source not readable: " + bad + chr(10), encoding="utf-8")
                        output.write_text("", encoding="utf-8")
                        raise drive_tools.DriveUnavailable("SOURCE_UNAVAILABLE: Google Drive source not readable: " + bad)
                    with_drive = folder / "prompt_with_drive.txt"
                    with_drive.write_text(pre_text + prompt_path.read_text(encoding="utf-8"), encoding="utf-8")
                    prompt_path = with_drive
                if "drive" in tools_skipped:
                    drive_info = {"attached": False, "why": tools_skipped["drive"]}
                if "drive" in attached:
                    ok, msg = drive_tools.health()
                    drive_info = {"attached": ok, "health": msg}
                    if not ok and not spec.get("allow_missing_sources"):
                        errors.write_text("SOURCE_UNAVAILABLE: Google Drive tools unavailable: " + msg + chr(10), encoding="utf-8")
                        output.write_text("", encoding="utf-8")
                        json_write(folder / "drive_tools.json", drive_info)
                        tools_info = {"attached": [], "skipped": {**tools_skipped, "drive": msg}}
                        raise drive_tools.DriveUnavailable("SOURCE_UNAVAILABLE: Google Drive tools unavailable: " + msg)
                    if ok:
                        (workdir / "_drive").mkdir(exist_ok=True)
                        (workdir / "_drive" / ".gitignore").write_text("*" + chr(10), encoding="utf-8")   # downloads never enter git
                    else:                               # allowed to run without Drive: do not wire a server that cannot work
                        attached.remove("drive")
                        tools_skipped["drive"] = msg
                for name in [n for n in attached if n != "drive"]:
                    ok, msg = job_tools.available(name)
                    if not ok:
                        attached.remove(name)
                        tools_skipped[name] = msg
                launch_spec = {**launch_spec, "job_tools": attached, "drive_tools": "drive" in attached}
                if attached:
                    with_tools = folder / "prompt_with_tools.txt"
                    with_tools.write_text(job_tools.note(attached, spec["mode"]) + prompt_path.read_text(encoding="utf-8"), encoding="utf-8")
                    prompt_path = with_tools
                if spec["agent"] == "cursor":
                    drive_restore = job_tools.cursor_prepare(workdir, attached, spec["mode"])
                if drive_info:
                    json_write(folder / "drive_tools.json", drive_info)
                tools_info = {"attached": attached, **({"skipped": tools_skipped} if tools_skipped else {})}
                json_write(folder / "job_tools.json", tools_info)
            if spec.get("kind") == indago_job.KIND:
                indago_job.refuse_remote_host(spec)
            requested_host = spec.get("host") or "local"
            transport: remote_transport.LocalTransport | remote_transport.SshTransport = remote_transport.LocalTransport()
            actual_host = "local"
            if requested_host != "local":
                with contextlib.suppress(Exception):
                    if remote_host.status(root, requested_host).get("ready"):
                        transport = remote_transport.SshTransport(root, requested_host)
                        actual_host = requested_host
            if actual_host == "local":
                argv, feed = agent_args(spec["agent"], spec["mode"], spec["max_turns"],
                                        workdir, prompt_path, spec["model"], launch_spec)
                assert_cli_model_compatible(spec["agent"], spec["model"], argv[0])
            else:
                # Remote CLI paths/logins belong to that host. Building the task body here avoids
                # requiring the same CLI to be installed on AORUS and embeds ecology before SSH.
                argv = [spec["agent"]]
                feed = ecology_cold_entry.build_task_body(prompt_path.read_text(encoding="utf-8"), launch_spec).encode("utf-8")
            launch_doc: dict[str, Any] = {
                "command": [Path(argv[0]).name] + argv[1:], "cwd": str(workdir),
                "image_name": Path(argv[0]).name,
                "agent": spec["agent"], "mode": spec["mode"], "at": utc(),
                "host": actual_host, "requested_host": requested_host,
                "no_permission_bypass": True,
            }
            if os.name == "nt" and str(spec["agent"]).lower().startswith("codex"):
                shell = windows_shell.canonical_windows_shell()
                if shell:
                    launch_doc["codex_shell"] = shell
            runner_info = _runner_info(argv, actual_host, spec, launch_spec, prompt_path)
            launch_doc["runner"] = runner_info
            json_write(folder / "launch.json", launch_doc)
            # Phase 2 admission + the one permitted paid-dispatch claim, as close to the provider
            # call as the code allows (plan Part 2 §2.3). A no-op unless the gate is on; a refusal
            # raises here, so the subprocess below never starts and nothing is charged.
            def launched(pid: int) -> None:
                nonlocal agent_pid
                agent_pid = pid
                set_status(root, jid, "RUNNING", pid=agent_pid, started_at=started, supervisor_pid=os.getpid(),
                           worktree=worktree, git_branch=branch,
                           deadline_seconds=launch_spec["max_seconds"], host=actual_host)
            duration = min(spec["max_seconds"], max(0, float(spec.get("loop_deadline_at") or float("inf")) - time.time()))
            extra_env = {"AIYE_EXEC_JOB_ID": jid, "AIYE_EXEC_DEPTH": str(spec.get("depth", 0)),
                         **launch_agent_env(spec["agent"], spec["mode"], folder, safe_shell_prefixes, launch_spec)}
            if spec.get("kind") == indago_job.KIND:
                extra_env["PYTHONPATH"] = indago_job.pythonpath(indago_job.is_direct(spec, prompt_path)) + (
                    os.pathsep + extra_env["PYTHONPATH"] if extra_env.get("PYTHONPATH") else "")
                extra_env["PYTHONUTF8"] = "1"
            launch_kwargs = dict(argv=argv, feed=feed, workdir=workdir, folder=folder, max_seconds=duration,
                                 env=scrub_agent_secrets(spec["agent"], child_env({
                                     "AIYE_EXEC_JOB_ID": jid, "AIYE_EXEC_DEPTH": str(spec.get("depth", 0)),
                                     **launch_agent_env(spec["agent"], spec["mode"], folder, safe_shell_prefixes, launch_spec),
                                     **({"PYTHONPATH": indago_job.pythonpath(indago_job.is_direct(spec, prompt_path)),
                                         "INDAGO_PORT_HOME": str(indago_job.INDAGO_PORT),
                                         "PYTHONUTF8": "1"} if spec.get("kind") == indago_job.KIND else {})}, agent=spec["agent"]))
                                 | mai_opencode_env(spec["agent"], argv),
                                 on_start=launched, stop_tree=stop_tree)
            if idle_limit(spec):                        # only where configured: other launchers keep their exact signature
                launch_kwargs["idle_seconds"] = idle_limit(spec)
            if isinstance(transport, remote_transport.SshTransport):
                launch_kwargs.update(agent=spec["agent"], model=spec.get("model") or "")
            # Reserve before authorization; SESHAT remains the authority.
            budget_attempt = daily_token_cap.reserve_project_dispatch(
                root, jid, spec, actual_host=actual_host, route_kind="cli")
            try:
                seshat_admit_and_claim_dispatch(root, jid, spec)
            except Exception:
                daily_token_cap.cancel_project_dispatch(budget_attempt)
                raise
            daily_token_cap.claim_project_dispatch(budget_attempt)
            import job_token_cap                        # live token ceiling for metered CLIs (2026-12-09)
            cap_stop = job_token_cap.start(root, folder, spec, worktree) if isinstance(transport, remote_transport.LocalTransport) else None
            try:
                launched_result = remote_transport.launch_process(transport, **launch_kwargs)
            finally:
                if cap_stop:
                    cap_stop.set()
            agent_pid, exit_code = launched_result.pid, launched_result.exit_code
            status, reason = launched_result.status, launched_result.reason
            if status == "TIMED_OUT" and job_token_cap.reason(folder):
                reason = job_token_cap.reason(folder)
            if spec.get("kind") == indago_job.KIND:
                hunt_outcome = indago_job.interpret_run(folder, exit_code, status, spec)
                if status not in ("TIMED_OUT", "CANCELLED", "INTERRUPTED"):
                    status, reason = hunt_outcome["state"], hunt_outcome["reason"]
                    if status == "SUCCEEDED":
                        exit_code = 0
            # Claude stream-json is split here: sanitized events -> trace.jsonl, final result text -> stdout.log,
            # so diagnose/report stay text-compatible.
            with contextlib.suppress(Exception):
                trace_summary = turn_trace.finalize_job_stream(folder, spec["agent"], spec.get("max_turns"))
            if spec.get("loop_deadline_at") and time.time() >= float(spec["loop_deadline_at"]):
                status, reason = "TIMED_OUT", "plan repair total time budget exhausted"
    except drive_tools.DriveUnavailable as exc:
        reason, status = str(exc)[:800], "FAILED"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {str(exc)[:500]}"
        status = "FAILED"
    if drive_restore:
        drive_restore()          # the hub's .cursor/mcp.json overlay must not stay in the worktree (diff, snapshot)
    in_place_layout = None
    in_place_commit = None
    if spec.get("in_place") and spec.get("repo"):
        with contextlib.suppress(Exception):   # where did the agent put new files? soft report, never a failure
            in_place_layout = in_place.layout_report(git(Path(spec["repo"]), "status", "--porcelain", "--untracked-files=all", raw=True))
        # nothing valuable stays only in a working tree (owner 2026-12-07): commit it now; the lock is held until the push below
        in_place_commit = in_place.commit_all(str(spec["repo"]), jid, status, str(spec.get("ticket") or ""), git)
    diff = ""
    git_head = ""
    if worktree and spec.get("repo"):
        with contextlib.suppress(Exception):
            git_head = git(Path(worktree), "rev-parse", "HEAD")
            diff = git(Path(worktree), "status", "--short", raw=True)[:10000]
    scope_quarantine: list[str] = []
    if worktree and spec.get("loop_scope") and status == "SUCCEEDED" and spec.get("mode") == "code":
        try:
            changed = loop_changed_paths(Path(worktree), git_head_at_start)
            outside = loop_scope_violations(changed, spec["loop_scope"])
            if outside:
                status, reason = "FAILED", "LOOP_SCOPE_VIOLATION: " + ", ".join(outside[:10])
                scope_quarantine = list(outside)
        except Exception as exc:
            status, reason = "FAILED", f"LOOP_SCOPE_CHECK_FAILED: {type(exc).__name__}"
    if worktree and spec.get("path_scope") and spec.get("mode") == "code":
        try:
            changed = loop_changed_paths(Path(worktree), git_head_at_start)
            outside = loop_scope_violations(changed, spec["path_scope"])
            if outside:
                status = "FAILED"
                reason = "PATH_SCOPE_VIOLATION: " + ", ".join(outside[:10])
                scope_quarantine = list(outside)
        except Exception as exc:
            status, reason = "FAILED", f"PATH_SCOPE_CHECK_FAILED: {type(exc).__name__}"
    if worktree and spec.get("fix_scope") and status == "SUCCEEDED" and spec.get("mode") == "code":
        try:
            outside = loop_scope_violations(loop_changed_paths(Path(worktree), git_head_at_start), spec["fix_scope"])
            if outside:
                status = "FAILED"
                reason = "FIX_SCOPE_VIOLATION: automatic fix edited outside the order's paths: " + ", ".join(outside[:10])
                scope_quarantine = list(outside)
        except Exception as exc:  # noqa: BLE001
            status, reason = "FAILED", f"FIX_SCOPE_CHECK_FAILED: {type(exc).__name__}"
    # the hub's own handoff file is not work: it must neither count as a deliverable nor be snapshotted
    diff = chr(10).join(ln for ln in diff.splitlines() if not ln.rstrip().endswith(HANDOFF_FILE))
    # A native mini-agent can stop cleanly at its scoped turn ceiling while
    # leaving useful edits.  It exits non-zero, so it must not release
    # downstream jobs as a success, but its work must not be discarded.  The
    # provider trailer is line-anchored and stderr-only (diagnose.max_turns_stop),
    # avoiding snapshots for arbitrary model prose or ordinary agent errors.
    turn_stop = (diagnose.max_turns_stop(_tail(output), _tail(errors))
                 if status == "FAILED" and reason == "agent exited nonzero" else None)
    if turn_stop:
        reason = "max_turns: scoped agent turn budget exhausted; partial work preserved when present"
    # the provider's own quota refusal (class `limit`) cuts a job off mid-work just like a timeout: its edits must survive and be continued
    limit_stop = bool(status == "FAILED" and reason == "agent exited nonzero" and diagnose.limit_stop_line(_tail(output), _tail(errors)))
    # A scope violation is a FAILURE of the job, never of the work it did: the edits are real and the hub
    # keeps them (owner 2026-12-22, K12 'zero waste: never discard work, always repair on top'). The job
    # stays FAILED; the snapshot makes the work continuable and the receipt names the offending paths.
    scope_failed = bool(status == "FAILED" and str(reason).startswith(SCOPE_VIOLATION_PREFIXES))
    snapshot_sha = ""
    # A wall-clock timeout (default 3600 s) must not strand the agent's edits uncommitted either (the GPT fix job left
    # 458/217 lines with no commit, 2026-11-23): the snapshot sits on the job's isolated branch, TIMED_OUT stays a failure.
    # No failed or killed author may strand its edits uncommitted. The snapshot sits on the job's isolated
    # branch and is a continuation artifact, never a promotion of FAILED/TIMED_OUT/CANCELLED to success.
    if (worktree and spec.get("repo") and (status in ("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "INTERRUPTED") or turn_stop or limit_stop)
            and spec["mode"] == "code" and spec.get("allow_edits")
            and diff.strip() and not spec.get("in_place") and not branch_lease(spec)):
        # Lease jobs keep the agent's ordinary commits and any unfinished files exactly as-is;
        # Branch Manager archives unfinished work instead of manufacturing a Hub snapshot.
        snapshot_sha = (snapshot_commit(Path(worktree), jid, defer_hydra_publish=True)
                        if hydra_scoped_job(spec) else snapshot_commit(Path(worktree), jid))
        if snapshot_sha:
            git_head = snapshot_sha
    # after a snapshot the worktree is clean and HEAD has advanced: that is the committed clean artifact a dependent
    # (`--after`, ref @after) requires; the receipt still lists the pre-snapshot status so the report says what changed
    git_evidence = (diagnose.git_worktree_evidence(git_head_at_start, git_head, "" if snapshot_sha else diff)
                    if worktree and spec.get("repo") else None)
    if git_evidence is not None and long_minimax(spec):
        git_evidence.update(long_checkpoint_evidence(Path(worktree), git_head_at_start, git_head,
                                                      [spec["path_scope"], spec.get("loop_scope") or []]))
    # tests are run by the HUB (never taken on the agent's word), after the snapshot so the committed artifact stays clean
    tests_result = None
    if (spec.get("run_tests") and worktree and spec.get("repo") and status == "SUCCEEDED"
            and (spec.get("ref") != "@after" or spec.get("fix_for") or spec.get("loop_key")
                 or (str(spec.get("order_id") or "").startswith("pl-") and self_repair_enabled(root)))
            and git_evidence and git_evidence.get("has_code_deliverable")):
        try:
            tests_source = pipeline_tests_ref(
                spec, git_head_at_start,
                loop_repair=bool(spec.get("loop_key") or self_repair_enabled(root)))
            plan_ = pipeline.resolve_commands(Path(spec["repo"]), tests_source, Path(worktree))
            tests_result = pipeline.run_tests(plan_, Path(worktree), child_env({}), folder / "tests.log",
                                              deadline_at=spec.get("loop_deadline_at"))
            if spec.get("loop_key"):
                tested_head = git(Path(worktree), "rev-parse", "HEAD")
                tested_dirty = "\n".join(ln for ln in git(Path(worktree), "status", "--porcelain", raw=True).splitlines()
                                         if not ln.rstrip().endswith(HANDOFF_FILE)).strip()
                if tested_head != git_head or tested_dirty:
                    tests_result = {**tests_result, "verdict": "ERROR", "error": "tested tree changed after snapshot",
                                    "tested_head": tested_head, "tested_dirty": bool(tested_dirty)}
                else:
                    tests_result = {**tests_result, "tested_head": tested_head, "tested_dirty": False}
        except Exception as exc:  # noqa: BLE001 - a test runner failure is reported, it does not turn the job into a crash
            tests_result = {"verdict": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:200]}", "verified_by_hub": True,
                            "commands": [], "refused": []}
        event(root, "TESTS_RUN", jid, verdict=tests_result["verdict"])
    ended = utc()
    seconds = (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds()
    diag = finalize_accounting(folder, spec, status, exit_code, seconds, git_evidence=git_evidence,
                               trace=trace_summary)
    with contextlib.suppress(Exception):
        provider_outage.note_job_end(spec.get("agent"), diag, reason)   # event-driven outage watch: no polling of job folders
    if diag and diag.get("class") in ("transient_network", "agent_error", "timeout") and spec.get("agent") in reachability.endpoints():
        reachability.check_now(root, spec["agent"], on_change=provider_change(root))
    elif (diag and diag.get("class") in ("agent_error", "quota", "rate_limit") and spec.get("agent") in dict(reachability.plan_probes())
          and reachability.PLAN_FAILURE.search(str(diag.get("evidence") or ""))):
        # owner 2026-11-09: the plan lapsed (Cursor -> Free). Ignore the provider; the hourly plan probe puts it back when it is paid again.
        reachability.mark_plan_unavailable(root, spec["agent"], str(diag.get("evidence"))[:150], on_change=provider_change(root))
    # HUB-DELIVERED-STATUS-001 (owner 2026-10-20): a job whose only problem is that the worker could not run
    # shell commands (tests/commit) must not end FAILED when the hub snapshot-committed real work and the hub's
    # own tests either passed or did not apply. The job stands as DELIVERED_UNVERIFIED, not reviewed/tested by
    # a human, but not thrown away either (jx-5d98273b1cc6, jx-e0f78b13c315: both were real work filed FAILED).
    if (diag and diag.get("class") == "needs_approval" and delivered_status_enabled()
            and (git_evidence or {}).get("has_code_deliverable")
            and (tests_result is None or tests_result.get("verdict") in ("PASS", "NO_TESTS_DECLARED"))):
        diag["quality"] = "DELIVERED_UNVERIFIED"
        diag["autorepair"] = "none"
    elif not hunt_outcome and diag and diag.get("class") in ("no_code_deliverable", "suspect_empty", "model_decline",
                                        "safety_denial", "sandbox_block", "needs_approval"):
        status = "FAILED"
        reason = str(diag.get("class")) + ": " + str(diag.get("explanation", ""))[:420]
    # An expected output that does not exist (or is empty) means the job did not
    # deliver: exit 0 is not enough. The receipt names the missing artifacts.
    missing_outputs = organ_jobs.missing_expected_outputs(spec, folder, worktree) if status == "SUCCEEDED" else []
    if missing_outputs:
        status, reason = "FAILED", "NO_DELIVERABLE: missing " + ", ".join(missing_outputs)
    # The judge step (no model): files and headings the CALLER declared mandatory. A miss fails the job like any failed
    # parent, so `--after` dependents are cancelled; there is no provider retry (the agent finished, the result is incomplete).
    missing_required: list[str] = []
    if status == "SUCCEEDED":
        answer_full = ""
        with contextlib.suppress(OSError):
            answer_full = (folder / "stdout.log").read_bytes()[:2_000_000].decode("utf-8", errors="replace")
        try:
            missing_required = completion_contract.missing_required(spec, folder, worktree, answer_full)
        except Exception as exc:  # noqa: BLE001 - a broken judge must say so, not pass the job silently
            missing_required = [f"judge-error:{type(exc).__name__}"]
        if missing_required:
            status, reason = "FAILED", completion_contract.missing_reason(missing_required)
    # A normal exit with missing declared deliverables is not completion.
    # Only an opted-in scoped MiniMax job may continue from a proven checkpoint.
    if long_minimax(spec) and (missing_outputs or missing_required) and not diag:
        missing = [*missing_outputs, *missing_required]
        if not any(str(x).startswith("judge-error:") for x in missing):
            diag = {"class": "incomplete_checkpoint", "outcome": "resumable_stop",
                    "explanation": "Declared deliverables are incomplete.",
                    "fix": "Continue from committed progress and produce missing deliverables.",
                    "autorepair": "retry_same", "evidence": ", ".join(map(str, missing))[:300],
                    "agent": spec["agent"], "model": spec.get("model", "")}
    limit_detail = diag["evidence"] if diag and diag["class"] == "limit" else None
    test_evidence = {"ran": False, "note": "executor does not auto-run project tests"}
    if spec.get("mode") == "code" and status == "SUCCEEDED" and worktree:
        test_evidence["note"] = "agent may have run tests; no harness proof in receipt"
    if tests_result:
        test_evidence = {"ran": True, "verdict": tests_result["verdict"], "verified_by_hub": True}
    in_place_publish = None
    if spec.get("in_place") and spec.get("repo"):
        tv = (tests_result or {}).get("verdict")
        in_place_publish = dict(in_place_commit or {})
        if status == "SUCCEEDED" and tv not in ("FAIL", "ERROR"):
            in_place_publish.update(in_place.push_current(str(spec["repo"])))          # fast-forward only, never forced
        else:
            in_place_publish.update(pushed=False, error=f"not pushed: job {status}" + (f", hub tests {tv}" if tv in ("FAIL", "ERROR") else "") + " (the commit stays in the project folder)")
        in_place.release(root, str(spec["repo"]), jid)
    prompt_chars = len((folder / "prompt.txt").read_text(encoding="utf-8")) if (folder / "prompt.txt").exists() else 0
    out_tail = _tail(folder / "stdout.log")
    quality = (hunt_outcome or {}).get("quality") or (diag or {}).get("quality")
    if status == "SUCCEEDED" and spec.get("mode") == "code" and git_evidence and git_evidence.get("has_code_deliverable"):
        quality = quality or "UNREVIEWED"
    if tests_result and tests_result["verdict"] == "FAIL":
        quality = "TESTS_FAILED"
    if status == "SUCCEEDED" and spec.get("mode") == "audit" and not quality:
        quality = diagnose.audit_completion_quality(prompt_chars, out_tail) or quality
    outcome = report.outcome(spec["mode"], bool(spec.get("allow_edits")), bool(spec.get("repo")), diff,
                             git_head_at_start, git_head, git, worktree, len(out_tail), snapshot_sha)
    if scope_quarantine:
        # the paths the agent touched outside its scope: named in the receipt so the caller can widen the
        # scope for the continuation instead of losing the work (K12, owner 2026-12-22)
        outcome["scope_quarantine"] = sorted(set(scope_quarantine))[:100]
    if hunt_outcome:
        outcome = {**outcome, **{key: hunt_outcome.get(key) for key in
                    ("hunt_id", "evidence", "reason_codes", "quality", "degradations", "models_used", "fulltext")}}
        if "forest" in hunt_outcome:
            outcome["forest"] = hunt_outcome["forest"]
    receipt = {
        "schema": "AIYE_LOCAL_EXEC_RECEIPT_v0.1", "job_id": jid, "outcome": outcome, "tests": tests_result,
        **({"drive_tools": drive_info} if drive_info else {}),      # only jobs that touched Google Drive (receipt shape unchanged otherwise)
        **({"runner": runner_info} if runner_info else {}),          # direct_run vs CLI, and why a direct-eligible job went to the CLI
        **({"tools": tools_info} if tools_info and (tools_info.get("attached") or tools_info.get("skipped")) else {}),  # job tools the agent got (job_tools.json); absent when none
        "usage_tokens": (int(re.sub(r"\D", "", match.group(1))) if
                         (match := _TOKENS_RE.search(_tail(folder / "stderr.log") + "\n" + _tail(folder / "stdout.log"))) and
                         re.sub(r"\D", "", match.group(1)) else None),
        "order_id": spec.get("order_id"), "step_id": spec.get("step_id"),
        "limit_hit": limit_detail, "attempt": spec.get("attempt", 1), "retry_of": spec.get("retry_of"),
        "diagnosis": diag, "quality": quality,
        "git_evidence": git_evidence,
        "code_deliverable": (git_evidence or {}).get("has_code_deliverable") if git_evidence else None,
        **({"scope_quarantine": outcome["scope_quarantine"]} if scope_quarantine else {}),
        # Owner grants (allow_commands) are tracked separately in spec.json; this is only the automatic
        # code-mode defaults (HUB-SAFE-SHELL-001), recorded here so a receipt shows exactly what a job could run.
        "safe_shell": {"enabled": command_grants.safe_shell_enabled(), "prefixes": safe_shell_prefixes,
                       "task_preflight_commands": task_preflight_commands}
        if spec.get("mode") == "code" else None,
        "agent": spec["agent"], "mode": spec["mode"], "model": spec.get("model", ""),
        "host": actual_host if "actual_host" in locals() else "local",
        "model_tier": spec.get("model_tier"), "model_source": spec.get("model_source"),
        "role": spec.get("role"), "role_source": spec.get("role_source"), "ticket": spec.get("ticket"),
        "repo": spec.get("repo"), "repo_state": spec.get("repo_state"),
        "path_scope": spec.get("path_scope"),
        "base_ref": spec.get("base_ref"), "base_sha": spec.get("base_sha"),
        "base_ref_source": spec.get("base_ref_source"),
        "experiment": spec.get("experiment"), "after": spec.get("after"), "advice": spec.get("advice"),
        "order_reason": spec.get("order_reason"), "order_reason_note": spec.get("order_reason_note"), "order_source": spec.get("order_source"),
        "decision_id": spec.get("decision_id"),
        "routing": spec.get("routing"),
        "prompt_sha256": spec["prompt_sha256"], "client": spec["client"],
        "started_at": started, "ended_at": utc(), "state": status,
        "exit_code": exit_code, "reason": reason, "pid": agent_pid,
        "workspace": worktree, "git_branch": branch, "git_head": git_head,
        "git_status_short": diff, "stdout": str(output), "stderr": str(errors),
        "production_mutation_authorized": False, "merge_authorized": False,
        "semantic_acceptance_authorized": False,
        "ecology_preflight": json_read(folder / "ecology_preflight.json")
        if (folder / "ecology_preflight.json").exists() else spec.get("ecology_preflight"),
        "publish": ecology_preflight.publish_status(),
        "test_evidence": test_evidence,
        "error_class": (diag or {}).get("class") if diag else ("preflight" if "preflight BLOCKED" in reason else ("NO_DELIVERABLE" if missing_outputs else (completion_contract.MISSING_CODE if missing_required else None))),
        "missing_outputs": missing_outputs or None,
        **({"required_artifacts": spec.get("required_artifacts"), "required_sections": spec.get("required_sections"),
            "missing_required": missing_required or None}
           if (spec.get("required_artifacts") or spec.get("required_sections")) else {}),
        **_effort_receipt(spec, folder),
        "organ": json_read_safe(folder / "organ_result.json") if (folder / "organ_result.json").exists() else None,
    }
    if spec.get("in_place"):          # only an in-place job carries these keys (the receipt key set of ordinary jobs is golden)
        receipt["in_place"] = True
        receipt["in_place_layout"] = in_place_layout
        receipt["in_place_publish"] = in_place_publish
    if spec.get("swarm_member"):      # only a swarm-lane job carries these keys (the receipt key set of ordinary jobs is golden)
        receipt["swarm_lane"] = spec.get("swarm_lane")
        receipt["review_quality"] = spec.get("review_quality")
    if hunt_outcome:
        receipt["indago_hunt"] = {k: hunt_outcome.get(k) for k in
            ("hunt_id", "quality", "evidence", "reason_codes", "degradations", "models_used", "fulltext")}
        if "forest" in hunt_outcome:
            receipt["indago_hunt"]["forest"] = hunt_outcome["forest"]
        receipt["quality"] = hunt_outcome.get("quality") or receipt.get("quality")
    if spec["agent"] == "claude":
        receipt.update({
            "turns_used": (trace_summary or {}).get("turns_used"),
            "max_turns": spec.get("max_turns"),
            "tool_counts": (trace_summary or {}).get("tool_counts") or {},
            "edits_count": (trace_summary or {}).get("edits_count") or 0,
            "tests_run_count": (trace_summary or {}).get("tests_run_count") or 0,
            "loop_suspect": bool((trace_summary or {}).get("loop_suspect")),
            "loop_pattern": (trace_summary or {}).get("loop_pattern"),
        })
    json_write(folder / "receipt.json", receipt)
    # Fixture/alternate roots must not make ordinary hub tests read a real CLI store.
    if root.resolve() == DEFAULT_ROOT.resolve() and os.environ.get("AIYE_JOB_ATTRIBUTION", "on").lower() != "off":
        with contextlib.suppress(Exception):  # telemetry cannot fail a job
            receipt["tokens"] = job_attribution.usage_for_job(root, jid) or {"input": 0, "output": 0, "cache": 0, "source": "unknown", "provenance": []}
            json_write(folder / "receipt.json", receipt)
    usage = ((outcome.get("forest") or {}).get("stats") or {}).get("usage") or {}
    if usage.get("metered") and (receipt.get("tokens") or {}).get("source", "unknown") == "unknown":
        receipt["tokens"] = {"input": usage["input"], "output": usage["output"], "cache": 0,
                             "source": "forest.calls.jsonl", "provenance": ["indago_result.json"]}
        json_write(folder / "receipt.json", receipt)
    with contextlib.suppress(Exception):  # the report is evidence for humans; it must never break a job
        receipt["report_path"] = str(report.write_report(folder, spec, receipt, out_tail))
        json_write(folder / "receipt.json", receipt)
    # receipt.json has stopped changing (base, token attribution, report path): only now may
    # the issuer re-read and sign it. Fail-soft -- it can never damage a finished job.
    seshat_issue_terminal(root, jid)
    try:
        budget_settlement = daily_token_cap.settle_project_dispatch(budget_attempt)
        if budget_settlement is not None:
            event(root, "PROJECT_BUDGET_SETTLEMENT", jid, result=budget_settlement)
    except Exception as exc:
        # Preserve the original receipt and retain unresolved claims on failure.
        event(root, "PROJECT_BUDGET_SETTLEMENT_FAILED", jid, error_type=type(exc).__name__)
    if status == "SUCCEEDED" and tests_result and tests_result.get("verdict") == "FAIL":
        try:
            fix_changed: list[str] = []
            if worktree and git_head_at_start:
                with contextlib.suppress(Exception):
                    fix_changed = [e[3:] for e in loop_changed_paths(Path(worktree), git_head_at_start) if len(e) > 3 and e[3:] != HANDOFF_FILE]
            fix_id = pipeline.spawn_fix(root, spec, jid, tests_result, lambda r, raw_: submit(r, raw_, internal=True), json_read_safe, json_write,
                                        changed_paths=fix_changed)
            if fix_id:
                event(root, "FIX_CYCLE", jid, fix_job=fix_id, left=int(spec.get("fix_cycles_left") or 0) - 1)
        except Exception as exc:  # noqa: BLE001 - a failed fix attempt leaves the plain TESTS_FAILED result
            event(root, "FIX_CYCLE_FAILED", jid, error_type=type(exc).__name__, error=str(exc)[:160])
    elif status == "SUCCEEDED" and tests_result:
        pipeline.clear_rework_test_failure(root, spec, tests_result, json_read_safe, json_write)
    if diag:
        with contextlib.suppress(Exception):      # the provider's own failure (network/auth) benches it for later jobs; the retry below then avoids it too
            trig = provider_cooldown.trigger(diag)
            if trig and spec.get("agent") in PROVIDERS:
                rec_ = provider_cooldown.mark(root, spec["agent"], trig[1], jid, trig[0])
                diag = {**diag, "cooldown_until": rec_["until_ts"], "cooldown_reason": rec_["reason"]}
                event(root, "PROVIDER_COOLDOWN", jid, provider=spec["agent"], until_ts=rec_["until_ts"], reason=rec_["reason"])
        json_write(folder / "diagnosis.json", diag)
        event(root, "DIAGNOSIS", jid, diagnosis=diag["class"], autorepair=diag["autorepair"], agent=spec["agent"])
        try:
            cid = evolution_cycle.observe(root, jid, spec, diag)
            if cid:
                event(root, "EVOLUTION_OBSERVED", jid, case_id=cid)
        except Exception as exc:  # evolution telemetry must not block job receipts
            event(root, "EVOLUTION_CAPTURE_FAILED", jid, error_type=type(exc).__name__)
    if spec["agent"] in spendcap.PROVIDER_ID:
        with contextlib.suppress(Exception):         # the hub's own cost estimate for a paid agent: re-add it after every job (see spendcap.py)
            rec_ = spendcap.refresh(root, spec["agent"])
            if rec_:
                event(root, "SPEND_CAP", jid, agent=spec["agent"], spent_usd=rec_.get("spent_usd"), cap_usd=rec_.get("cap_usd"))
    set_status(root, jid, status, exit_code=exit_code, reason=reason, receipt=str(folder / "receipt.json"),
               **({"diagnosis": diag["class"], "quality": diag.get("quality")} if diag else {}))
    if loop_engine.loops_enabled():
        try:
            loop_adapters.review_terminal(root, jid, spec, status, lambda r, raw_: submit(r, raw_, internal=True), event)
            loop_adapters.verifier_terminal(root, jid, spec, status, event)
        except Exception as exc:  # keep the receipt and surface the loop failure for the owner
            event(root, "LOOP_ADAPTER_FAILED", jid, error_type=type(exc).__name__, error=str(exc)[:240])
    # LOCAL-ONLY evidence manifest. Any success without a separately
    # reviewed, source-bound result remains AWAITING_SEMANTIC_REVIEW.
    # Publication generation never calls an external API or grants approval.
    try:
        manifest = publication_manifest.generate(root, jid)
        event(root, "PUBLICATION_MANIFEST", jid,
              publication_status=manifest["publication_status"],
              semantic_verdict=manifest["semantic_acceptance"]["status"])
    except (ValueError, OSError) as exc:
        event(root, "PUBLICATION_MANIFEST_FAILED", jid, reason=str(exc)[:240])
    retry_id = autorepair(root, jid, folder, spec, diag) if diag else None
    json_write(folder / "continuation.json",
               {"settled": True, "retry_job": retry_id, "source_job": jid, "at": utc()})
    if diag and not retry_id and not long_minimax(spec):
        try:
            salvaged = pipeline.maybe_salvage_replan(
                root, spec, jid, status, diag, worktree, diff,
                submit=lambda r, raw_: submit(r, raw_, internal=True),
                # a resumable max_turns stop was already snapshotted at settle (snapshot_sha): reuse it
                snapshot_fn=((lambda _wt, _jid: snapshot_sha) if snapshot_sha else
                             (lambda wt, job: snapshot_commit(wt, job, defer_hydra_publish=True))
                             if hydra_scoped_job(spec) else snapshot_commit), child_env=child_env,
                event=event, read_json=json_read_safe, write_json=json_write)
            if salvaged:
                receipt = json_read_safe(folder / "receipt.json") or {}
                receipt["report_path"] = str(report.write_report(folder, spec, receipt, _tail(folder / "stdout.log")))
                json_write(folder / "receipt.json", receipt)
        except Exception as exc:  # noqa: BLE001 - salvage must not hide the author's receipt
            event(root, "ORDER_SALVAGE_FAILED", jid, error=f"{type(exc).__name__}: {str(exc)[:160]}")
    if str(spec.get("order_id") or "").startswith("pl-"):
        _safe_plan_tick(root)
    if status != "SUCCEEDED" and not retry_id:
        cascade_cancel(root, jid)
    cleanup_audit_worktree(root, spec, worktree)


def _effort_receipt(spec: dict[str, Any], folder: Path) -> dict[str, Any]:
    """Requested and applied reasoning effort for the receipt. Nothing requested = no fields (the CLI default ran)."""
    if not spec.get("effort"):
        return {}
    rec = json_read_safe(folder / "effort.json", {}) or {}
    applied = rec.get("applied")
    return {"effort_requested": spec["effort"], "effort_applied": bool(applied), "effort_applied_value": applied,
            "effort_note": rec.get("reason") or (None if applied else "agent did not start (no effort recorded)")}


def cascade_cancel(root: Path, parent: str) -> list[str]:
    """A parent that will never read its children's results stops them too."""
    stopped = []
    for folder in (root / "jobs").glob("jx-*"):
        sp, st = folder / "spec.json", folder / "status.json"
        if not (sp.exists() and st.exists()):
            continue
        if (json_read_safe(sp, {}) or {}).get("parent") == parent and (json_read_safe(st, {}) or {}).get("state") in ("QUEUED", "RUNNING"):
            (folder / "cancel.request").write_text(utc(), encoding="utf-8")
            stopped.append(folder.name)
    if stopped:
        event(root, "CASCADE_CANCEL", parent, children=stopped)
    return stopped


MAX_ATTEMPTS = 3
RETRY_CHAIN_FIELDS = ("effort", "required_artifacts", "required_sections", "order_id", "step_id", "run_tests", "needs_tests_pass", "fix_for", "fix_cycles_left", "review_rework_fix", "tests_ref", "context_from_after",
                      "also_after", "goal_doc", "goal_refs", "drive_tools", "tools", "allow_missing_sources", "outcome", "urgency", "deliver_by", "loop_deadline_at",
                      "path_scope", "expected_outputs", "loop_scope", "loop_token_budget")
_TOKENS_RE = re.compile(r"tokens used\s*[:\n]?\s*([\d\s ,]{1,15})", re.IGNORECASE)


def _tail(path: Path, chars: int = 6000) -> str:
    if not path.exists():
        return ""
    data = path.read_bytes()[-chars * 4:]
    return data.decode("utf-8", errors="replace")[-chars:]


def gemini_accounting(root: Path, spec: dict[str, Any], seconds: float) -> None:
    """Ledger rows of a Gemini job: gemini_run.py wrote one direct_usage.jsonl row per key that worked (`agent` = the ledger provider of that key) and
    named in `limit_hit` the keys the API refused for quota. Each row becomes ONE usage row (deduplicated by job ref); a refused key is marked limited.
    A job that died before the wrapper wrote anything (CLI missing) is booked as a zero row on key 1, like any other agent."""
    import direct_usage
    jid = spec["job_id"]
    rows = [r for r in direct_usage.read_rows(root) if r.get("job") == jid]
    if not rows:
        direct_usage.record_once("gemini", 0, jid, source="aiye-executor", model=spec.get("model", ""), seconds=seconds)
        return
    for row in rows:
        provider = str(row.get("agent") or "gemini")
        if provider not in gemini_run.LEDGER_PROVIDERS:
            provider = "gemini"
        if not direct_usage.usage_already_recorded(provider, jid):
            budget.record_usage(provider, tokens=direct_usage.total_tokens(row), requests=max(1, int(row.get("requests") or 1)), ref=jid,
                                source="gemini_run", model=str(row.get("model") or spec.get("model") or ""), seconds=float(row.get("seconds") or seconds or 0))
        for limited in row.get("limit_hit") or []:
            if limited in gemini_run.LEDGER_PROVIDERS:
                budget.record_limit_hit(limited, "Gemini API refused the key: RESOURCE_EXHAUSTED (free quota)", ref=jid)


def finalize_accounting(folder: Path, spec: dict[str, Any], status: str, exit_code: int | None,
                        seconds: float, git_evidence: dict[str, Any] | None = None,
                        trace: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Record this job's consumption per model and return its diagnosis (None = healthy).

    A limit refusal also marks the provider exhausted in the budget ledger.
    """
    out, err = _tail(folder / "stdout.log"), _tail(folder / "stderr.log")
    m = _TOKENS_RE.search(err + "\n" + out)
    digits = re.sub(r"\D", "", m.group(1)) if m else ""
    with contextlib.suppress(Exception):
        import direct_usage
        provider = budget_key_of(spec["agent"], spec.get("model") or "")
        measured = direct_usage.tokens_for_job(folder.parent.parent, spec["job_id"])
        if spec["agent"] == "gemini":
            gemini_accounting(folder.parent.parent, spec, seconds)        # one ledger row per KEY used (provider gemini / gemini_2), exact tokens
        else:
            if measured:
                tokens_n, source = measured["input"] + measured["output"] + measured["cache"], "direct_usage"
            else:
                tokens_n, source = (int(digits) if digits else 0), "aiye-executor"
            direct_usage.record_once(provider, tokens_n, spec["job_id"], source=source,
                                     model=spec.get("model", ""), seconds=seconds)
    prompt_file = folder / "prompt.txt"
    prompt_body = prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else ""
    prompt_chars = len(prompt_body)
    diag = diagnose.classify(spec, status, exit_code, out, err, seconds, prompt_chars,
                             git_evidence=git_evidence, trace=trace, prompt_text=prompt_body)
    if diag and diag["class"] == "limit":
        with contextlib.suppress(Exception):
            budget.record_limit_hit(budget_key_of(spec["agent"], spec.get("model") or ""), diag["evidence"],
                                    resets_at=diag.get("resets_at"), ref=spec["job_id"])
    return diag


def continuation_head(spec: dict[str, Any], folder: Path, diag: dict[str, Any], attempt: int) -> str | None:
    """A code job that ran out of time (wall clock or idle) OR whose provider ran out of quota (class `limit`, owner 2026-12-03: jx-4bf2e2ba9d70, MiniMax
    Token Plan 2056) but left committed work: the sha to CONTINUE from, else None. Instead of starting over (which re-spends the whole cost: 56% of MiniMax
    tokens went into timed-out jobs) or leaving good commits stranded (RETRY_GATED preserve_existing_work_product), the retry checks out that commit and is
    told to finish the rest. This includes order authors: autorepair runs BEFORE their salvage/replan fallback,
    so excluding them here restarted a retry from the original base despite a durable snapshot.
    Exhausted retries and max_turns stops still use the order salvage path; kill switch AIYE_CONTINUE_FROM_SNAPSHOT=off."""
    if os.environ.get("AIYE_CONTINUE_FROM_SNAPSHOT", "on").strip().lower() in ("off", "0", "false", "no"):
        return None
    long = long_minimax(spec)
    allowed = ("timeout", "max_turns", "incomplete_checkpoint") if long else ("timeout", "limit")
    if (diag.get("class") not in allowed or spec.get("mode") != "code" or not spec.get("repo") or spec.get("in_place")
            or (folder / "cancel.request").exists() or attempt >= MAX_ATTEMPTS):
        return None
    deadline = spec.get("loop_deadline_at")
    if deadline and (not long or float(deadline) <= time.time()):
        return None
    receipt = json_read_safe(folder / "receipt.json", {}) or {}
    outcome = receipt.get("outcome") or {}
    head = str(receipt.get("git_head") or "")
    if isinstance(outcome, dict) and outcome.get("evidence") in ("COMMITTED_BY_HUB", "COMMITTED") and re.fullmatch(r"[0-9a-f]{40,64}", head):
        if long:
            # No log-volume heuristics: only a new, clean, scoped Git artifact.
            ev = receipt.get("git_evidence") or {}
            if (not ev.get("committed_delta") or not ev.get("checkpoint_scope_ok") or ev.get("working_tree_dirty")
                    or head == receipt.get("base_sha") or head == spec.get("base_sha")
                    or str(receipt.get("reason") or "").startswith(("PATH_SCOPE_", "LOOP_SCOPE_"))):
                return None
        return head
    return None


VERIFY_ONLY_PURPOSE = re.compile(
    r"^\s*(?:run|re-?run|verify|validate|check|review|independently review|audit|reproduce|confirm)\b", re.IGNORECASE)
VERIFY_ONLY_ANSWER_CHARS = 1500


def verify_only_report_delivered(spec: dict[str, Any], folder: Path, diag: dict[str, Any]) -> bool:
    """A job whose stated purpose is to run/verify/review (nothing to edit) and whose worker returned a substantial
    written report is DONE even though the worktree is unchanged. Retrying it on another provider only repeats the whole
    run (TRM-R49-W52-9B2575D-EXACT-ACCEPTANCE 2026-12-02: three providers ran the same CI three times, each correctly
    reporting the same missing .rt/ precondition). The job stays FAILED (no engineering deliverable); only the retry is gated."""
    if diag.get("class") != "no_code_deliverable":
        return False
    if not VERIFY_ONLY_PURPOSE.search(str(spec.get("purpose") or "")):
        return False
    try:
        text = (folder / "stdout.log").read_bytes()[:2_000_000].decode("utf-8", errors="replace")
    except OSError:
        return False
    return len(diagnose.strip_reasoning(text).strip()) >= VERIFY_ONLY_ANSWER_CHARS


def web_chat_human_stop(folder: Path, spec: dict[str, Any]) -> bool:
    """True when a web chat agent ended on its own `HUMAN:` line (chat_web.py / gemini_web.py)."""
    agent = str(spec.get("agent") or "")
    if agent not in WEB_CHAT_AGENTS:
        return False
    try:
        return f"HUMAN: {agent} " in (folder / "stderr.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def autorepair(root: Path, jid: str, folder: Path, spec: dict[str, Any], diag: dict[str, Any]) -> str | None:
    """Bounded executor-local recovery. Refusal evidence never grants global policy authority.

    Different independently eligible carriers may retry technical/model-availability failures.
    Host sandbox, authorization and safety gates remain explicit and never bypassed.

    An unsettled SESHAT paid dispatch outranks every verdict below: when the gate is on and
    this job may already have been charged without leaving a receipt, no amount of
    "retry_same" makes a second paid call safe.
    """
    if diag.get("quality") == "DELIVERED_UNVERIFIED":
        return None       # the job succeeded (HUB-DELIVERED-STATUS-001): nothing to repair, no gate event to log
    if spec.get("external_transport") == "SWARM" or (
            spec.get("kind") == indago_job.KIND and spec.get("ticket") == "INDAGO-SWARM-HUNT-001"):
        # Only the keeper can spend another round. A generic continuation would
        # lose the card binding or turn a typed Indago case into a bare query.
        event(root, "RETRY_GATED", jid, reason_code="swarm_keeper_owns_retry",
              diagnosis=diag.get("class", ""))
        return None
    if spec.get("client") == bugreports.DOCTOR_CLIENT:
        # the bug doctor never makes a doctor and is never retried by the hub: its own two attempts are inside `doctor review`
        event(root, "RETRY_GATED", jid, reason_code="doctor_single_job_per_attempt", diagnosis=diag.get("class", ""))
        return None
    if (spec.get("client") == evolution_cycle.CLIENT
            and evolution_cycle.load_limits().get("evolution_jobs_skip_autorepair", True)):
        event(root, "RETRY_GATED", jid, reason_code="evolution_single_job_per_attempt",
              diagnosis=diag.get("class", ""))
        return None
    ambiguous = seshat_unreconciled_dispatch(root, jid, spec)
    if ambiguous:
        event(root, "RETRY_GATED", jid, reason_code="seshat_ambiguous_paid_dispatch", detail=ambiguous)
        return None
    if verify_only_report_delivered(spec, folder, diag):
        event(root, "RETRY_GATED", jid, reason_code="verify_only_report_delivered", diagnosis=diag.get("class", ""))
        return None
    verdict = diag.get("autorepair", "none")
    attempt = int(spec.get("attempt", 1))
    cls = diag.get("class", "")
    # A job the router sent to a SAMPLED provider (profile sampling, owner's rule) is an experiment: when it fails, the real work must still get through
    # (owner 2026-10-14: if sending to TyumGU ends in a fall instead of a handover, the hub is at fault). So its failure never uses up an attempt of the
    # real task, never ends in 'none'/'retry_same' (the sampled provider is avoided), and is retried even when the attempts are otherwise spent.
    sampled = (spec.get("routing") or {}).get("decision") == "SAMPLE"
    if not sampled and web_chat_human_stop(folder, spec):
        # a captcha / limit / missing login of a web chat waits for a person: every retry is one more automated send to that site (z.ai, 2026-12-23)
        event(root, "RETRY_GATED", jid, reason_code="web_chat_human_stop", diagnosis=cls)
        return None
    if (cls in ("safety_denial", "sandbox_block", "needs_approval", "workspace_trust", "auth")
            or diag.get("outcome") in ("safety_denial", "authorization_restriction", "sandbox_block")
            or spec.get("sensitive") or spec.get("experiment")):
        event(root, "RETRY_GATED", jid, reason_code="authorization_or_explicit_carrier_constraint",
              diagnosis=cls)
        return None
    if not sampled and spec.get("agent_locked") and verdict == "retry_next_provider" and provider_cooldown.trigger(diag):
        # the caller named this provider and it failed for its own reasons (network/auth): another provider is not what was asked for -> HUMAN
        event(root, "RETRY_GATED", jid, reason_code="explicit_agent_provider_failed", diagnosis=cls)
        return None
    if sampled and verdict in ("none", "retry_same"):
        verdict = "retry_next_provider"
    # A locked named agent is a caller choice, not a router pick. agent_error is
    # the catch-all for unknown nonzero exits; hopping it to agent=auto rewrites
    # that choice the same way a pin/share rewrite would. Limit/quota and SAMPLE
    # handover still change provider.
    if (not sampled and spec.get("agent_locked") and cls == "agent_error"
            and verdict == "retry_next_provider"):
        verdict = "retry_same"
    moved_model: str | None = None
    if cls == "model_unavailable":
        # the provider dropped the model: remember it, then prefer another live model of the SAME provider; only a provider with nothing left hands over
        with contextlib.suppress(Exception):
            provider_catalog.record_rejected(root, spec["agent"], str(spec.get("model") or ""))
            moved_model = provider_catalog.substitute(
                root, spec["agent"], str(spec.get("model") or ""), str(spec.get("model_tier") or ""),
                (json_read(MODEL_TIERS).get("catalog_fallbacks") or {}).get(spec["agent"]))
        verdict = "retry_same" if moved_model else "retry_next_provider"
        event(root, "MODEL_UNAVAILABLE", jid, agent=spec["agent"], model=spec.get("model"), moved_to=moved_model, via=verdict)
    # Preserve an order author's explicit no-retry verdict: its snapshot belongs to the salvage/replan
    # fallback, rather than buying extra same-prompt attempts just because continuation became possible.
    long = long_minimax(spec)
    if long:
        continued_from = None if sampled else continuation_head(spec, folder, diag, attempt)
        if not continued_from:
            event(root, "RETRY_GATED", jid, reason_code="long_minimax_no_safe_checkpoint",
                  diagnosis=cls)
            return None
    else:
        if diagnose.salvageable(diag, spec) and verdict == "none":
            return None
        continued_from = None if sampled else continuation_head(spec, folder, diag, attempt)
    if continued_from:
        # a timeout: the same agent finishes from its own snapshot; a provider quota refusal: the SAME provider cannot, the next one continues
        verdict = "retry_same" if long or cls == "timeout" else "retry_next_provider"
    if verdict == "human" or (verdict == "none" and not sampled) or (attempt >= MAX_ATTEMPTS and not sampled):
        return None
    if verdict not in ("retry_same", "retry_next_provider"):
        return None
    # Coding retries may move to another provider, but never above that provider's ceiling.
    receipt_file = folder / "receipt.json"
    if receipt_file.exists():
        receipt = json_read(receipt_file)
        outcome = receipt.get("outcome") or {}
        # A timeout is the one failure where unfinished edits are not a delivered work product: the retry runs in a NEW worktree and the old one
        # stays untouched for humans (B20 m8, 2026-10-14: 239 uncommitted lines from a model that looped until the wall clock). Commits still gate.
        protected = ("COMMITTED", "COMMITTED_BY_HUB") if cls == "timeout" else ("UNCOMMITTED_CHANGES", "COMMITTED", "COMMITTED_BY_HUB")
        # A SAMPLE job is an experiment: its partial work stays on its own job branch/worktree for inspection, but the real task must still be handed
        # to another provider. The replacement starts from the ORIGINAL ref (base below uses spec ref/ref_sha, never the sampled job's branch).
        if sampled and isinstance(outcome, dict) and outcome.get("evidence") in ("UNCOMMITTED_CHANGES", "COMMITTED", "COMMITTED_BY_HUB"):
            event(root, "SAMPLE_PARTIAL_WORK_KEPT", jid, evidence=outcome.get("evidence"), workspace=receipt.get("workspace"))
        elif not continued_from and isinstance(outcome, dict) and outcome.get("evidence") in protected:
            event(root, "RETRY_GATED", jid, reason_code="preserve_existing_work_product")
            return None
    with _retry_lock:
        if long and (folder / "cancel.request").exists():
            return None
        # Do not generate a second child for duplicate/replayed completion events.
        for old in (root / "jobs").glob("jx-*"):
            sp = old / "spec.json"
            if sp.is_file():
                with contextlib.suppress(ValueError, OSError):
                    if (json_read_safe(sp, {}) or {}).get("retry_of") == jid:
                        return old.name
        base = {
            "kind": spec.get("kind", "unknown"), "mode": spec["mode"],
            "allow_edits": spec["allow_edits"], "repo": spec.get("repo"),
            "ref": continued_from or spec.get("base_sha") or spec.get("ref"), "ref_sha": continued_from or spec.get("ref_sha"),
            "max_seconds": spec["max_seconds"], "max_turns": spec["max_turns"],
            "client": spec["client"], "purpose": spec.get("purpose", ""),
            "acceptance_criteria": spec.get("acceptance_criteria"),
            **(spec.get("flags") or {}),
            "prompt": (folder / "prompt.txt").read_text(encoding="utf-8") + (
                f"\n\n[RETRY NOTE] The previous attempt ({jid}) hit the {spec.get('max_seconds')}s wall-clock limit. Its unfinished worktree is kept at "
                f"{receipt.get('workspace') or 'its job folder'} (read-only reference, do not copy blindly). Do not loop on debugging: take the shortest "
                "path to a committed, tested result and stop." if cls == "timeout" and receipt_file.exists() and not continued_from else "") + (
                f"\n\n[CONTINUATION NOTE] The previous attempt ({jid}) " + ("ended before completion; remaining evidence: " + str(diag.get("evidence") or cls)[:300] if long else ("ran out of time" if cls == "timeout" else "was cut off because its provider's usage quota ran out"))
                + ". Everything it had written is already committed in THIS checkout "
                "(see git log -3 and git show --stat HEAD). Continue from there: do not start over and do not redo finished work; finish the remaining "
                "part, run the checks, and stop." if continued_from else "") + (
                f"\n\n[HUB_RETRY_NONCE {uuid.uuid4().hex}]" if spec.get("agent") == "mai" else ""),
            "attempt": attempt if sampled else attempt + 1, "retry_of": jid,
            "artifact_parent": jid,
            "depth": spec.get("depth", 0), "parent": spec.get("parent"),
            "chain": spec.get("chain") or [], "after": spec.get("after"),
            "also_after": spec.get("also_after") or [],
            "context_from_after": spec.get("context_from_after"),
            "order_id": spec.get("order_id"), "step_id": spec.get("step_id"),
            "run_tests": spec.get("run_tests"), "needs_tests_pass": spec.get("needs_tests_pass"),
            "tests_ref": spec.get("tests_ref"), "fix_for": spec.get("fix_for"),
            "fix_cycles_left": spec.get("fix_cycles_left"),
            "agent_locked": spec.get("agent_locked"),
            "role": spec.get("role"), "ticket": spec.get("ticket"),
            "decision_id": spec.get("decision_id"), "project_target": spec.get("project_target"),
            "authority_pointer": spec.get("authority_pointer"),
            "actor_mount": spec.get("actor_mount"),
            "require_actor_mount": spec.get("require_actor_mount"),
            "goal_doc": spec.get("goal_doc"), "goal_refs": spec.get("goal_refs"), "outcome": spec.get("outcome"),
            "drive_tools": spec.get("drive_tools"), "tools": spec.get("tools"), "allow_missing_sources": spec.get("allow_missing_sources"),
            "loop_key": spec.get("loop_key"), "loop_source": spec.get("loop_source"),
            "loop_review_of": spec.get("loop_review_of"),
            "sensitive": spec.get("sensitive", False),
            "direct": spec.get("direct"),
            # a retry is the same unit of work: a job that must never be idle-killed stays that way
            "idle_kill": spec.get("idle_kill", True),
            # The fields that put a job INTO its chain. Before 2026-10-14 a retry dropped them: the author of the round-3 Hubibi order came back after a
            # restart with run_tests=False and no order_id (the order's hub tests silently never ran), and plan moves lost also_after (a retry could start
            # when only its first parent was done).
            **{k: spec[k] for k in RETRY_CHAIN_FIELDS if spec.get(k) not in (None, "", [], False, 0)},
        }
        if cls == "supervisor_restart":
            # A supervisor restart resumes this job's own lineage.  Unlike a
            # timeout/repair child it may retain authority explicitly granted
            # to this unit of work; absence remains absence.
            base["_restart_resume"] = True
            base["owner_approved"] = spec.get("owner_approved")
        if verdict == "retry_same":
            retry = {**base, "agent": spec["agent"], "model": spec.get("model", ""),
                     "avoid": spec.get("avoid") or [],
                     "not_before": (datetime.now(timezone.utc) +
                                    timedelta(seconds=30 * attempt)).isoformat(timespec="seconds")}
            if spec.get("model_tier") in LADDER and not long:         # long continuations retain the explicitly selected model
                retry["model_tier"], retry["model"] = spec["model_tier"], ""
            elif moved_model:
                retry["model"] = moved_model
        else:
            retry = {**base, "agent": AUTO,
                     "avoid": sorted(set(spec.get("avoid") or []) | {spec["agent"]})}
            if spec.get("model_tier") in LADDER:
                tier = spec["model_tier"]
                coding = is_coding_work(str(spec.get("role") or ""), str(spec.get("kind") or ""), str(spec.get("mode") or ""),
                                        bool(spec.get("edits_source")))
                # An auto retry changes provider.  A tier that is safe on the
                # old provider (for example OpenCode premium) may be TOP on the
                # next one (Cursor Opus or Codex Sol).  Coding retries therefore
                # rise only as far as the suite-wide standard ceiling.
                if cls in ("suspect_empty", "timeout") and tier in LADDER[:-1] and (
                        not coding_ceiling_enabled() or not coding or LADDER.index(tier) < LADDER.index("standard")):
                    tier = LADDER[LADDER.index(tier) + 1]
                retry["model_tier"] = tier
        retry["caller"] = spec.get("caller")   # a retry stays in the chat that sent the original
        new_id = None
        for _ in range(5):
            try:
                new_id = submit(root, retry, internal=True)
                break
            except (ValueError, OSError, RuntimeError) as exc:
                # The router may pick a carrier the owner blocked or that is unreachable right now (B20 m8, 2026-10-14: cursor's named-model pool at 97%
                # raised BLOCKED_BY_OWNER and the whole retry was given up). Another eligible carrier exists: avoid the one named and route again.
                named = re.search(r"BLOCKED_BY_OWNER: (?:the named models of )?(\w+) (?:is|are) blocked|"
                                  r"PROVIDER_UNREACHABLE: the server behind (\w+) |"
                                  r"CODING_CEILING_EXCEEDED: (\w+)/", str(exc))
                culprit = next((group for group in named.groups() if group), None) if named else None
                if retry.get("agent") == AUTO and culprit and culprit not in (retry.get("avoid") or []):
                    retry["avoid"] = sorted(set(retry.get("avoid") or []) | {culprit})
                    continue
                break
        if not new_id:
            event(root, "RETRY_IMPOSSIBLE", jid,
                  reason_code="no_eligible_provider_or_intake_gate")
            return None
        event(root, "RETRY", jid, new_job=new_id, cause=cls, via=verdict)
        return new_id

HANDOVER = threading.Event()        # set inside an OLD supervisor that has handed the queue to a successor and only drains its own jobs
HANDOVER_WAIT_SECONDS = 90
OUTAGE_TICK_SECONDS = 60           # provider_outage walks job folders only after a watched provider's job died on 'unreachable' (note_job_end); a tick otherwise reads one small file


class SupervisorLock:
    """The single-supervisor lock, releasable before the process ends (a draining predecessor frees it for its successor)."""

    def __init__(self, root: Path):
        self.path = root / "supervisor.lock"
        self.f = None

    def acquire(self) -> None:
        f = self.path.open("a+b")
        try:
            if os.fstat(f.fileno()).st_size == 0:         # reading the locked byte of a held lock raises on Windows, so only the size is checked
                f.write(b"0")
                f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            f.close()
            raise RuntimeError("another executor supervisor is running") from None
        self.f = f

    def release(self) -> None:
        if self.f is None:
            return
        with contextlib.suppress(OSError):
            self.f.seek(0)
            msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        with contextlib.suppress(OSError):
            self.f.close()
        self.f = None


@contextlib.contextmanager
def daemon_lock(root: Path, takeover: bool = False):
    """Hold the supervisor lock. With takeover=True and the lock busy, ask the running supervisor to hand over (it stops scheduling, frees the
    lock and drains its own running jobs) instead of failing."""
    lock = SupervisorLock(root)
    try:
        lock.acquire()
    except RuntimeError:
        if not takeover:
            raise
        req = root / "handover.request"
        req.write_text(json.dumps({"pid": os.getpid(), "at": utc()}), encoding="utf-8")
        deadline = time.monotonic() + HANDOVER_WAIT_SECONDS
        while True:
            time.sleep(0.5)
            try:
                lock.acquire()
                break
            except RuntimeError:
                if time.monotonic() > deadline:
                    req.unlink(missing_ok=True)
                    raise RuntimeError(f"the running supervisor did not hand over within {HANDOVER_WAIT_SECONDS}s") from None
        req.unlink(missing_ok=True)
    try:
        yield lock
    finally:
        lock.release()


def pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259    # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def process_created_at(pid: Any) -> datetime | None:
    """Creation time of a live process (Windows), None when unknown. Used before killing a PID taken from an old status file: after a reboot
    the number may belong to an unrelated process (the OpenClaw gateway is a node.exe too)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
            if not k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            ticks = (c.dwHighDateTime << 32) | c.dwLowDateTime          # 100 ns since 1601-01-01 UTC
            return datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
        finally:
            k32.CloseHandle(handle)
    except (OSError, ValueError, AttributeError):
        return None


def is_jobs_own_process(pid: Any, started_at: str | None) -> bool:
    """True only when the live PID was created when this job started its agent (within a minute after started_at)."""
    created = process_created_at(pid)
    try:
        started = datetime.fromisoformat(str(started_at))
    except ValueError:
        return False
    return created is not None and started - timedelta(seconds=5) <= created <= started + timedelta(seconds=60)


def foreign_running(root: Path, mine: set[str], seen: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Specs of jobs RUNNING under ANOTHER live supervisor process (a draining predecessor): the successor counts them against the slot limits.
    `seen`: statuses the caller has just read ({job id: status}), so one scheduler pass walks the job folders once."""
    out = []
    for folder in (root / "jobs").glob("jx-*") if seen is None else [root / "jobs" / jid for jid in seen]:
        if folder.name in mine:
            continue
        st = (json_read_safe(folder / "status.json", {}) or {}) if seen is None else seen[folder.name]
        if st.get("state") == "RUNNING" and st.get("supervisor_pid") not in (None, os.getpid()) and pid_alive(st.get("supervisor_pid")):
            spec = json_read_safe(folder / "spec.json", {}) or {}
            if spec:
                out.append(spec)
    return out


def interrupt_orphans(root: Path) -> None:
    """Startup: a RUNNING job whose owner supervisor is gone becomes INTERRUPTED; one owned by a live draining predecessor is left alone."""
    for folder in sorted((root / "jobs").glob("jx-*")):
        st = folder / "status.json"
        if not st.exists():
            continue
        data = json_read_safe(st, {}) or {}
        if data.get("state") != "RUNNING":
            continue
        owner = data.get("supervisor_pid")
        if owner not in (None, os.getpid()) and pid_alive(owner):
            continue
        set_status(root, folder.name, "INTERRUPTED", reason="supervisor restarted; inspect child PID before resuming")
        with contextlib.suppress(Exception):  # tell humans what the interrupted job left behind
            spec_i = json_read_safe(folder / "spec.json", {}) or {}
            report.write_interrupted_report(folder, spec_i, json_read_safe(st, {}) or {}, git)
        resume_interrupted(root, folder, data)


def resume_interrupted(root: Path, folder: Path, status: dict[str, Any]) -> str | None:
    """A supervisor restart is not a failure of the work. Before 2026-10-14 an INTERRUPTED job had no continuation, so resolve_dependency read it
    as FAILED and every dependent was CANCELLED in the same second (B20 plan pl-bb12ff179e28: m7 interrupted by a restart, m8-m10 cancelled).
    Now the orphaned agent is stopped (its output can no longer be collected) and the job is retried once more through the normal bounded retry
    path (same agent, MAX_ATTEMPTS lineage, all autorepair gates), and the continuation points dependents at the retry, so they keep waiting.
    An owner's cancel request is respected: no retry."""
    jid = folder.name
    if (folder / "continuation.json").exists() or (folder / "cancel.request").exists():
        return None
    child = status.get("pid")
    if child and pid_alive(child):
        if is_jobs_own_process(child, status.get("started_at")):
            with contextlib.suppress(Exception):
                stop_tree(int(child))
        else:
            event(root, "RESTART_PID_NOT_OURS", jid, pid=child)   # a reused PID: never kill a stranger

    spec = json_read_safe(folder / "spec.json", {}) or {}
    retry_id = None
    if spec:
        with contextlib.suppress(Exception):
            retry_id = autorepair(root, jid, folder, spec, {"autorepair": "retry_same", "class": "supervisor_restart"})
    json_write(folder / "continuation.json", {"settled": True, "retry_job": retry_id, "source_job": jid, "at": utc(), "cause": "supervisor_restart"})
    event(root, "RESTART_RETRY" if retry_id else "RESTART_NO_RETRY", jid, new_job=retry_id)
    return retry_id

def reap(running: dict[str, tuple[threading.Thread, dict[str, Any]]]) -> None:
    for jid in [j for j, (t, _) in running.items() if not t.is_alive()]:
        running.pop(jid)


# path -> (mtime_ns, size, reserved digest, normalized rules). Re-parse and emit
# RESERVED_SLOT_IGNORED only when this key changes, never on every supervisor tick.
_reserved_slot_cache: dict[str, tuple[int, int, str, list[dict[str, Any]]]] = {}


def _reserved_digest(value: Any) -> str:
    try:
        blob = json.dumps(value, sort_keys=True, default=str)
    except TypeError:
        blob = repr(value)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _cached_reserved(root: Path, path: Path, reserved: Any, has_reserved: bool) -> list[dict[str, Any]]:
    token = _reserved_digest(reserved if has_reserved else None)
    loc = mtime_ns = size = None
    with contextlib.suppress(OSError):
        st = path.stat()
        loc, mtime_ns, size = str(path.resolve()), st.st_mtime_ns, st.st_size
        hit = _reserved_slot_cache.get(loc)
        if hit and hit[0] == mtime_ns and hit[1] == size and hit[2] == token:
            return [dict(rule) for rule in hit[3]]
    parsed = _load_reserved(root, reserved) if has_reserved else []
    if loc is not None:
        _reserved_slot_cache[loc] = (mtime_ns, size, token, parsed)
    return [dict(rule) for rule in parsed]


def slot_config(root: Path | None = None) -> dict[str, Any]:
    cfg = {**DEFAULT_SLOTS, "per_agent": dict(DEFAULT_SLOTS["per_agent"]), "reserved": []}
    if tyumgu_queue.enabled():
        # the per-agent cap for the shared university server follows the queue's own max_parallel (routing_rules.json
        # tyumgu_queue), not a hardcoded 1; AIYE_TYUMGU_QUEUE=off keeps today's DEFAULT_SLOTS value of 1.
        cfg["per_agent"]["tyumgu"] = max(1, tyumgu_queue.config()["max_parallel"])
    path = root / "slots.json" if root else None
    slots_overrode_claude = False
    if path and path.exists():
        with contextlib.suppress(Exception):
            over = json_read(path)
            per_agent = over.pop("per_agent", {}) or {}
            cfg["per_agent"].update(per_agent)
            has_reserved = "reserved" in over
            reserved = over.pop("reserved", None)
            cfg.update({k: v for k, v in over.items() if k in DEFAULT_SLOTS})
            cfg["reserved"] = _cached_reserved(root, path, reserved, has_reserved)
    return cfg


def _reserved_prefixes(value: Any, field: str) -> tuple[list[str] | None, str]:
    if not isinstance(value, list):
        return None, f"{field} must be a list"
    prefixes: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None, f"{field} items must be strings"
        if item:
            prefixes.append(item)
    return prefixes, ""


def _parse_reserved_entry(item: Any) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(item, dict):
        return None, "reserved entry must be an object"
    label = item.get("label")
    if not isinstance(label, str) or not label.strip():
        return None, "label must be a non-empty string"
    agent = item.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        return None, "agent must be a non-empty string"
    extra = item.get("extra")
    if type(extra) is not int or extra < 1:
        return None, "extra must be a positive integer"
    if "match" in item and not isinstance(item.get("match"), dict):
        return None, "match must be an object"
    match = item["match"] if isinstance(item.get("match"), dict) else item
    if "ticket_prefixes" in match:
        tickets, reason = _reserved_prefixes(match["ticket_prefixes"], "ticket_prefixes")
        if tickets is None:
            return None, reason
    else:
        tickets = []
    if "repo_name_prefixes" in match:
        repos, reason = _reserved_prefixes(match["repo_name_prefixes"], "repo_name_prefixes")
        if repos is None:
            return None, reason
    else:
        repos = []
    return {"label": label.strip(), "agent": agent.strip(), "extra": extra,
            "ticket_prefixes": tickets, "repo_name_prefixes": repos}, ""


def _load_reserved(root: Path | None, reserved: Any) -> list[dict[str, Any]]:
    if not isinstance(reserved, list):
        if root is not None:
            event(root, "RESERVED_SLOT_IGNORED", reason="reserved must be a list",
                  found=type(reserved).__name__)
        return []
    kept: list[dict[str, Any]] = []
    for index, item in enumerate(reserved):
        parsed, reason = _parse_reserved_entry(item)
        if parsed is None:
            if root is not None:
                event(root, "RESERVED_SLOT_IGNORED", reason=reason, index=index)
            continue
        kept.append(parsed)
    return kept


def _is_normalized_reserved(item: Any) -> bool:
    return (isinstance(item, dict)
            and isinstance(item.get("label"), str)
            and isinstance(item.get("agent"), str)
            and type(item.get("extra")) is int
            and isinstance(item.get("ticket_prefixes"), list)
            and isinstance(item.get("repo_name_prefixes"), list))


def _reserved_rules(cfg: dict[str, Any] | None) -> list[dict[str, Any]]:
    raw = (cfg or {}).get("reserved")
    if not isinstance(raw, list):
        return []
    if raw and all(_is_normalized_reserved(item) for item in raw):
        return raw
    rules = []
    for item in raw:
        parsed, _reason = _parse_reserved_entry(item)
        if parsed is not None:
            rules.append(parsed)
    return rules


def _repo_basename(spec: dict[str, Any]) -> str:
    # Path splits Windows backslashes only on a Windows host; on POSIX the whole string is the name.
    repo = spec.get("repo")
    return Path(str(repo)).name if repo else ""


def job_matches_reserved(spec: dict[str, Any], rule: dict[str, Any]) -> bool:
    if (spec.get("agent") or "") != rule["agent"]:
        return False
    ticket = str(spec.get("ticket") or "")
    if any(ticket.lower().startswith(prefix.lower()) for prefix in rule["ticket_prefixes"]):
        return True
    name = _repo_basename(spec)
    return any(name.lower().startswith(prefix.lower()) for prefix in rule["repo_name_prefixes"])


def _agent_reserved(cfg: dict[str, Any] | None, agent: str) -> list[dict[str, Any]]:
    return [rule for rule in _reserved_rules(cfg) if rule["agent"] == agent]


def _first_reserved_rule(spec: dict[str, Any], rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    for rule in rules:
        if job_matches_reserved(spec, rule):
            return rule
    return None


def _reserved_occupancy(agent: str, jobs: list[dict[str, Any]], rules: list[dict[str, Any]]) -> tuple[int, list[int]]:
    ordinary = 0
    matching = [0] * len(rules)
    for job in jobs:
        if job.get("agent") != agent:
            continue
        idx = next((i for i, rule in enumerate(rules) if job_matches_reserved(job, rule)), None)
        if idx is None:
            ordinary += 1
        else:
            matching[idx] += 1
    return ordinary, matching


def _per_agent_allows(spec: dict[str, Any], active: list[dict[str, Any]], cfg: dict[str, Any]) -> bool:
    agent = spec["agent"]
    cap = int(cfg["per_agent"].get(agent, 1))
    rules = _agent_reserved(cfg, agent)
    ordinary, matching = _reserved_occupancy(agent, active, rules)
    if not rules:
        return ordinary < cap
    extras = [rule["extra"] for rule in rules]
    spilled = ordinary + sum(max(0, held - extra) for held, extra in zip(matching, extras))
    idx = next((i for i, rule in enumerate(rules) if job_matches_reserved(spec, rule)), None)
    if idx is None:
        return spilled < cap
    return (ordinary + sum(matching) < cap + sum(extras)
            and (matching[idx] < extras[idx] or spilled < cap))


def _matching_extra(spec: dict[str, Any], cfg: dict[str, Any] | None) -> int:
    rule = _first_reserved_rule(spec, _agent_reserved(cfg, spec.get("agent") or ""))
    return int(rule["extra"]) if rule else 0
def claude_window_tokens(root: Path | None = None) -> float | None:
    """Known 5-hour token ceiling for the running-job estimate; None when the table has no figure."""
    path = budget.BUDGET_DIR / "token_totals.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    row = data.get("claude") if isinstance(data, dict) else None
    if not isinstance(row, dict):
        return None
    for key in ("five_hour", "300", "window_300"):
        try:
            value = float(row.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0 and math.isfinite(value):
            return value
    return None


def claude_running_used_estimate(root: Path | None) -> float:
    """Extra 5h used-fraction from RUNNING Claude jobs (tokens-per-job table)."""
    if root is None:
        return 0.0
    n = agent_load(root, DEFAULT_SLOTS).get("claude", {}).get("running", 0)
    if not n:
        return 0.0
    stats = [s for s in budget.model_stats() if s.get("provider") == "claude" and s.get("avg_tokens_per_job")]
    if not stats:
        return 0.0
    avg = sum(float(s["avg_tokens_per_job"]) for s in stats) / len(stats)
    return budget.running_job_used_estimate(n, avg, claude_window_tokens(root))


def claude_five_hour_used(root: Path | None) -> float:
    extra = claude_running_used_estimate(root)
    for window in budget.window_assessments("claude"):
        if window["window_minutes"] == 300:
            return budget.adjust_used(window["used_fraction"], extra)
    return extra


def reserve_wait_expired(status: dict[str, Any], now: datetime | None = None) -> bool:
    since = status.get("reserve_wait_since")
    if not since:
        return False
    try:
        dt = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - dt).total_seconds() >= budget.reserve_wait_hours() * 3600


def inflight_gate(root: Path, spec: dict[str, Any], running: dict[str, Any], inherited: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The 5% reserve counted WITH the jobs already running (inflight_reserve.py): None = the job may start, else {"wait": reason}."""
    try:
        live = []
        for rjid, (_t, rspec) in running.items():
            live.append(((json_read_safe(job_dir(root, rjid) / "status.json", {}) or {}).get("started_at"), rspec))
        live += [(None, s) for s in inherited]
        return inflight_reserve.verdict(spec, live, budget.window_assessments, budget.reserve_for)
    except Exception:  # noqa: BLE001 - the gate must never stop the scheduler; the start-time reserve check still applies
        return None


def hold_for_reserve(root: Path, jid: str, budget_key: str, assessment: Any) -> str:
    """Keep a locked/unreroutable job queued until the window resets, or cancel after the max wait."""
    status = json_read_safe(job_dir(root, jid) / "status.json", {}) or {}
    if reserve_wait_expired(status):
        set_status(root, jid, "CANCELLED",
                   reason=f"BUDGET_RESERVE_EXHAUSTED: {budget_key} reached its headless-work reserve before launch")
        return "cancelled"
    since = status.get("reserve_wait_since") or utc()
    reset = getattr(assessment, "resets_at", None)
    reason = f"BUDGET_RESERVE_WAIT: {budget_key} is over its headless-work reserve"
    if reset:
        reason += f"; window resets at {reset}"
    set_status(root, jid, "QUEUED", wait_reason=reason, reserve_wait_since=since,
               reserve_resets_at=reset)
    return "wait"


_mem_cache: tuple[float, dict[str, float | None]] = (0.0, {"free_gb": None, "commit_free_gb": None})


def memory_status() -> dict[str, float | None]:
    """Available physical memory (incl. reclaimable cache) and remaining commit; None when unreadable."""
    global _mem_cache
    now = time.monotonic()
    if now - _mem_cache[0] < 5:
        return _mem_cache[1]
    value: dict[str, float | None] = {"free_gb": None, "commit_free_gb": None}
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import ctypes

            class MEM(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total_phys", ctypes.c_ulonglong),
                            ("avail_phys", ctypes.c_ulonglong), ("total_page", ctypes.c_ulonglong),
                            ("avail_page", ctypes.c_ulonglong), ("total_virt", ctypes.c_ulonglong),
                            ("avail_virt", ctypes.c_ulonglong), ("avail_ext", ctypes.c_ulonglong)]
            m = MEM()
            m.length = ctypes.sizeof(MEM)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                value = {"free_gb": round(m.avail_phys / 2**30, 2), "commit_free_gb": round(m.avail_page / 2**30, 2)}
    _mem_cache = (now, value)
    return value


def free_memory_gb() -> float | None:
    return memory_status()["free_gb"]


_gpu_cache: tuple[float, dict[str, Any] | None] = (0.0, None)


def parse_gpu(text: str) -> dict[str, Any] | None:
    """First line of `nvidia-smi --query-gpu=name,memory.total,memory.free,utilization.gpu,temperature.gpu --format=csv,noheader,nounits` (MiB)."""
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 5:
            try:
                return {"name": parts[0], "total_gb": round(float(parts[1]) / 1024, 1), "free_gb": round(float(parts[2]) / 1024, 1),
                        "util_pct": int(float(parts[3])), "temp_c": int(float(parts[4]))}
            except ValueError:
                return None
    return None


def gpu_status() -> dict[str, Any] | None:
    """Display only (never gates dispatch): free VRAM decides whether a local model fits. None when there is no NVIDIA GPU or the tool is silent."""
    global _gpu_cache
    now = time.monotonic()
    if now - _gpu_cache[0] < 15:
        return _gpu_cache[1]
    value = None
    with contextlib.suppress(Exception):
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,memory.free,utilization.gpu,temperature.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if out.returncode == 0:
            value = parse_gpu(out.stdout)
    _gpu_cache = (now, value)
    return value


def effective_total(cfg: dict[str, Any]) -> int:
    mem = memory_status()
    short = ((mem["free_gb"] is not None and mem["free_gb"] < float(cfg["min_free_gb"]))
             or (mem["commit_free_gb"] is not None and mem["commit_free_gb"] < float(cfg["min_commit_free_gb"])))
    return min(int(cfg["total"]), int(cfg["low_memory_total"])) if short else int(cfg["total"])


def displayed_slots_total(cfg: dict[str, Any] | None = None) -> int:
    """Pool size the dashboard shows: memory-aware total plus every reserved extra."""
    cfg = cfg or DEFAULT_SLOTS
    return effective_total(cfg) + sum(int(rule["extra"]) for rule in _reserved_rules(cfg))


def can_start(spec: dict[str, Any], active: list[dict[str, Any]], cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg or DEFAULT_SLOTS
    host = spec.get("host") or "local"
    if host != "local":
        remote = [s for s in active if (s.get("host") or "local") == host]
        host_cfg = (cfg.get("remote_hosts") or {}).get(host, {})
        if len(remote) >= int(host_cfg.get("slots", 1)):
            return False
        # The host has its own heavy-process pool, but provider quota is global (including reserved extras).
        return _per_agent_allows(spec, active, cfg)
    if spec.get("agent") == "local" and local_llm.maintenance_active():
        return False
    active = [s for s in active if (s.get("host") or "local") == "local"]
    if spec.get("kind") == "organ" and spec.get("organ") == "procedure":
        # 2026-11-26: a hub procedure (Telegram send, file moves) is a short deterministic command, not a model run:
        # it must never wait behind coding agents for a pool slot (the owner's chat waited 6 min). Its own cap: 4.
        return sum(1 for s in active if s.get("organ") == "procedure") < 4
    total = int(cfg.get("effective_total", cfg["total"]))
    extra_pool = _matching_extra(spec, cfg)
    pool = total + extra_pool
    if len(active) >= pool:
        return False
    if not _per_agent_allows(spec, active, cfg):
        return False
    if spec["agent"] == "tyumgu" and not tyumgu_queue.may_dispatch():
        return False  # the shared university queue is busy (routing advice, not a failure): the job stays QUEUED and is tried again next tick
    # the reserve shrinks with the pool: 6 slots keep 2 for children, a squeezed pool of 3 keeps 1 (not 2, which
    # would leave a single slot for top-level jobs and be worse than the original 3-slot setup). Matching jobs
    # measure the depth-0 ceiling and the urgency half-pool against total+their extra; reserved_for_children
    # is still taken from the base total.
    reserved = min(int(cfg["reserved_for_children"]), max(1, total // 3))
    if int(spec.get("depth") or 0) == 0 and             sum(1 for s in active if int(s.get("depth") or 0) == 0) >= pool - reserved:
        return False
    if urgency_rank(spec) >= 2:  # gnomes never take more than half the pool: an urgent job must always find a free slot
        if sum(1 for s in active if urgency_rank(s) >= 2) >= max(1, pool // 2):
            return False
    return True


def agent_load(root: Path, cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Per CLI: how many jobs run, how many wait, the cap on parallel runs, and reserved extras."""
    cfg = cfg or slot_config(root)
    rules = _reserved_rules(cfg)
    load: dict[str, dict[str, Any]] = {
        a: {"running": 0, "queued": 0, "cap": int(cfg["per_agent"].get(a, 1)),
            "reserved": [{"label": r["label"], "extra": r["extra"], "running": 0, "queued": 0}
                         for r in rules if r["agent"] == a]}
        for a in PROVIDERS
    }
    by_agent = {a: [r for r in rules if r["agent"] == a] for a in PROVIDERS}
    for folder in (root / "jobs").glob("jx-*"):
        state = (json_read_safe(folder / "status.json", {}) or {}).get("state")
        if state not in ("RUNNING", "QUEUED"):
            continue
        spec = json_read_safe(folder / "spec.json", {}) or {}
        agent = spec.get("agent")
        if agent not in load:
            continue
        key = "running" if state == "RUNNING" else "queued"
        load[agent][key] += 1
        for rule, row in zip(by_agent[agent], load[agent]["reserved"]):
            if job_matches_reserved(spec, rule):
                row[key] += 1
                break
    return load


def agent_load_caption(agent: str, row: dict[str, Any]) -> str:
    """Dashboard / inspect string: `claude 2/2 +1 metaxi 1/1`."""
    text = f"{agent} {int(row.get('running') or 0)}/{int(row.get('cap') or 1)}"
    for reserved in row.get("reserved") or []:
        text += f" +{reserved['extra']} {reserved['label']} {int(reserved.get('running') or 0)}/{reserved['extra']}"
    return text


def _is_local_job(root: Path, jid: str) -> bool:
    spec = json_read_safe(job_dir(root, jid) / "spec.json", {}) or {}
    return spec.get("agent") == "local"


def _run_job(root: Path, jid: str) -> None:
    try:
        spec = json_read_safe(job_dir(root, jid) / "spec.json", {}) or {}
        held = daily_token_cap.project_hold_refusal(root, spec)
        if held:
            set_status(root, jid, "CANCELLED", reason=held)
            return
        if _is_local_job(root, jid) and local_llm.autostart_enabled() and not (json_read_safe(job_dir(root, jid) / "spec.json", {}) or {}).get("local_direct"):
            # the local server is loaded on demand (it holds ~22 GB RAM / ~9 GB VRAM) and unloaded when idle: see local_llm.py
            with local_llm.lease(root, jid):
                try:
                    local_llm.ensure_up()
                except local_llm.LocalLlmError as exc:
                    set_status(root, jid, "FAILED", reason=f"LOCAL_MODEL_UNAVAILABLE: {exc}")
                    return
                execute(root, jid)
            return
        execute(root, jid)
    except Exception as exc:  # noqa: BLE001 — a crashed worker thread must not kill the supervisor
        event(root, "WORKER_CRASH", jid, error=f"{type(exc).__name__}: {str(exc)[:300]}")
        with contextlib.suppress(Exception):
            set_status(root, jid, "FAILED", reason=f"worker crash: {type(exc).__name__}",
                       worker_crashed=True)


def cheap_model_of(agent: str) -> str:
    return (json_read(MODEL_TIERS)["tiers"].get(agent) or {}).get("cheap", "")


def paid_review_bypass(root: Path | None, spec: dict[str, Any] | None) -> bool:
    """A swarm REVIEW opened to a paid reviewer (swarm_lane.json paid_review) is not held by the owner's stop of that paid executor.
    Only role review, only the lane's paid executors; every other role and every free executor keeps the stop."""
    return bool(spec and isinstance(spec.get("paid_review_open"), dict) and spec.get("role") == "review")


def blocked_agents_for(root: Path | None, spec: dict[str, Any] | None) -> set[str]:
    blocked = set(block.agents(root))
    if paid_review_bypass(root, spec):
        blocked -= set(swarm_lane.load(root).get("paid") or [])
    return blocked


def is_model_blocked(root: Path | None, agent: str, model: str, spec: dict[str, Any] | None = None) -> bool:
    if paid_review_bypass(root, spec) and agent in set(swarm_lane.load(root).get("paid") or []):
        return False
    return root is not None and block.model_blocked(root, agent, model, cheap_model_of(agent))


def budget_reset_pending(assessment: Any) -> bool:
    """True when the exhausted pool publishes a reset still in the future."""
    ts = getattr(assessment, "resets_at", None)
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt > datetime.now(timezone.utc)


def reroute_exhausted(root: Path, folder: Path, spec: dict[str, Any]) -> dict[str, Any] | None:
    """A job whose provider crossed the reserve between submit and launch goes to another executor.
    Locked jobs and jobs nobody else can take are left for the scheduler (wait or cancel)."""
    if spec.get("agent_locked"):
        return None
    return reroute_blocked(root, folder, spec, extra_avoid={spec["agent"]},
                           cancel_on_fail=False, decision="REROUTED_EXHAUSTED",
                           event_name="REROUTED_EXHAUSTED",
                           fail_prefix=f"{spec['agent']} is exhausted and no other executor can take it")


def reroute_blocked(root: Path, folder: Path, spec: dict[str, Any], *,
                    extra_avoid: set[str] | frozenset[str] | tuple[str, ...] = (),
                    cancel_on_fail: bool = True, decision: str = "REROUTED_BLOCKED",
                    event_name: str = "REROUTED_BLOCKED", fail_prefix: str | None = None) -> dict[str, Any] | None:
    """A job queued on an executor the owner has since blocked goes to the best other executor (so chained steps do not hang);
    agent_locked jobs and jobs nobody else can take are cancelled with the reason. Returns the updated spec, or None when cancelled."""
    blocked = block.agents(root)
    origin = spec["agent"]
    if spec.get("agent_locked"):
        if cancel_on_fail:
            set_status(root, folder.name, "CANCELLED", reason=f"{origin} is blocked by the owner and the job is agent_locked")
        return None
    avoid = sorted(set(spec.get("avoid") or []) | blocked | set(extra_avoid))
    r = model = tier = None
    review_refused = False
    requested_top = bool(spec.get("extra_high") or spec.get("model_tier") == "extra")
    requested_price = (price_out(origin, spec.get("model") or "")
                       if spec.get("model_source") == "explicit_model" else None)
    try:
        for _ in range(len(PROVIDERS)):                       # an executor whose resolved model is still a blocked named one is skipped
            # The saved model is the resolved model, while model_source records
            # whether the caller named it. Carry the original strength request
            # across providers without handing a provider-specific model to auto.
            review_routing = (review_route(root, {**spec, "agent": "auto", "model": "",
                                                 "model_tier": spec.get("model_tier") if spec.get("model_tier") in ("premium", "extra") else None,
                                                 "review_min_price": requested_price,
                                                 "avoid": avoid})
                              if spec.get("role") == "review" and model_guard_enabled() else None)
            r = review_routing
            if r is None:
                r = route({"kind": spec.get("kind") or "unknown", "fast_path": bool((spec.get("flags") or {}).get("fast_path")), "long_context": False,
                           "structured": False, "sensitive": bool(spec.get("sensitive")), "avoid": avoid,
                           "mode": spec.get("mode"), "allow_edits": spec.get("allow_edits"), "repo": spec.get("repo"),
                           "role": spec.get("role"), "edits_source": bool(spec.get("edits_source"))}, root)
            model, tier, _src = resolve_model(r["agent"], spec.get("kind") or "unknown", {"urgency": spec.get("urgency")},
                                               from_rule=(r.get("model") or "") if review_routing else "",
                                               role=spec.get("role") or "implement", role_source="explicit", mode=spec.get("mode") or "audit", prompt_chars=0)
            if (coding_ceiling_enabled() and is_coding_work(str(spec.get("role") or ""), str(spec.get("kind") or ""), str(spec.get("mode") or ""),
                                                            bool(spec.get("edits_source")))
                    and not spec.get("owner_approved") and not coding_model_allowed(r["agent"], model)):
                avoid = sorted(set(avoid) | {r["agent"]})
                continue
            if is_model_blocked(root, r["agent"], model):
                avoid = sorted(set(avoid) | {r["agent"]})
                continue
            if spec.get("role") == "review" and model_guard_enabled():
                author = review_author(root, spec.get("after"), list(spec.get("also_after") or []))
                author_price = price_out(author.get("agent", ""), author.get("model", "")) if author else None
                if (r["agent"] in FREE_ANSWER_AGENTS and not spec.get("swarm_member") and has_paid_author(
                        root, spec.get("after"), list(spec.get("also_after") or []))):
                    review_refused = True
                    avoid = sorted(set(avoid) | {r["agent"]})
                    continue
                policy = review_weaker_fallback(r["agent"], model, author_price,
                                                bool(spec.get("extra_high") or spec.get("model_tier") == "extra"),
                                                root=root)
                reviewer_price = policy["got"]
                if (author_price is not None and reviewer_price is not None
                        and reviewer_price < author_price
                        and (reviewer_price == 0 and author_price > 0
                             or not (spec.get("owner_approved") or policy["all_exhausted"]))):
                    review_refused = True
                    avoid = sorted(set(avoid) | {r["agent"]})
                    continue
                minimum = max(policy["wanted"], requested_price or 0)
                if (reviewer_price is None or
                        (reviewer_price < minimum and not policy["all_exhausted"]
                         and (requested_top or requested_price is not None
                              or not top_review_model(r["agent"], model)))):
                    review_refused = True
                    avoid = sorted(set(avoid) | {r["agent"]})
                    continue
            break
        else:
            raise ValueError("REVIEWER_WEAKER_THAN_AUTHOR or REVIEW_MODEL_TOO_WEAK: no eligible reroute (or every remaining executor is blocked)")
    except ValueError as exc:
        detail = f"REVIEWER_WEAKER_THAN_AUTHOR or REVIEW_MODEL_TOO_WEAK: {exc}" if review_refused else str(exc)
        prefix = fail_prefix or f"{origin} is blocked by the owner and no other executor can take it"
        if cancel_on_fail:
            set_status(root, folder.name, "CANCELLED", reason=f"{prefix}: {detail[:120]}")
        return None
    spec = {**spec, "agent": r["agent"], "model": model, "model_tier": tier, "avoid": avoid, "rerouted_from": origin,
            "routing": {"agent": r["agent"], "decision": decision, "from": origin, "rule": r.get("rule")}}
    if spec.get("role") == "review" and model_guard_enabled():
        author = review_author(root, spec.get("after"), list(spec.get("also_after") or []))
        author_price = price_out(author.get("agent", ""), author.get("model", "")) if author else None
        policy = review_weaker_fallback(r["agent"], model, author_price,
                                        requested_top, root=root)
        routed = (r or {}).get("review_policy", {})
        policy["exhausted"] = [list(item) for item in sorted({k: used for k, used in
                               routed.get("exhausted", []) + policy["exhausted"]}.items())]
        policy["exhausted_providers"] = sorted(set(routed.get("exhausted_providers", [])) |
                                                set(policy["exhausted_providers"]))
        spec["review_policy"] = {**routed, **policy, "wanted": max(policy["wanted"], requested_price or 0)}
        spec["routing"]["review_policy"] = spec["review_policy"]
    json_write(folder / "spec.json", spec)
    event(root, event_name, folder.name, from_agent=origin, to_agent=r["agent"])
    return spec


def reroute_coding_ceiling(root: Path, folder: Path, spec: dict[str, Any]) -> dict[str, Any] | None:
    """Re-apply the coding ceiling immediately before a queued job starts.

    Older queued specs predate the intake guard, so their persisted explicit
    top model cannot be trusted at launch. Prefer the configured ceiling model
    on the same executor; if that pool became unavailable, use the normal
    router to find another executor whose resolved model is within its ceiling.
    """
    role = str(spec.get("role") or "")
    kind = str(spec.get("kind") or "")
    mode = str(spec.get("mode") or "")
    own_approval = (bool(spec.get("owner_approved"))
                    and spec.get("owner_approved_by_job") == folder.name)
    if (not coding_ceiling_enabled() or own_approval
            or not is_coding_work(role, kind, mode, bool(spec.get("edits_source")))
            or coding_model_allowed(str(spec.get("agent") or ""), str(spec.get("model") or ""))):
        return spec

    origin_agent = str(spec.get("agent") or "")
    origin_model = str(spec.get("model") or "")
    cfg = json_read(MODEL_TIERS)

    def candidate(agent: str) -> tuple[str, str] | None:
        ceiling = coding_ceiling(agent)
        tier = str(ceiling.get("tier") or "")
        model = str((cfg.get("tiers", {}).get(agent) or {}).get(tier) or "")
        if (not coding_model_allowed(agent, model) or is_model_blocked(root, agent, model)
                or budget.assess(budget_key_of(agent, model)).state == budget.EXHAUSTED):
            return None
        return model, tier

    target_agent = origin_agent
    picked = candidate(target_agent)
    routing_rule = "same_agent_ceiling"
    if picked is None:
        if spec.get("agent_locked") or spec.get("model_source") == "explicit_model":
            reason = (f"CODING_CEILING_REROUTE_UNAVAILABLE: {origin_agent}/{origin_model} is above the "
                      "coding ceiling and the job is locked to the named executor/model")
            set_status(root, folder.name, "CANCELLED", reason=reason)
            event(root, "CEILING_REROUTE_FAILED", folder.name, from_agent=origin_agent,
                  from_model=origin_model, reason=reason)
            return None
        avoid = sorted(set(spec.get("avoid") or []) | {origin_agent})
        routed = None
        for _ in range(len(PROVIDERS)):
            try:
                routed = route({"kind": kind or "unknown", "fast_path": False, "long_context": False,
                                "structured": False, "sensitive": bool(spec.get("sensitive")),
                                "avoid": avoid, "mode": mode, "allow_edits": spec.get("allow_edits"),
                                "repo": spec.get("repo"), "role": role or "implement",
                                "edits_source": bool(spec.get("edits_source"))}, root)
            except ValueError:
                routed = None
                break
            target_agent = routed["agent"]
            picked = candidate(target_agent)
            if picked is not None:
                routing_rule = routed.get("rule") or "alternate_provider"
                break
            avoid = sorted(set(avoid) | {target_agent})

    if picked is None:
        reason = (f"CODING_CEILING_REROUTE_UNAVAILABLE: {origin_agent}/{origin_model} is above the "
                  "coding ceiling and no permitted launch model is currently available")
        set_status(root, folder.name, "CANCELLED", reason=reason)
        event(root, "CEILING_REROUTE_FAILED", folder.name, from_agent=origin_agent,
              from_model=origin_model, reason=reason)
        return None

    target_model, target_tier = picked
    previous_routing = spec.get("routing")
    spec = {**spec, "agent": target_agent, "model": target_model, "model_tier": target_tier,
            "model_source": "ceiling_reroute_at_start",
            "ceiling_rerouted_from": {"agent": origin_agent, "model": origin_model},
            "routing": {"agent": target_agent, "model": target_model, "decision": "CEILING_REROUTED",
                        "from_agent": origin_agent, "from_model": origin_model, "rule": routing_rule,
                        **({"previous": previous_routing} if previous_routing else {})}}
    json_write(folder / "spec.json", spec)
    event(root, "CEILING_REROUTED", folder.name, from_agent=origin_agent, from_model=origin_model,
          to_agent=target_agent, to_model=target_model, rule=routing_rule)
    return spec


def reroute_coding_floor(root: Path, folder: Path, spec: dict[str, Any]) -> dict[str, Any]:
    """Re-apply the coding floor immediately before a queued job starts (same boundary as `reroute_coding_ceiling`,
    for the same reason: older queued specs predate the floor guard, so their persisted model cannot be trusted
    at launch). Unlike the ceiling, a too-weak coding model is always raised on its OWN agent, never rerouted to a
    different provider: every agent that has a floor keeps its floor model within its own ceiling."""
    role = str(spec.get("role") or "")
    kind = str(spec.get("kind") or "")
    mode = str(spec.get("mode") or "")
    if not coding_floor_enabled() or not is_coding_work(role, kind, mode, bool(spec.get("edits_source"))):
        return spec
    agent = str(spec.get("agent") or "")
    model = str(spec.get("model") or "")
    floor_model, floor_tier = coding_floor_raise(agent, model)
    if not floor_model:
        return spec
    previous_routing = spec.get("routing")
    spec = {**spec, "model": floor_model, **({"model_tier": floor_tier} if floor_tier else {}),
            "model_source": "coding_floor_raise",
            "floor_raised_from": {"agent": agent, "model": model},
            "routing": {**(previous_routing or {}), "agent": agent, "model": floor_model, "decision": "FLOOR_RAISED",
                        "from_model": model}}
    json_write(folder / "spec.json", spec)
    event(root, "FLOOR_RAISED", folder.name, agent=agent, from_model=model, to_model=floor_model)
    return spec


def loop_budget_refusal(root: Path, jid: str, spec: dict[str, Any], active: list[dict[str, Any]]) -> str | None:
    """Reserve one job allowance before launch; called by the single supervisor scheduler."""
    if not (loop_engine.loops_enabled() and spec.get("loop_token_budget")):
        return None
    if not spec.get("order_id"):
        return "loop order identity missing"
    spent = 0
    for prior in (root / "jobs").glob("jx-*"):
        if prior.name == jid:
            continue
        prior_spec = json_read_safe(prior / "spec.json", {}) or {}
        prior_state = json_read_safe(prior / "status.json", {}) or {}
        prior_status = prior_state.get("state")
        if prior_spec.get("order_id") != spec.get("order_id") or prior_status not in TERMINAL:
            continue
        if prior_status == "CANCELLED" and not prior_state.get("started_at") and not (prior / "receipt.json").exists():
            continue  # rejected in the queue; no CLI tokens were spent
        import cost_line                          # measured input+output; opencode receipts carry no usage_tokens
        tokens = cost_line.ordinary_tokens(json_read_safe(prior / "receipt.json", {}) or {})
        if tokens is None:
            return "loop actual token usage unknown"
        spent += tokens
    reserved = sum(loop_engine.TOKEN_RESERVATION for other in active
                   if other.get("order_id") == spec.get("order_id"))
    if time.time() >= float(spec.get("loop_deadline_at") or float("inf")):
        return "loop deadline exhausted"
    if spent + reserved + loop_engine.TOKEN_RESERVATION > spec["loop_token_budget"]:
        return "loop token reservation exceeds remaining budget"
    return None


def fail_organ_health(root: Path, jid: str, spec: dict[str, Any], code: str, reason: str) -> None:
    """Settle an organ that never launched, without a provider run or automatic retry."""
    folder = job_dir(root, jid)
    ended = utc()
    diagnosis = {"class": code, "autorepair": "human", "evidence": reason,
                 "explanation": reason, "fix": "Repair the organ and explicitly requeue if still needed."}
    receipt = {
        "schema": "AIYE_LOCAL_EXEC_RECEIPT_v0.1", "job_id": jid, "state": "FAILED",
        "agent": spec["agent"], "mode": spec["mode"], "model": spec.get("model", ""),
        "role": spec.get("role"), "ticket": spec.get("ticket"), "client": spec.get("client"),
        "order_id": spec.get("order_id"), "step_id": spec.get("step_id"),
        "started_at": None, "ended_at": ended, "reason": reason, "error_class": code,
        "diagnosis": diagnosis, "exit_code": None, "tests": None,
        "tokens": {"input": 0, "output": 0, "source": "not_started"},
        "outcome": {"evidence": "NOT_STARTED", "reason": reason},
    }
    json_write(folder / "diagnosis.json", diagnosis)
    receipt["report_path"] = str(report.write_report(folder, spec, receipt, ""))
    json_write(folder / "receipt.json", receipt)
    json_write(folder / "continuation.json", {"retry_job": None, "source_job": jid, "at": ended})
    set_status(root, jid, "FAILED", reason=reason, error_class=code, ended_at=ended,
               receipt=str(folder / "receipt.json"))
    event(root, "ORGAN_HEALTH_FAILED", jid, error_class=code, reason=reason)
    watch.request_tick(root)


def organ_health_ready(root: Path, jid: str, spec: dict[str, Any]) -> bool:
    """Persist one bounded, restart-safe readiness wait, separate from execution time."""
    state = job_status(root, jid)
    now = datetime.now(timezone.utc)
    since = watch.parse(state.get("organ_wait_since"))
    if since and (now - since).total_seconds() >= organ_jobs.HEALTH_WAIT_SECONDS:
        fail_organ_health(root, jid, spec, "organ_health_timeout",
                          f"Organ {spec.get('organ')} was not ready for {organ_jobs.HEALTH_WAIT_SECONDS}s: "
                          + str(state.get("reason") or "health unavailable"))
        return False
    next_check = watch.parse(state.get("organ_health_next_check_at"))
    if next_check and now < next_check:
        return False
    try:
        ok, hold = organ_jobs.ready(spec)
    except organ_jobs.HealthConfigurationError as exc:
        fail_organ_health(root, jid, spec, exc.code, str(exc))
        return False
    except Exception as exc:
        fail_organ_health(root, jid, spec, "organ_health_check_error", f"{type(exc).__name__}: {str(exc)[:300]}")
        return False
    if not ok:
        since = since or now
        set_status(root, jid, "QUEUED", reason=hold, wait_reason=hold,
                   organ_wait_since=since.isoformat(),
                   organ_health_deadline_at=(since + timedelta(seconds=organ_jobs.HEALTH_WAIT_SECONDS)).isoformat(),
                   organ_health_next_check_at=(now + timedelta(seconds=organ_jobs.HEALTH_RETRY_SECONDS)).isoformat())
        return False
    if since:
        set_status(root, jid, "QUEUED", reason="organ ready", wait_reason=None,
                   organ_wait_since=None, organ_health_deadline_at=None, organ_health_next_check_at=None)
    return True


# Jobs already seen finished are not looked at again by the scheduler (owner 2026-12-26, group 1 of audit 2: ~590 status.json were stat'ed twice a
# second although a finished job does not come back by itself). The only way back is `requeue` (another process): it touches RESCAN_MARKER, which
# empties the memo; a full look at every folder also happens once a day.
RESCAN_MARKER = "schedule-rescan.request"
TERMINAL_RECHECK_SECONDS = 24 * 3600
_FINISHED: dict[str, dict[str, Any]] = {}      # str(root) -> {"stamp": float, "names": set}


def _finished_names(root: Path) -> set[str]:
    memo = _FINISHED.setdefault(str(root), {"stamp": 0.0, "names": set()})
    try:
        marker = (root / RESCAN_MARKER).stat().st_mtime
    except OSError:
        marker = 0.0
    if marker > memo["stamp"] or time.time() - memo["stamp"] > TERMINAL_RECHECK_SECONDS:
        memo["names"] = set()
        memo["stamp"] = time.time()
    return memo["names"]


def schedule(root: Path, running: dict[str, tuple[threading.Thread, dict[str, Any]]]) -> list[str]:
    """Start every queued job that fits the slot limits; children (deeper) first, then FIFO."""
    reap(running)
    onboard=set(running)
    queued = []
    seen: dict[str, dict[str, Any]] = {}
    finished = _finished_names(root)
    for folder in (root / "jobs").glob("jx-*"):
        if folder.name in finished and folder.name not in running:
            continue
        if folder.name not in running:
            seen[folder.name] = json_read_safe(folder / "status.json", {}) or {}
            if seen[folder.name].get("state") in TERMINAL:
                finished.add(folder.name)
        current = seen.get(folder.name, {}).get("state")
        if current in ("QUEUED","RUNNING"):
            onboard.add(folder.name)
        if current != "QUEUED":
            continue
        spec = json_read_safe(folder / "spec.json")
        if not spec or not job_published(folder, spec):
            continue
        if (folder / "cancel.request").exists():
            set_status(root, folder.name, "CANCELLED", reason="cancelled in queue")
            continue
        held = daily_token_cap.project_hold_refusal(root, spec)
        if held:
            set_status(root, folder.name, "CANCELLED", reason=held)
            continue
        nb = spec.get("not_before")
        if nb and datetime.fromisoformat(nb) > datetime.now(timezone.utc):
            continue  # back-off after a transient failure
        if spec.get("agent") in blocked_agents_for(root, spec) or is_model_blocked(root, spec.get("agent") or "", spec.get("model") or "", spec):
            spec = reroute_blocked(root, folder, spec)
            if spec is None:
                continue
        dep = spec.get("after")
        if spec.get("loop_review_of"):
            author_spec = json_read_safe(job_dir(root, spec["loop_review_of"]) / "spec.json", {}) or {}
            if not author_spec.get("agent") or author_spec.get("agent") == spec.get("agent"):
                set_status(root, folder.name, "CANCELLED", reason="independent reviewer unavailable after routing")
                continue
        if dep:
            if (spec.get("loop_key") and spec.get("loop_review_of") == dep and spec.get("role") == "review"
                    and spec.get("mode") == "audit"):
                prior_spec = json_read_safe(job_dir(root, dep) / "spec.json", {}) or {}
                prior_status = json_read_safe(job_dir(root, dep) / "status.json", {}) or {}
                prior_receipt = json_read_safe(job_dir(root, dep) / "receipt.json", {}) or {}
                if not prior_spec.get("loop_key") or prior_spec.get("order_id") != spec.get("order_id"):
                    verdict, effective = "FAILED", None
                elif prior_status.get("state") not in TERMINAL:
                    verdict, effective = "WAIT", None
                elif (prior_status.get("state") == "SUCCEEDED" and
                      (prior_receipt.get("tests") or {}).get("verdict") == "PASS" and
                      (prior_receipt.get("tests") or {}).get("verified_by_hub") and
                      (prior_receipt.get("tests") or {}).get("tested_head") == prior_receipt.get("git_head") and
                      (prior_receipt.get("tests") or {}).get("tested_dirty") is False and
                      prior_receipt.get("git_head") == spec.get("ref")):
                    verdict, effective = "SUCCEEDED", dep
                else:
                    verdict, effective = "FAILED", None
            else:
                verdict, effective = continuation_verdict(root, dep, spec)
            if verdict == "FAILED":
                set_status(root, folder.name, "CANCELLED", reason=f"dependency {dep} exhausted")
                continue
            if verdict == CONTINUABLE:
                # The predecessor failed but left a snapshot (a scope violation, a kill). Only a job that
                # CONTINUES from that snapshot (a code job on `--after` + `--ref @after`) may start: a
                # reader still waits for a green predecessor (K12, owner 2026-12-22).
                if not (spec.get("mode") == "code" and spec.get("allow_edits") and spec.get("ref") == "@after"):
                    set_status(root, folder.name, "CANCELLED",
                               reason=f"dependency {dep} failed without a green result")
                    continue
            elif verdict != "SUCCEEDED":
                continue
            waiting = False
            for other in spec.get("also_after") or []:
                ov, _eff = resolve_dependency(root, other)
                if ov == "FAILED":
                    set_status(root, folder.name, "CANCELLED", reason=f"dependency {other} exhausted")
                    waiting = None
                    break
                if ov not in ("SUCCEEDED", CONTINUABLE):
                    waiting = True
            if waiting is None or waiting:
                continue
            if spec.get("needs_tests_pass"):
                # A successful repair ends in an audit job. Its verified code
                # parent owns the test receipt required by the original review.
                test_job = effective
                effective_spec = json_read_safe(job_dir(root, effective) / "spec.json", {}) or {}
                if effective_spec.get("loop_review_of"):
                    test_job = effective_spec["loop_review_of"]
                test_receipt = json_read_safe(job_dir(root, test_job) / "receipt.json", {}) or {}
                test_spec = json_read_safe(job_dir(root, test_job) / "spec.json", {}) or {}
                tests = test_receipt.get("tests") or {}
                if test_spec.get("loop_key"):
                    # A loop repair must PROVE its tests: verdict PASS, run by the hub, on exactly the commit and clean tree that was tested.
                    tv = "PASS" if (tests.get("verdict") == "PASS" and tests.get("verified_by_hub")
                                    and tests.get("tested_head") == test_receipt.get("git_head")
                                    and tests.get("tested_dirty") is False) else None
                    cancelled = tv != "PASS"
                else:
                    # Everything else keeps master's contract: only a hub-run FAIL/ERROR cancels the review. Requiring PASS here (an earlier
                    # round of the loop branch did) cancels reviews of text plans (analyze -> review, no tests at all) and of orders whose hub
                    # run said NO_TESTS_DECLARED - found by the final safe-to-merge review, 2026-10-14.
                    tv = tests.get("verdict")
                    cancelled = tv in ("FAIL", "ERROR")
                if cancelled:
                    set_status(root, folder.name, "CANCELLED", reason=f"dependency {effective}: tests run by the hub: {tv}")
                    continue
            if spec.get("ref") == "@after":
                eff_rec = json_read(job_dir(root, effective) / "receipt.json")
                if eff_rec.get("mode") == "code":
                    ev = eff_rec.get("git_evidence") or {}
                    if not ev.get("committed_delta") or ev.get("working_tree_dirty"):
                        set_status(root, folder.name, "CANCELLED",
                                   reason=f"dependency {effective} has no committed clean artifact")
                        continue
        queued.append((-int(spec.get("depth") or 0), urgency_rank(spec), folder.stat().st_mtime, folder.name, spec))
    started = []
    cfg = slot_config(root)
    cfg["effective_total"] = effective_total(cfg)
    cfg["remote_hosts"] = remote_host.load_hosts(root)
    kanban.reconcile(root,onboard,sys.modules.get(__name__))
    inherited = foreign_running(root, set(running), seen)                 # jobs still draining under the predecessor supervisor
    for _, _, _, jid, spec in kanban.dispatch(root,queued,sys.modules.get(__name__)):
        # Intake validation did not exist for jobs already queued when a model
        # policy changed. Re-check at the last scheduler boundary, after all
        # dependencies are satisfied but before slot reservation or launch.
        spec = reroute_coding_ceiling(root, job_dir(root, jid), spec)
        if spec is None:
            continue
        spec = reroute_coding_floor(root, job_dir(root, jid), spec)
        archive_refusal = seshat_archive_guard.launch_refusal(spec, root=root)
        if archive_refusal:
            set_status(root, jid, "CANCELLED", reason=archive_refusal[:300])
            continue
        # Reserve crossing is independent of the live slot cap: at the 5h reserve
        # line Claude's backoff is 0, so can_start would hide reroute/wait.
        budget_key = budget_key_of(spec["agent"], spec.get("model") or "")
        assessment = budget.assess(budget_key)
        if assessment.state == budget.EXHAUSTED:
            if not spec.get("agent_locked"):
                rerouted = reroute_exhausted(root, job_dir(root, jid), spec)
                if rerouted is not None:
                    spec = rerouted
                    budget_key = budget_key_of(spec["agent"], spec.get("model") or "")
                    assessment = budget.assess(budget_key)
            if assessment.state == budget.EXHAUSTED:
                hold_for_reserve(root, jid, budget_key, assessment)
                continue
        gate = inflight_gate(root, spec, running, inherited)
        if gate:       # would cross the reserve line once the jobs already running finish drawing: wait, how many run at once follows the headroom
            if (json_read_safe(job_dir(root, jid) / "status.json", {}) or {}).get("wait_reason") != gate["wait"]:
                set_status(root, jid, "QUEUED", wait_reason=gate["wait"])
            continue
        if spec.get("kind") == "organ":
            # An organ job waits for its tool's own health gate (e.g. the local Whisper
            # service and its VRAM) before it occupies a slot; it never starts a provider.
            if not can_start(spec, [s for _, s in running.values()] + inherited, cfg):
                continue
            if not organ_health_ready(root, jid, spec):
                continue
        if spec.get("order_id"):
            import order_hold                  # a whole order past 1 M ordinary tokens: a panel warning by default (owner 2026-12-22); his 'hold' mode still waits
            held = order_hold.check(root, spec)
            if held:
                if (json_read_safe(job_dir(root, jid) / "status.json", {}) or {}).get("wait_reason") != held["wait"]:
                    set_status(root, jid, "QUEUED", wait_reason=held["wait"])
                    event(root, "ORDER_TOKEN_HOLD", jid, order_id=held["order_id"], spent=held["spent"], allowed=held["allowed"])
                continue
        active_specs = [s for _, s in running.values()] + inherited
        if can_start(spec, active_specs, cfg):
            cap = daily_token_cap.admission(root, spec, active_specs)
            if cap and cap.get("action") == "wait":
                continue
            if cap:
                reason = str(cap.get("reason") or "DAILY_PAID_TOKEN_CAP_BLOCKED")
                set_status(root, jid, "CANCELLED", reason=(f"{reason}: spent={cap.get('spent_tokens')} "
                           f"limit={cap.get('limit_tokens')} reset={cap.get('reset_at')}"))
                event(root, "DAILY_PAID_TOKEN_CAP", jid, reason=reason, spent=cap.get("spent_tokens"),
                      limit=cap.get("limit_tokens"), reset_at=cap.get("reset_at"))
                continue
            refusal = loop_budget_refusal(root, jid, spec, [s for _, s in running.values()] + inherited)
            if refusal:
                set_status(root, jid, "CANCELLED", reason=refusal)
                continue
            t = threading.Thread(target=_run_job, args=(root, jid), name=jid)
            try:
                t.start()
            except RuntimeError as exc:  # "can't start new thread": the machine is out of resources, retry next cycle
                event(root, "THREAD_START_FAILED", jid, error=str(exc)[:120])
                break
            running[jid] = (t, spec)
            started.append(jid)
    return started


def self_repair_enabled(root: Path) -> bool:
    """Plan repair is on by default; AIYE_PLAN_SELF_REPAIR=off disables it. root kept for call-site compatibility."""
    import hub_plan_loop
    return hub_plan_loop.enabled()


def _safe_plan_tick(root: Path) -> None:
    """One plan-loop scan that must never raise into the supervisor schedule pass."""
    if not self_repair_enabled(root):
        return
    try:
        import hub_plan_loop
        hub_plan_loop.tick(root, lambda r, raw_: submit(r, raw_, internal=True), json_read_safe, json_write)
    except Exception as exc:
        event(root, "PLAN_LOOP_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")


def _supervisor_dispatch(root: Path, running: dict[str, tuple[threading.Thread, dict[str, Any]]]) -> list[str]:
    """Advance plan repairs, then dispatch queued jobs even if the tick failed."""
    if (root/"swarm-pending").is_dir():
        try:
            import swarm_native
            swarm_native.tick(root,sys.modules[__name__])
        except Exception as exc:
            event(root,"SWARM_TICK_ERROR",error=str(exc)[:180])
    _safe_plan_tick(root)
    return schedule(root, running)


def pipeline_tests_ref(spec: dict[str, Any], git_head_at_start: str = "", *, loop_repair: bool = False) -> str:
    """Git ref used to resolve the project's declared tests (safe-shell prefixes and hub run_tests)."""
    if loop_repair:
        return str(spec.get("tests_ref") or spec.get("ref_sha") or git_head_at_start or spec.get("ref") or "HEAD")
    if spec.get("ref") == "@after":
        return str(spec.get("ref_sha") or spec.get("tests_ref") or spec.get("ref") or "HEAD")
    return str(spec.get("ref_sha") or spec.get("base_sha") or spec.get("ref") or "HEAD")


def delivered_status_enabled() -> bool:
    """HUB-DELIVERED-STATUS-001 is on by default; AIYE_DELIVERED_STATUS=off restores the old needs_approval=FAILED behaviour."""
    return os.environ.get("AIYE_DELIVERED_STATUS", "on").strip().lower() != "off"


LIMITS_EVERY_SECONDS = 600  # idle cadence; a hot provider is refreshed every COLLECT_FAST_SECONDS


def limits_loop(root: Path) -> None:
    """Real plan limits into the ledger. One supervisor loop, no extra scheduler:
    idle providers every 10 minutes, a provider at >=50% or with a RUNNING job every 2."""
    sys.path.insert(0, str(SOURCE.parents[1] / "limits-reader"))
    last_collected: dict[str, float] = {}
    while not HANDOVER.is_set():
        try:
            import limits_collect
            newest_used = {p: max((w["used_fraction"] for w in budget.window_assessments(p)), default=None)
                           for p in budget.WINDOWS}
            running = {agent for agent, load in agent_load(root).items() if load["running"]}
            due = budget.providers_due_for_collect(
                last_collected=last_collected, now=time.time(),
                newest_used=newest_used, running=running)
            res = limits_collect.collect_all(due) if due else {}
            now_ts = time.time()
            for name in due:
                last_collected[name] = now_ts
            if res:
                bad = {k: v for k, v in res.items() if isinstance(v, dict) and "error" in v}
                event(root, "LIMITS_COLLECTED" if not bad else "LIMITS_PARTIAL",
                      claude=res.get("claude"), codex=res.get("codex"), codex2=res.get("codex2"),
                      cursor=res.get("cursor"), opencode=res.get("opencode"), token_totals=res.get("token_totals"))
        except Exception as exc:  # noqa: BLE001
            event(root, "LIMITS_ERROR", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        try:
            outside_hub.tick(root, emit=lambda kind, **fields: event(root, kind, **fields))
        except Exception as exc:  # noqa: BLE001
            event(root, "OUTSIDE_HUB_ERROR", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        try:
            # once a day: cheap liveness of every tool on AORUS (tool_inventory.json -> state/tool-inventory/status.json)
            import tool_inventory
            if (doc := tool_inventory.tick(root)):
                event(root, "TOOL_INVENTORY_CHECKED", **tool_inventory.summary(root),
                      live=sum(1 for v in doc["tools"].values() if v["status"] == "live"))
        except Exception as exc:  # noqa: BLE001
            event(root, "TOOL_INVENTORY_ERROR", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        try:
            # models_check.check() throttles the actual `opencode models` call to once per CACHE_SECONDS on
            # its own, so calling it every COLLECT_FAST_SECONDS here costs nothing extra (HUB-MODEL-GONE-001).
            problems = models_check.check(root)
            if problems.get("missing"):
                event(root, "MODEL_PROBLEMS_FOUND", missing=[m["model"] for m in problems["missing"]])
        except Exception as exc:  # noqa: BLE001
            event(root, "MODEL_CHECK_ERROR", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        HANDOVER.wait(budget.COLLECT_FAST_SECONDS)


def evolution_worker(root: Path) -> None:
    """Independent low-frequency learning loop; never blocks the dispatch scheduler."""
    backlog_tick_counter = 0
    while not HANDOVER.is_set():
        try:
            mem = memory_status()
            can_dispatch = ((mem["free_gb"] is None or mem["free_gb"] >= 1.4)
                            and (mem["commit_free_gb"] is None or mem["commit_free_gb"] >= 3.5))
            deltas = evolution_cycle.tick(root, dispatch=can_dispatch, max_cases=3)
            if deltas:
                event(root, "EVOLUTION_PROGRESS", cases=deltas)
            admitted = repair_review.finish(root)            # merged by the owner and now running: the cycle's own gate closes the case
            if admitted:
                event(root, "EVOLUTION_ADMITTED", cases=admitted)
            running_now = sum(v["running"] for v in agent_load(root).values())
            if repair_review.restart_if_due(root, running_now):    # after an owner merge: orderly stop when idle, the watchdog restarts
                event(root, "RESTART_AFTER_REPAIR_MERGE")
            backlog_tick_counter += 1
            if backlog_tick_counter >= 2:
                backlog_tick_counter = 0
                try:
                    import backlog_watcher
                    processed = backlog_watcher.tick(root)
                    for p in processed:
                        event(root, "BACKLOG_READY_ITEM_QUEUED", **p)
                except Exception as exc:
                    event(root, "BACKLOG_WATCHER_ERROR", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        except Exception as exc:
            event(root, "EVOLUTION_LOOP_ERROR", error_type=type(exc).__name__)
        try:
            import sleepwalk  # B5: the hub starts a run of project work on an idle limit (own cadence inside, journal in state/sleepwalk)
            sw_row = sleepwalk.tick(root, submit_fn=lambda r, raw_: submit(r, raw_, internal=True))
            if sw_row and (sw_row.get("event") or sw_row.get("order_id") or sw_row.get("start_error")):
                event(root, "SLEEPWALK", **{k: sw_row[k] for k in ("event", "order_id", "order", "verdict", "pr_url", "start_error", "reason") if k in sw_row})
        except Exception as exc:  # noqa: BLE001 - the supervisor never fails on this
            event(root, "SLEEPWALK_ERROR", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        try:
            import host_procs  # janitor of chat-started host processes: drops finished ones 2 h after the end
            host_procs.gc()
        except Exception as exc:  # noqa: BLE001
            event(root, "HOST_PROCS_GC_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        try:
            import pr_continuation
            item = pr_continuation.tick(
                root, write=json_write, lookup=pipeline.find_existing_order, git=git,
                is_ancestor=lambda repo, old, tip: subprocess.run(
                    ["git", "-C", str(repo), "merge-base", "--is-ancestor", old, tip],
                    capture_output=True, timeout=10).returncode == 0,
                queue=lambda r, order: pipeline.create_order(
                    r, order, submit, lambda rr, j: json_read(job_dir(rr, j) / "spec.json")),
            )
            if item and item.get("verdict") in {"RELEASED", "RECONCILE_REQUIRED"}:
                event(root, "PR_CONTINUATION", order_id=item["order_id"], verdict=item["verdict"],
                      released_order=item.get("released_order"))
        except Exception as exc:
            event(root, "PR_CONTINUATION_ERROR", error_type=type(exc).__name__)
        HANDOVER.wait(30)


def daemon(root: Path, takeover: bool = False, force_source: bool = False) -> None:
    root_init(root)
    enforce_live_source(root, "daemon", force=force_source)
    with daemon_lock(root, takeover) as lock:
        started_at = _process_created_at()
        started_monotonic = time.monotonic()
        parent_pid = os.getppid()
        previous = json_read_safe(root / "supervisor.json", {}) or {}
        if previous.get("pid") != os.getpid() and previous.get("status") in ("RUNNING", "STOPPING"):
            last_kind = None
            last_at = previous.get("updated_at")
            previous_created = previous.get("created_at") or ""
            with contextlib.suppress(OSError, ValueError):
                for line in (root / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines():
                    rec = json.loads(line)
                    if rec.get("pid") == previous.get("pid") and rec.get("at", "") >= previous_created and rec.get("kind") in ("SUPERVISOR_STOPPED", "SUPERVISOR_HANDOVER"):
                        last_kind = rec["kind"]
                    last_at = rec.get("at", last_at)
            if last_kind is None:
                event(root, "SUPERVISOR_PREVIOUS_DIED", pid=previous.get("pid"),
                      created_at=previous.get("created_at"), parent_pid=previous.get("parent_pid"),
                      source_sha=previous.get("source_sha"), last_event_at=last_at)
        source_sha = None
        with contextlib.suppress(Exception):
            source_sha = git(SOURCE.parents[2], "rev-parse", "HEAD")
        event(root, "SUPERVISOR_STARTED", pid=os.getpid(), source_sha=source_sha)
        proxy = None
        with contextlib.suppress(Exception):
            proxy = tyumgu_proxy.start_default()               # 127.0.0.1 only; refuses everything while the owner's gate is closed
        close_qwen_doors = None
        with contextlib.suppress(Exception):
            import qwen4_gateway                               # OpenClaw's door to the local Qwen4; 429 when all server slots are busy
            close_qwen_doors = qwen4_gateway.stop_default
            qwen4_gateway.start_default()
        reachability.start(root, on_change=provider_change(root), stop=HANDOVER)
        threading.Thread(target=limits_loop, args=(root,), name="limits", daemon=True).start()
        threading.Thread(target=evolution_worker, args=(root,), name="evolution", daemon=True).start()
        threading.Thread(target=watch.worker, args=(root, HANDOVER, lambda kind, **f: event(root, kind, **f)), name="watch", daemon=True).start()
        import chat_follow
        threading.Thread(target=chat_follow.worker, args=(root, HANDOVER, lambda kind, **f: event(root, kind, **f)), name="chat-follow", daemon=True).start()
        import tab_wait
        threading.Thread(target=tab_wait.worker, args=(root, HANDOVER, lambda kind, **f: event(root, kind, **f)), name="tab-wait", daemon=True).start()
        threading.Thread(target=provider_catalog.worker, args=(root, HANDOVER, lambda kind, **f: event(root, kind, **f)), name="provider-catalog", daemon=True).start()
        threading.Thread(target=plan_sweep_worker, args=(root,), name="plan-sweep", daemon=True).start()
        threading.Thread(target=local_llm.idle_worker, args=(root, HANDOVER, lambda kind, **f: event(root, kind, **f)), name="local-llm-idle", daemon=True).start()
        import ci_runner
        threading.Thread(target=ci_runner.worker, args=(root, HANDOVER, lambda kind, **f: event(root, kind, **f)), name="ci-runner-sweep", daemon=True).start()
        with contextlib.suppress(Exception):
            import warm_dispatch   # warm workers for the ChatGPT facade (hub_call without 2 s of Python start); clients fall back when absent
            warm_dispatch.start(root, HANDOVER, lambda kind, **f: event(root, kind, **f))
        try:
            dashboard.start_thread(root)  # http://127.0.0.1:8765, read-only view
        except OSError as exc:  # port taken: the hub must still run
            event(root, "DASHBOARD_NOT_STARTED", error=str(exc)[:120])
        with contextlib.suppress(Exception):
            repaired = recover_state(root)
            if repaired:
                event(root, "STATE_REPAIRED", repairs=repaired[:40], count=len(repaired))
        interrupt_orphans(root)
        running: dict[str, tuple[threading.Thread, dict[str, Any]]] = {}
        stopping = False
        last_schedule_error = 0.0
        last_outage_tick = float("-inf")
        last_web_order_sweep = float("-inf")
        while True:
            if (root / "stop.request").exists():
                (root / "stop.request").unlink(missing_ok=True)
                stopping = True  # finish running jobs, start no new ones
            if not HANDOVER.is_set() and (root / "handover.request").exists():
                req = json_read_safe(root / "handover.request", {}) or {}
                if req.get("pid") != os.getpid():
                    # a successor asked for the queue: stop scheduling, free the port/lock/loops at once, keep draining OUR jobs
                    HANDOVER.set()
                    stopping = True
                    # Both Qwen4 doors share one arbiter. Retire them before
                    # releasing the queue lock; already accepted streams drain.
                    if close_qwen_doors:
                        close_qwen_doors()
                    with contextlib.suppress(Exception):
                        dashboard.stop()
                    if proxy is not None:
                        with contextlib.suppress(Exception):
                            proxy.shutdown()
                            proxy.server_close()
                    event(root, "SUPERVISOR_HANDOVER", pid=os.getpid(), successor=req.get("pid"), draining=sorted(running))
                    lock.release()
            if stopping:
                reap(running)
            else:
                try:
                    try:
                        last_web_order_sweep = sweep_web_orders_if_due(
                            root, lambda raw_: submit(root, raw_, internal=True), last_web_order_sweep)
                    except Exception as exc:  # noqa: BLE001 - a bad web order must not stop dispatch
                        event(root, "WEB_ORDER_SWEEP_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
                    try:
                        if time.monotonic() - last_outage_tick >= OUTAGE_TICK_SECONDS:
                            last_outage_tick = time.monotonic()
                            outage_closed = provider_outage.tick(root)["closed"]
                        else:
                            outage_closed = []
                        for prov in outage_closed:   # close a provider that stopped answering; probe it after 1 h, then every 3 h; reopen when it is back
                            event(root, "PROVIDER_OUTAGE_CLOSED", provider=prov)
                    except Exception as exc:  # noqa: BLE001 - the watch must not stop dispatch
                        event(root, "PROVIDER_OUTAGE_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
                    try:
                        auth_registry.tick(root)   # checks the owner's logins/tokens in a background thread when they are due
                    except Exception as exc:  # noqa: BLE001 - the watch must not stop dispatch
                        event(root, "AUTH_REGISTRY_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
                    _supervisor_dispatch(root, running)
                except Exception as exc:  # noqa: BLE001 - one bad file or a resource error must not kill the supervisor
                    if time.monotonic() - last_schedule_error > 60:
                        last_schedule_error = time.monotonic()
                        event(root, "SCHEDULE_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
            slots_cfg = slot_config(root)
            json_write(root / (f"supervisor-draining-{os.getpid()}.json" if HANDOVER.is_set() else "supervisor.json"), {
                "schema": "AIYE_LOCAL_EXEC_SUPERVISOR_v0.2",
                "pid": os.getpid(), "updated_at": utc(),
                "status": "DRAINING" if HANDOVER.is_set() else "STOPPING" if stopping else "RUNNING", "root": str(root),
                "source_sha": source_sha, "source_root": str(SOURCE.parents[2]),
                "parent_pid": parent_pid, "created_at": started_at,
                "image_name": Path(sys.executable).name,
                "active_jobs": sorted(running), "slots_total": displayed_slots_total(slots_cfg),
                "slots_configured": slots_cfg["total"], "memory": memory_status(), "gpu": gpu_status()})
            if stopping and not running:
                break
            time.sleep(0.5)
        if HANDOVER.is_set():                      # the successor owns supervisor.json now: leave it alone
            (root / f"supervisor-draining-{os.getpid()}.json").unlink(missing_ok=True)
            event(root, "SUPERVISOR_DRAINED", pid=os.getpid())
            event(root, "SUPERVISOR_STOPPED", pid=os.getpid(), reason="handover_drain",
                  uptime_s=round(time.monotonic() - started_monotonic, 1))
            return
        json_write(root / "supervisor.json", {
            "schema": "AIYE_LOCAL_EXEC_SUPERVISOR_v0.1",
            "pid": os.getpid(), "updated_at": utc(),
            "status": "STOPPED", "root": str(root), "source_sha": source_sha, "source_root": str(SOURCE.parents[2]),
            "parent_pid": parent_pid, "created_at": started_at,
            "image_name": Path(sys.executable).name})
        event(root, "SUPERVISOR_STOPPED", pid=os.getpid(), reason="stop_request",
              uptime_s=round(time.monotonic() - started_monotonic, 1))

HEARTBEAT_STALE_SECONDS = 15
START_ALIVE_GRACE_SECONDS = 600   # `start`: a live RUNNING supervisor counts as up for this long


def _process_created_at() -> str:
    if os.name != "nt":
        return utc()
    from ctypes import wintypes
    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    api = ctypes.windll.kernel32
    if not api.GetProcessTimes(api.GetCurrentProcess(), ctypes.byref(created), ctypes.byref(exited),
                               ctypes.byref(kernel), ctypes.byref(user)):
        return utc()
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return datetime.fromtimestamp(ticks / 10_000_000 - 11_644_473_600, timezone.utc).isoformat(timespec="seconds")


def requeue(root: Path, jid: str) -> str:
    """Put a job whose agent never ran back in the queue under the SAME id (no duplicate). Refused once the agent has launched:
    then use a new submit with retry_of=<id> so the partial work is not overwritten."""
    folder = job_dir(root, jid)
    st = json_read_safe(folder / "status.json", {}) or {}
    if not st:
        raise ValueError("unknown or unreadable job: run `executor.py recover` first")
    if (folder / "launch.json").exists():
        raise ValueError("the agent already ran in this job: submit a new job with retry_of=" + jid)
    # A job the HUB cancelled because a dependency failed never ran; once that dependency is retried it can wait again (B20 m8-m10 after the
    # 2026-10-13 restart). A cancel by the owner (cancel.request) stays cancelled.
    dep_cancelled = (st.get("state") == "CANCELLED" and str(st.get("reason") or "").startswith("dependency ")
                     and not (folder / "cancel.request").exists())
    if st.get("state") not in ("FAILED", "INTERRUPTED", "QUEUED") and not dep_cancelled:
        raise ValueError(f"job is {st.get('state')}: nothing to requeue")
    receipt = folder / "receipt.json"
    if receipt.exists():
        receipt.replace(folder / ("receipt.prev-" + uuid.uuid4().hex[:6] + ".json"))
    st.update({"state": "QUEUED", "updated_at": utc(), "queued_at": utc(), "requeued": True})
    for key in ("exit_code", "reason", "diagnosis", "quality", "receipt", "worker_crashed"):
        st.pop(key, None)
    for key in ("organ_wait_since", "organ_health_deadline_at", "organ_health_next_check_at", "wait_reason", "error_class", "ended_at"):
        st.pop(key, None)
    json_write(folder / "status.json", st)
    with contextlib.suppress(OSError):
        (root / RESCAN_MARKER).write_text(jid, encoding="utf-8")     # the running supervisor forgets which jobs it saw finished
    event(root, "REQUEUED", jid)
    return "QUEUED"


def project_forecast(root: Path, remaining: int | None = None, prefix: str = "", backlog: str = "", parallel: int = 0) -> dict[str, Any]:
    """Project-level forecast (B17 3): remaining items x measured cost of one accepted item, with ranges (rework.project_forecast).
    `remaining` is the number of open backlog items; if omitted, `backlog` (a markdown file under the projects root) is counted with rework.count_open_items."""
    counted = None
    if remaining is None:
        if not backlog:
            raise ValueError("pass remaining=<open items> or backlog=<markdown file with numbered items>")
        path = Path(backlog).resolve()
        if not str(path).lower().startswith(str(ecology_preflight.PROJECTS_ROOT.resolve()).lower()) or path.suffix.lower() != ".md" or not path.is_file():
            raise ValueError("backlog must be an existing .md file under the projects root")
        remaining = counted = rework.count_open_items(path.read_text(encoding="utf-8", errors="replace"))
    records = jobstats.load_records(root)
    rows = jobstats.summarize(records, include_experiments=False)
    out = rework.project_forecast(records, rows, int(remaining), prefix=prefix, parallel=parallel)
    if counted is not None:
        out["remaining_counted_from"] = {"file": backlog, "open_items": counted, "note": "rough count of numbered items not marked DONE/CLOSED/OBSOLETE"}
    return out


def job_published(folder: Path, spec: dict[str, Any]) -> bool:
    """Older jobs predate the marker; new submissions require its exact job ID."""
    return (not spec.get("publication_protocol") or
            (json_read_safe(folder / "published.json", {}) or {}).get("job_id") == folder.name)


def _orphan_repo_evidence(folder: Path) -> tuple[str, str] | None:
    marker = json_read_safe(folder / "repo-intake.json", {}) or {}
    if not marker:
        spec = json_read_safe(folder / "spec.json", {}) or {}
        if spec.get("repo_state") == "created":
            marker = {"name": spec.get("new_repo"), "repo": spec.get("repo"),
                      "initial_head": spec.get("initial_repo_head")}
    name, head, recorded_repo = marker.get("name"), marker.get("initial_head"), marker.get("repo")
    if not all(isinstance(value, str) for value in (name, head, recorded_repo)):
        return None
    try:
        repo = ecology_preflight.new_repo_path(name)
    except ValueError:
        return None
    return (str(repo), head) if recorded_repo == str(repo) and repo.exists() else None


def _record_orphan_repo_once(root: Path, jid: str, repo: str, initial_head: str) -> None:
    """The event log itself is the durable deduplication record."""
    path = root / "logs" / "events.jsonl"
    with _append_lock:
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("kind") == "ORPHAN_REPO_KEPT" and record.get("job_id") == jid:
                    return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": utc(), "kind": "ORPHAN_REPO_KEPT", "job_id": jid,
                                     "repo": repo, "initial_head": initial_head},
                                    ensure_ascii=False, sort_keys=True) + "\n")


def recover_state(root: Path) -> list[dict[str, str]]:
    """Repair what a crash or power loss left behind, keeping every job ID (so nobody has to resubmit and create a
    duplicate). An unpublished new-repo intake is kept for review. A damaged status.json is rebuilt from the receipt if there is one;
    a published job that never launched goes back to QUEUED; a launched job without a receipt is INTERRUPTED.
    Damaged auxiliary files are renamed *.corrupt, not deleted. Runs at supervisor start and via `executor.py recover`."""
    fixed: list[dict[str, str]] = []
    sup = root / "supervisor.json"
    if sup.exists() and json_read_safe(sup) is None:
        sup.replace(sup.with_name("supervisor.json.corrupt"))
        fixed.append({"job": "-", "what": "supervisor.json was damaged: set aside"})
    for folder in sorted((root / "jobs").glob("jx-*")):
        jid = folder.name
        # A live submit can be between spec.json and the final publish marker.
        # The per-job guard waits for it; a crash releases the guard.
        if not folder.exists():
            continue
        with ecology_preflight._creation_guard(_publication_lock(folder)):
            if not folder.exists():
                continue
            spec = json_read_safe(folder / "spec.json", {}) or {}
            if (folder / "repo-intake.json").exists() and spec and job_published(folder, spec):
                (folder / "repo-intake.json").unlink(missing_ok=True)
            if (folder / "repo-intake.json").exists() and not (folder / "published.json").exists():
                evidence = _orphan_repo_evidence(folder)
                if evidence:
                    _record_orphan_repo_once(root, jid, *evidence)
                fixed.append({"job": jid, "what": "incomplete intake: evidence kept"})
                continue
            if spec.get("publication_protocol") and not job_published(folder, spec):
                if spec.get("new_repo"):
                    evidence = _orphan_repo_evidence(folder)
                    if evidence:
                        _record_orphan_repo_once(root, jid, *evidence)
                    fixed.append({"job": jid, "what": "incomplete publication: evidence kept"})
                else:
                    shutil.rmtree(folder)
                    fixed.append({"job": jid, "what": "incomplete publication: job discarded"})
                continue
        for name in ("receipt.json", "diagnosis.json", "manifest.json", "launch.json", "ecology_preflight.json"):
            path = folder / name
            if path.exists() and json_read_safe(path) is None:
                path.replace(folder / (name + ".corrupt"))
                fixed.append({"job": jid, "what": f"{name} was damaged: set aside"})
        st = folder / "status.json"
        if st.exists() and json_read_safe(st) is not None:
            continue
        spec = json_read_safe(folder / "spec.json")
        if not spec:
            fixed.append({"job": jid, "what": "spec.json unreadable: left alone"})
            continue
        receipt = json_read_safe(folder / "receipt.json")
        if receipt:
            state, why = str(receipt.get("state") or "FAILED"), "status.json was damaged by a crash; state taken from the receipt"
        elif not (folder / "launch.json").exists():
            state, why = "QUEUED", "status.json was damaged by a crash and the job never launched: back in the queue under the same id"
        else:
            state, why = "INTERRUPTED", "status.json was damaged by a crash after the job launched; no receipt"
        json_write(st, {"job_id": jid, "state": state, "agent": spec.get("agent"), "mode": spec.get("mode"),
                        "updated_at": utc(), "recovered": True, "recovered_reason": why})
        event(root, "STATE_RECOVERED", jid, state=state, reason=why)
        fixed.append({"job": jid, "what": f"status.json rebuilt as {state}: {why}"})
    return fixed


def supervisor_health(root: Path) -> dict[str, Any] | None:
    """supervisor.json as written, plus whether the heartbeat is fresh. The file keeps saying RUNNING (and listing active
    jobs) after the process dies, so `doctor` must not report it as alive: on 2026-10-12 a dead supervisor looked RUNNING
    for an hour (memory exhaustion is the likely cause) and the dashboard was gone."""
    path = root / "supervisor.json"
    if not path.exists():
        return None
    d = json_read_safe(path)
    if not isinstance(d, dict):
        return {"status": "DEAD", "alive": False, "heartbeat_age_s": None,
                "note": "supervisor.json is damaged (crash or power loss); `executor.py start` repairs it and brings the hub back"}
    try:
        age = time.time() - datetime.fromisoformat(d["updated_at"]).timestamp()
    except Exception:  # noqa: BLE001
        age = None
    d["heartbeat_age_s"] = None if age is None else round(age)
    d["alive"] = age is not None and age < HEARTBEAT_STALE_SECONDS and d.get("status") in ("RUNNING", "STOPPING")
    if d.get("status") in ("RUNNING", "STOPPING") and not d["alive"]:
        d["status_as_written"] = d["status"]
        d["status"] = "DEAD"
        d["note"] = "heartbeat is stale: the process is gone; `executor.py start` brings it back (queue and receipts are intact)"
    return d


def supervisor_python() -> str:
    """Keep Windows supervisor dependencies independent of the calling MCP/CLI's Python."""
    if os.name != "nt":
        return sys.executable
    # Same installed runtime as aiye-exec.cmd and AIYE-Executor-Watchdog.
    # A caller using bare uv Python must not silently move the Hub out of it.
    default = Path.home() / "AppData" / "Local" / "Programs" / "Python" / "Python314" / "python.exe"
    python = Path(os.environ.get("AIYE_HUB_PYTHON") or default)
    if not python.is_file():
        raise RuntimeError(f"Hub Python unavailable: {python}; set AIYE_HUB_PYTHON to the installed Hub runtime")
    return str(python)


def start_daemon(root: Path, takeover: bool = False, force_source: bool = False) -> int:
    root_init(root)
    enforce_live_source(root, "restart" if takeover else "start", force=force_source)
    current = root / "supervisor.json"
    if current.exists() and not takeover:
        d = json_read_safe(current, {}) or {}
        if d.get("status") == "RUNNING":
            try:
                updated = datetime.fromisoformat(d["updated_at"]).timestamp()
                # T-6 24.11.2026: the dispatch loop can stall for minutes (heartbeat 20-130 s old) while the
                # supervisor is alive and still holds the lock, so a relaunch can only fail with "did not acquire
                # lock" and the watchdog reported a false 0x2. A live RUNNING pid is healthy within the grace window;
                # beyond it the old relaunch/alarm path still runs.
                if time.time() - updated < START_ALIVE_GRACE_SECONDS and _pid_alive(int(d["pid"])):
                    return int(d["pid"])
            except Exception:
                pass
    log = root / "logs" / "supervisor-output.log"
    args = ([supervisor_python(), str(SOURCE), "--root", str(root), "daemon"] + (["--takeover"] if takeover else [])
             + (["--force-source"] if force_source else []))
    pid = None
    if os.name == "nt":
        try:
            pid = _launch_via_wmi(root, takeover, force_source)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            # 2026-10-13: Claude Desktop killed its descendant supervisor on update.
            event(root, "SUPERVISOR_LAUNCH_FALLBACK", reason=f"{type(exc).__name__}: {str(exc)[:180]}")
    if pid is None:
        with log.open("ab") as out:
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW) if os.name == "nt" else 0
            child = subprocess.Popen(args, cwd=str(SOURCE.parent), stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=subprocess.STDOUT, shell=False,
                                     creationflags=flags, close_fds=True, start_new_session=os.name != "nt")
            pid = child.pid
    deadline = time.monotonic() + HANDOVER_WAIT_SECONDS + 10 if takeover else time.monotonic() + 15
    while time.monotonic() < deadline:
        hb = json_read_safe(current, {}) or {}
        if hb.get("pid") == pid and hb.get("status") in ("RUNNING", "STOPPING") and hb.get("created_at"):
            try:
                if (time.time() - datetime.fromisoformat(hb["updated_at"]).timestamp() < HEARTBEAT_STALE_SECONDS
                        and _pid_alive(pid)):
                    return pid
            except (ValueError, KeyError):
                pass
        time.sleep(0.2)
    raise RuntimeError(f"supervisor {pid} did not acquire lock and write a fresh heartbeat")


def start_daemon_soft(root: Path, record: dict[str, Any]) -> dict[str, Any]:
    """start_daemon AFTER an order/plan is already persisted (issue #59): a supervisor that is slow to take the lock must not turn an
    accepted order into `job_id=null`. The answer keeps the order id and says the supervisor is not confirmed yet."""
    try:
        return {**record, "supervisor": {"started": True, "pid": start_daemon(root)}}
    except RuntimeError as exc:
        return {**record, "supervisor": {"started": False, "error": str(exc)[:300]},
                "partial_acceptance": "ORDER_ACCEPTED_SUPERVISOR_NOT_CONFIRMED: the order and its jobs are persisted and QUEUED; "
                                      "do NOT resubmit - they start when the supervisor takes the lock (check `aiye-exec order-status`)"}


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        return True
    # Windows os.kill(pid, 0) is not a reliable liveness probe.
    result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                            capture_output=True, text=True, errors="replace", creationflags=NO_WINDOW)
    return result.returncode == 0 and f'"{pid}"' in (result.stdout or "")


def _launch_via_wmi(root: Path, takeover: bool, force_source: bool = False) -> int:
    """WMI owns the process tree, not the caller that may be killed by Desktop updates."""
    pythonw = Path(supervisor_python()).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise RuntimeError("pythonw.exe unavailable")
    command = subprocess.list2cmdline([str(pythonw), str(SOURCE.parent / "supervisor_launcher.pyw"), str(root)]
                                      + (["--takeover"] if takeover else []) + (["--force-source"] if force_source else []))
    quoted = lambda s: s.replace("'", "''")
    # No ProcessStartupInformation: its ShowWindow type is rejected by WMI (0x80041005, verified live 2026-10-14: the first version of this
    # launcher fell back every time). pythonw has no window anyway.
    script = (f"$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine='{quoted(command)}';"
              f"CurrentDirectory='{quoted(str(SOURCE.parent))}'}}; "
              "@{ReturnValue=$r.ReturnValue;ProcessId=$r.ProcessId}|ConvertTo-Json -Compress")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                             base64.b64encode(script.encode("utf-16le")).decode("ascii")],
                            capture_output=True, text=True, errors="replace", timeout=20, creationflags=NO_WINDOW)
    if result.returncode:
        raise RuntimeError(result.stderr[-180:] or f"PowerShell exited {result.returncode}")
    response = json.loads(result.stdout)
    if response.get("ReturnValue") != 0 or not response.get("ProcessId"):
        raise RuntimeError(f"WMI Create returned {response}")
    return int(response["ProcessId"])

def why(root: Path, jid: str, sample_seconds: float = 5.0) -> dict[str, Any]:
    """Explain a job. Finished: its diagnosis (computed from the logs for older jobs).
    Running: is it working or waiting — CPU of its process tree, log growth, probable MCP hang."""
    folder = job_dir(root, jid)
    if not folder.exists():
        raise SystemExit("unknown job")
    st, spec = job_status(root, jid), json_read(folder / "spec.json")
    out: dict[str, Any] = {"job_id": jid, "state": st["state"], "agent": spec["agent"],
                           "model": spec.get("model") or "(cli default)", "model_tier": spec.get("model_tier"),
                           "attempt": spec.get("attempt", 1), "retry_of": spec.get("retry_of")}
    if st["state"] == "RUNNING":
        started = datetime.fromisoformat(st["started_at"])
        out["running_seconds"] = int((datetime.now(timezone.utc) - started).total_seconds())
        out["deadline_seconds"] = spec["max_seconds"]
        out["live"] = diagnose.live_snapshot(folder, st.get("pid"), sample_seconds)
        return out
    dpath = folder / "diagnosis.json"
    if dpath.exists():
        out["diagnosis"] = json_read(dpath)
    elif (folder / "receipt.json").exists() and (json_read_safe(folder / "receipt.json", {}) or {}).get("error_class") == completion_contract.MISSING_CODE:
        r = json_read(folder / "receipt.json")
        out["diagnosis"] = {"class": "required_artifact_missing", "outcome": "recoverable_technical", "autorepair": "none",
                            "explanation": r.get("reason"), "missing": r.get("missing_required"),
                            "fix": "the agent finished but the artifacts/sections the caller declared mandatory are missing: resubmit with the gap named in the prompt, or drop the requirement"}
    elif (folder / "receipt.json").exists():
        r = json_read(folder / "receipt.json")
        seconds = (datetime.fromisoformat(r["ended_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds()
        prompt = (folder / "prompt.txt").read_text(encoding="utf-8")
        rec_trace = None
        if r.get("turns_used") is not None or (folder / "trace.jsonl").exists():
            rec_trace = {k: r.get(k) for k in ("turns_used", "loop_suspect", "loop_pattern",
                                               "edits_count", "tests_run_count")}
            rec_trace["from_stream"] = (folder / "trace.jsonl").exists()
        out["diagnosis"] = diagnose.classify(spec, r["state"], r.get("exit_code"), _tail(folder / "stdout.log"),
                                             _tail(folder / "stderr.log"), seconds, len(prompt),
                                             trace=rec_trace)
        out["computed_now"] = True
    if out.get("diagnosis") is None and st["state"] in ("SUCCEEDED", "CANCELLED"):
        out["diagnosis"] = None
        out["note"] = "no problem detected (exit 0 proves completion, not correctness)"
    return out


def print_job(root: Path, jid: str) -> None:
    folder = job_dir(root, jid)
    gate = (json_read_safe(folder / "spec.json", {}) or {}).get("top_gate")
    if gate:
        # Older jobs (recorded before HUB-TOPGATE-002) have no cap_used field: show it as 0%.
        print(f"top_gate: mode={gate.get('mode')} needs_top={gate.get('needs_top')} "
              f"cap_used={(gate.get('cap_used') or 0.0):.0%} reasons={', '.join(gate.get('reasons') or []) or '-'}")
    print(json.dumps({"status": job_status(root, jid),
                      "receipt": json_read(folder / "receipt.json")
                      if (folder / "receipt.json").exists() else None},
                     ensure_ascii=False, indent=2))

INTAKE_HINTS = (
    (json.JSONDecodeError, "an input JSON file is not valid JSON: check the file named in the message (a BOM is accepted; "
                           "truncated or hand-edited content is not)"),
    (FileNotFoundError, "an input file does not exist: pass an absolute path"),
    (UnicodeDecodeError, "an input file is not UTF-8 text"),
)


def record_intake_failure(argv: list[str], exc: BaseException) -> dict[str, Any]:
    """A failed call must end in a typed, complete, machine-readable answer, never in a bare traceback: callers (ChatGPT,
    Hestia) cannot act on a truncated traceback. The full traceback is kept in a job-less receipt under intake-failures/."""
    import traceback
    root = DEFAULT_ROOT
    for i, a in enumerate(argv):
        if a == "--root" and i + 1 < len(argv):
            root = Path(argv[i + 1])
    hint = next((h for cls, h in INTAKE_HINTS if isinstance(exc, cls)), None)
    kind = "BAD_INPUT" if hint else "REFUSED" if isinstance(exc, ValueError) else "INTERNAL"
    receipt = {"schema": "AIYE_EXEC_INTAKE_FAILURE_v0.1", "at": utc(), "ok": False, "job_id": None,
               "error_class": type(exc).__name__, "kind": kind, "message": str(exc)[:1500], "hint": hint,
               "argv": argv[:40], "traceback": "".join(traceback.format_exception(exc))[-6000:], "source_sha": None}
    with contextlib.suppress(Exception):
        receipt["source_sha"] = git(SOURCE.parents[2], "rev-parse", "HEAD")
    path = None
    with contextlib.suppress(Exception):
        folder = root / "intake-failures"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"if-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}.json"
        json_write(path, receipt)
    receipt["receipt_path"] = str(path) if path else None
    receipt.pop("traceback", None)  # the stdout answer stays short; the receipt keeps the whole traceback
    return receipt


def plan_estimator(root: Path, urgency: str):
    """Per-move estimate for plan.forecast: which agent/model the hub would pick now, its budget state, and a duration from the hub's
    own job statistics (median seconds of finished jobs with the same agent/model/role) - or a stated default."""
    rows: list[dict[str, Any]] | None = None

    def estimate(move: dict[str, Any]) -> dict[str, Any]:
        nonlocal rows
        if rows is None:
            try:
                rows = jobstats.summarize(jobstats.load_records(root), include_experiments=False)
            except Exception:  # noqa: BLE001
                rows = []
        kind = "code" if move["produces"] == "branch" else ("code-review" if move["role"] == "review" else "reasoning")
        try:
            if move.get("agent_hint") in FREE_ANSWER_AGENTS and move["produces"] == "branch":
                raise ValueError(f"ANSWER_ONLY_PROVIDER: {move['agent_hint']} cannot edit a repository")
            if move.get("agent_hint") in PROVIDERS:          # the planner named an executor: estimate for THAT one, as accept will use it
                r = {"agent": move["agent_hint"], "model": ""}
            else:
                r = route({"kind": kind, "fast_path": False, "long_context": False, "structured": False, "sensitive": False, "avoid": [],
                           "mode": "code" if move["produces"] == "branch" else "audit",
                           "allow_edits": move["produces"] == "branch", "repo": move.get("repo") or (str(root) if move["produces"] == "branch" else None),
                           "role": move["role"]}, root)
        except ValueError as exc:
            return {"agent": None, "model": "", "seconds": plan.DEFAULT_SECONDS, "basis": "default", "budget_state": None,
                    "note": str(exc)[:120]}
        agent = r["agent"]
        model, tier, _ = resolve_model(agent, kind, {"urgency": urgency}, from_rule=r["model"], role=move["role"], role_source="explicit",
                                       mode="code" if move["produces"] == "branch" else "audit", prompt_chars=len(move["prompt"]))
        row = next((x for x in rows if (x["agent"], x["model"], x["role"]) == (agent, model or "(cli default)", move["role"])
                    and not x["experiment"] and x["median_seconds"]), None)
        state = None
        with contextlib.suppress(Exception):
            state = budget.assess(agent).state
        base = row["median_seconds"] if row else plan.DEFAULT_SECONDS
        fp = rework.first_pass(rows, agent, model, move["role"])
        exp = rework.expected(base, fp["p"], rework.review_seconds(rows))
        return {"agent": agent, "model": model, "tier": tier, "seconds": base,
                "basis": f"median of {row['n']} jobs" if row else "default", "budget_state": state,
                "p_first_pass": fp["p"], "p_basis": fp["basis"], "optimistic_seconds": exp["optimistic"], "expected_seconds": exp["expected"],
                "pessimistic_seconds": exp["pessimistic"], "rework_cycles": exp["cycles"]}
    return estimate


def plan_job_state(root: Path):
    import swarm_native
    return lambda jid: (json_read_safe(job_dir(root, jid) / "status.json", {}) or swarm_native.waiting_state(root,jid)).get("state", "?")


def plan_job_answer(root: Path):
    def answer(jid: str) -> str:
        with contextlib.suppress(OSError):
            return (job_dir(root, jid) / "stdout.log").read_text(encoding="utf-8", errors="replace")
        return ""
    return answer


def plan_refresh(root: Path, plan_id: str) -> dict[str, Any]:
    rec = plan._load(root, plan_id)
    cfg = slot_config(root)
    return plan.ingest(root, plan_id, plan_job_state(root), plan_job_answer(root), plan_estimator(root, rec["urgency"]),
                       parallel=max(1, effective_total(cfg) // 2))


def plan_sweep_worker(root: Path, interval: float = 60.0) -> None:
    """Ingest plans left in PLANNING, in its OWN thread: a forecast reads thousands of job reports (route -> quality_order -> jobstats) and run
    in the dispatch loop it stopped the supervisor's heartbeat for minutes (first live run 2026-11-24, 15 backlog plans)."""
    while not HANDOVER.is_set():
        with contextlib.suppress(Exception):
            for pid_ in plan.sweep(root, lambda p_: plan_refresh(root, p_)):
                event(root, "PLAN_INGESTED", plan_id=pid_)
        for pid_ in plan.pending_follow_ups(root):       # plans made from an order: accept, or hand the order to one author (2026-12-09)
            with contextlib.suppress(Exception):
                rec_ = plan.follow_up(root, pid_, submit, lambda o: pipeline.create_order(
                    root, o, submit, lambda r, j: json_read(job_dir(r, j) / "spec.json"),
                    estimate=plan_estimator(root, str(o.get("urgency") or "now"))))
                event(root, "PLAN_FOLLOW_UP", plan_id=pid_, state=rec_.get("state"), fallback_order_id=rec_.get("fallback_order_id"))
        HANDOVER.wait(interval)


def main(argv: list[str] | None = None) -> None:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list[:1] == ["kanban"]:
        return kanban.main(args_list[1:], sys.modules[__name__])
    if args_list[:1] == ["swarm"]:
        import swarm_cli
        return swarm_cli.main(args_list[1:], hub=sys.modules[__name__])
    try:
        _main(argv)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - see record_intake_failure
        answer = record_intake_failure(args_list, exc)
        print(json.dumps(answer, ensure_ascii=False))
        print(f"{answer['error_class']}: {answer['message'][:300]}", file=sys.stderr)
        raise SystemExit(2)


def _main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="AIYE local bounded CLI executor")
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = p.add_subparsers(dest="action", required=True)
    doc_ = sub.add_parser("doctor", help="no args: hub self-check. `doctor review <bug_id> [--max-tokens N] [--model M] [--allow-edits]`: the owner's manual work on ONE bug report")
    doc_.add_argument("review_args", nargs="*", help="review <bug_id>")
    doc_.add_argument("--max-tokens", type=int, default=bugreports.DOCTOR_DEFAULT_TOKENS, help="token cap for the whole review (default 1,000,000)")
    doc_.add_argument("--model", default=None, help="model override for the doctor job")
    doc_.add_argument("--allow-edits", action="store_true", help="let the doctor change code (default: diagnosis only)")
    sub.add_parser("hosts", help="probe configured SSH audit workers")
    outside_ = sub.add_parser("outside", help="read-only list of agent CLIs outside the hub")
    outside_.add_argument("--json", action="store_true", help="machine-readable observations")
    sub.add_parser("surplus", help="read-only subscription surplus per provider")
    tabs_ = sub.add_parser("tabs", help="read-only: chat tabs open now and where (HYDRA tab registry): tabs list|get")
    tabs_.add_argument("tabs_action", choices=["list", "get", "send", "status", "read", "say",
                                               "uzda-start", "uzda-status", "uzda-stop", "uzda-result"],
                       help="send ORDER_ID ADDRESS: put a READY web order's line into that open chat (no Send); status DELIVERY_ID; "
                            "read CHAT_LINK [--turns N]; uzda-start --mode zero|conducted [--lead LINK --task TEXT] WORKER_LINK...; "
                            "uzda-status|uzda-stop [SESSION_ID]; uzda-result DELIVERY_ID")
    tabs_.add_argument("address", nargs="?", default="")
    tabs_.add_argument("address2", nargs="*", default=[])
    tabs_.add_argument("--turns", type=int, default=10)
    tabs_.add_argument("--mode", default="")
    tabs_.add_argument("--lead", default="")
    tabs_.add_argument("--task", default="")
    tabs_.add_argument("--max-turns", type=int, default=6)
    tabs_.add_argument("--q", default="")
    tabs_.add_argument("--window", default="")
    tabs_.add_argument("--project", default="")
    tabs_.add_argument("--host", default="")
    tabs_.add_argument("--fresh-only", action="store_true")
    tabs_.add_argument("--limit", type=int, default=100)
    tabs_.add_argument("--json", action="store_true")
    cir_ = sub.add_parser("ci-runner", help="self-hosted GitHub Actions runners on Mint: status|ensure|stop|sweep|missing (ci_runner.py); run ensure BEFORE ordering CI work")
    cir_.add_argument("rest", nargs=argparse.REMAINDER)
    ou_ = sub.add_parser("outreach", help="hub writes first: preview (read-only, dry-run) | register PROJECT CHANNEL ADDRESS | pending")
    ou_.add_argument("ou_action", choices=["preview", "register", "pending"])
    ou_.add_argument("ou_args", nargs="*", default=[])
    ou_.add_argument("--label", default="")
    sub.add_parser("sleepwalk-preview", help="read-only: what sleepwalk would take now (project-map source forced on, dry-run); starts nothing")
    pm_ = sub.add_parser("project-map", help="read-only: projects seen in the last 7 days of jobs -> canonical repos, backlogs, open issues, offers rule; writes project_map.json")
    pm_.add_argument("--days", type=int, default=7)
    pm_.add_argument("--no-issues", action="store_true", help="skip gh issue list")
    pm_.add_argument("--json", action="store_true")
    oc_ = sub.add_parser("order-continue", help="owner: release an order paused by ORDER_TOKEN_HOLD (another order_hold_tokens)")
    oc_.add_argument("order_id")
    sub.add_parser("daily-cap-status",help="read-only Hestia paid-executor daily token-cap status")
    st_ = sub.add_parser("start")
    st_.add_argument("--quiet", action="store_true", help="print nothing (scheduled watchdog: no console, exit code must stay 0)")
    st_.add_argument("--force-source", action="store_true", help="start even if this checkout is not the one named in <root>/live_source.json")
    dm_ = sub.add_parser("daemon", help=argparse.SUPPRESS)
    dm_.add_argument("--takeover", action="store_true")
    dm_.add_argument("--force-source", action="store_true", help="run even if this checkout is not the one named in <root>/live_source.json")
    sls_ = sub.add_parser("set-live-source", help="record the one checkout start/daemon/restart may run from (HUB-LIVE-SOURCE-GUARD-001); the hub's own data, not committed")
    sls_.add_argument("--path", required=True, type=Path, help="root of the live checkout, e.g. C:\\projects\\aorus-ecosystem-live")
    sls_.add_argument("--branch", default="master")
    gc_ = sub.add_parser("grant-command", help="OWNER ONLY: let delegated claude jobs run commands starting with PREFIX for N hours (e.g. one project's python.exe)")
    gc_.add_argument("--prefix", required=True)
    gc_.add_argument("--hours", type=float, required=True)
    gc_.add_argument("--reason", required=True)
    rc2_ = sub.add_parser("revoke-command", help="withdraw a command grant")
    rc2_.add_argument("--prefix", required=True)
    sub.add_parser("commands", help="list the active command grants")
    ssp_ = sub.add_parser("safe-shell-prefixes", help="read-only self-check: the Bash prefixes a mode=code job would get in this repo, without submitting a job (HUB-SAFE-SHELL-002)")
    ssp_.add_argument("--repo", type=Path, default=None, help="resolve the project's own .aiye/pipeline.json test commands too; omit for the static defaults only")
    ssp_.add_argument("--ref", default="HEAD", help="base ref the project's pipeline config is read from (default HEAD)")
    gck_ = sub.add_parser("guard-check", help="read-only: would the SESHAT archive guard admit this repo/ref/SHA? Runs the same evaluation as submit, writes nothing; exit 0 admitted or not applicable, 3 refused")
    gck_.add_argument("--repo", type=Path, required=True)
    gck_.add_argument("--ref", default="")
    gck_.add_argument("--ref-sha", dest="ref_sha", default="")
    gck_.add_argument("--ticket", default="")
    gck_.add_argument("--role", default="analyze")
    gck_.add_argument("--mode", default="")
    gck_.add_argument("--edits-source", dest="edits_source", action="store_true", help="treat the job as mutating (coding)")
    rst_ = sub.add_parser("restart", help="start a NEW supervisor that takes the queue at once; the old one frees the lock and port, drains its own running jobs and exits (no stall)")
    rst_.add_argument("--force-source", action="store_true", help="restart even if this checkout is not the one named in <root>/live_source.json")
    sub.add_parser("stop")
    rq_ = sub.add_parser("requeue", help="put a job whose agent never ran back in the queue under the same id")
    rq_.add_argument("job_id")
    con_ = sub.add_parser("continue",
                           help="submit a new author job that continues from a failed/killed job's snapshot "
                                "(never discard work; the scope is widened by the paths the job touched outside it)")
    con_.add_argument("job_id")
    con_.add_argument("--path-scope", dest="path_scope", action="append", default=None,
                      help="repository-relative path prefix the new job may edit; repeatable "
                           "(default: the old scope widened by the paths the predecessor touched outside it)")
    con_.add_argument("--ticket", default=None, help="work-line key (default: the predecessor's ticket)")
    con_.add_argument("--agent", default=None, help="carrier for the continuation (default: the predecessor's)")
    con_.add_argument("--model", default=None, help="model for the continuation (default: the predecessor's)")
    con_.add_argument("--max-seconds", dest="max_seconds", type=int, default=None)
    con_.add_argument("--prompt", default=None, help="extra instruction for the continuation")
    pl_ = sub.add_parser("plan", help="goal -> planner job -> moves + forecast; see plan.py (PLAN.json = goal, references, scenarios, repo, urgency)")
    pl_.add_argument("path", type=Path)
    ps_ = sub.add_parser("plan-status", help="state of a plan (ingests the planner's answer once it has finished)")
    ps_.add_argument("plan_id")
    pa_ = sub.add_parser("plan-accept", help="the owner's ONE decision: turn the proposed moves into jobs")
    pa_.add_argument("plan_id")
    pa_.add_argument("--by", default="owner")
    od_ = sub.add_parser("order", help="ONE call for a whole chain: author -> hub-run tests -> review (-> publish, stage 2); see ORDER.json format in pipeline.py")
    od_.add_argument("path", type=Path)
    os_ = sub.add_parser("order-status", help="state of every step of an order and an overall verdict")
    os_.add_argument("order_id")
    wo_ = sub.add_parser("web-order", help="pull-model orders executed by a ChatGPT chat")
    wos = wo_.add_subparsers(dest="web_order_action", required=True)
    woc = wos.add_parser("create")
    woc.add_argument("--file", type=Path, help="web-order JSON (or use the flags below)")
    woc.add_argument("--ticket")
    woc.add_argument("--decision-id", default=None)
    woc.add_argument("--role", choices=web_order.ROLES)
    woc.add_argument("--kind", choices=web_order.ROLES, help="alias for --role")
    woc.add_argument("--title")
    woc.add_argument("--instructions")
    woc.add_argument("--repo", default=None)
    woc.add_argument("--ref", default=None)
    woc.add_argument("--result-format", choices=web_order.FORMATS)
    woc.add_argument("--test-cmd", default=None)
    woc.add_argument("--stop-condition", action="append", default=[])
    woc.add_argument("--max-cycles", type=int, default=3)
    wor = wos.add_parser("ready")
    wor.add_argument("order_id")
    wog = wos.add_parser("get")
    wog.add_argument("order_id")
    wol = wos.add_parser("list")
    wol.add_argument("--status", choices=web_order.STATUSES, default=None)
    won = wos.add_parser("next")
    won.add_argument("--json", action="store_true", help="print only JSON; {\"order\":null} when empty")
    wosu = wos.add_parser("submit")
    wosu.add_argument("order_id")
    wosu.add_argument("--branch", default="")
    wosu.add_argument("--drive-url", default="")
    wosu.add_argument("--summary", required=True)
    wosu.add_argument("--claimed-test", action="append", default=[])
    wosu.add_argument("--chat-model-setting", default="")
    wosu.add_argument("--effort", default="")
    wosu.add_argument("--tool-calls-total", type=int, default=0)
    wosu.add_argument("--started-at", default="")
    wosu.add_argument("--ended-at", default="")
    wosu.add_argument("--chat-url", default="")
    wop = wos.add_parser("progress")
    wop.add_argument("order_id"); wop.add_argument("--note", default="")
    wop.add_argument("--tool-calls-so-far", type=int, default=0)
    wop.add_argument("--chat-model-setting", default=""); wop.add_argument("--effort", default="")
    wod = wos.add_parser("defer")
    wod.add_argument("job_id")
    wost = wos.add_parser("stats")
    wost.add_argument("--by", choices=("setting", "role", "size_bucket"), default="setting")
    woi = wos.add_parser("ingest")
    woi.add_argument("order_id")
    woi.add_argument("path", type=Path)
    wov = wos.add_parser("verify")
    wov.add_argument("order_id")
    tag_ = sub.add_parser("task-agent", add_help=False, help="post a task to a Proteus actor (gh issue + Proteus claim); human tasks go to google-tasks instead")
    tag_.add_argument("task_agent_args", nargs=argparse.REMAINDER)
    blg_ = sub.add_parser("backlog", add_help=False, help="project backlog: locate|add|get|search|update (backlog_ops.py); a task, idea or 'later' goes here")
    blg_.add_argument("backlog_args", nargs=argparse.REMAINDER)
    bp_ = sub.add_parser("backlog-pull", help="manually turn an owner-authorized READY backlog item into an order")
    bp_.add_argument("item")
    bp_.add_argument("--backlog", type=Path, default=SOURCE.parents[2] / "backlogs" / "llm-hub.md")
    wt_ = sub.add_parser("watch", help="hub self-watch (every 20 min by the supervisor): --status shows the last summary and its age; --once collects now (no notice); --set key=value (e.g. enabled=false, telegram=false)")
    wt_.add_argument("--status", action="store_true")
    wt_.add_argument("--once", action="store_true", help="collect live and print; writes nothing, notifies nobody")
    wt_.add_argument("--set", dest="set_", default="", metavar="KEY=VALUE")
    cf_ = sub.add_parser("chat-follow", help="plan following: write into a ChatGPT chat once all its hub jobs are finished. "
                         "list | add <chat link> [jx-...] [--label NAME] | stop <chat link> | tick (one pass now, really sends) | off | on")
    cf_.add_argument("cf_action", choices=["list", "add", "stop", "tick", "off", "on"])
    cf_.add_argument("chat", nargs="?", default="")
    cf_.add_argument("jobs", nargs="*", default=[])
    cf_.add_argument("--label", default="")
    sub.add_parser("recover", help="repair state files damaged by a crash/power loss (keeps job ids; runs at every supervisor start)")
    a = sub.add_parser("submit")
    a.add_argument("--agent", choices=PROVIDERS + (AUTO,), default="claude")
    a.add_argument("--kind", choices=KINDS, default="unknown")
    a.add_argument("--fast-path", action="store_true")
    a.add_argument("--long-context", action="store_true")
    a.add_argument("--structured", action="store_true")
    a.add_argument("--sensitive", action="store_true")
    a.add_argument("--mode", choices=("audit", "code"), default=None,
                   help="default (owner 2026-12-24): code with edits allowed; pass --mode audit explicitly for read-only")
    a.add_argument("--host", default="local", help="explicit audit worker (for example lenovo); remote code is P3")
    a.add_argument("--allow-edits", action="store_true")
    a.add_argument("--prompt-file", type=Path, default=None)
    a.add_argument("--organ", default=None, help="run a non-LLM organ (e.g. transcribe) instead of a coding agent")
    a.add_argument("--source", default=None, help="organ source: path, drive:ID, url:, youtube:, plaud:<id>")
    a.add_argument("--language", default="ru")
    a.add_argument("--deliver-inbox", action="store_true", help="deliver a transcript into the Archivarius inbox")
    a.add_argument("--expected-outputs", dest="expected_outputs", action="append", default=None,
                   help="path or glob that must exist and be non-empty when the job ends; repeatable")
    a.add_argument("--effort", default=None, choices=completion_contract.EFFORTS,
                   help="reasoning effort: claude --effort, codex model_reasoning_effort (max -> xhigh); other agents record effort_applied=false; omit = CLI default")
    a.add_argument("--require-artifact", dest="required_artifacts", action="append", default=None,
                   help="file/glob (relative to the job workspace) that must exist and be non-empty, else FAILED REQUIRED_ARTIFACT_MISSING; repeatable")
    a.add_argument("--require-section", dest="required_sections", action="append", default=None,
                   help="heading that must be present with text under it in the answer (or a required .md/.txt artifact); repeatable")
    a.add_argument("--acceptance-criteria-file", type=Path, default=None,
                   help="JSON list of PREDECLARED objective acceptance checks (required for publication READY)")
    a.add_argument("--repo", default=None)
    a.add_argument("--new-repo", dest="new_repo", default=None,
                   help="create or reuse C:\\projects\\<name> as the job's Git repository")
    a.add_argument("--in-place", dest="in_place", action="store_true", default=None,
                   help="code job works in the project's own folder on its current branch (no worktree), changes left uncommitted; "
                        "claude/codex/codex2 only, clean tree required, one such job per project (see in_place.py)")
    a.add_argument("--ref", default=None)
    a.add_argument("--max-seconds", type=int, default=None, help="wall-clock limit; default 3600 (3600 for the local provider)")
    a.add_argument("--max-turns", type=int, default=None, help="omit to let the hub pick a sensible turn budget (default 100; a role/agent floor may raise a small explicit value)")
    a.add_argument("--client", default="AIYE")
    a.add_argument("--chat", default=None, help="human name of the calling chat, shown on the job card (the session id itself is read from the environment)")
    a.add_argument("--purpose", default="")
    a.add_argument("--model", default="")
    a.add_argument("--model-tier", choices=LADDER + ("default",), default=None,
                   help="cheap | standard | premium | extra; picks the model from models.json (default = the CLI's own)")
    a.add_argument("--extra-high", action="store_true", help="use the extra-high review model (Astra for auto reviews)")
    a.add_argument("--role", default=None, help="implement | fix | review | analyze | plan | classify")
    a.add_argument("--unit-size", dest="unit_size", choices=SIZE_BUCKETS, default=None,
                   help="tiny|small|medium|large|xlarge: known unit size for routing (default: classify from prompt length; only an explicit value changes the rung)")
    a.add_argument("--after", default=None, help="job id this one waits for (runs only if it SUCCEEDED)")
    a.add_argument("--ticket", default=None, help="work-line key, e.g. HYDRA-CHAT-CONTINUATION-BUTTON-001")
    a.add_argument("--allow-command", dest="allow_commands", action="append", default=None,
                   help="claude only: a command prefix the job may run; honoured only if the OWNER granted it (grant-command)")
    a.add_argument("--decision-id", default=None, help="id from `recommend`, links the receipt to the recommendation")
    a.add_argument("--experiment", default=None, help="why this unusual model/role pairing is deliberate; silences advice")
    a.add_argument("--reason", default=None, help="why the order goes to the hub: parallelize | other_model | independent_judge | long_running | needs_local_access | other (optional; recorded, counted in `stats`)")
    a.add_argument("--reason-note", dest="reason_note", default=None, help="free text for --reason other (or detail)")
    a.add_argument("--order-source", dest="order_source", default=None, help="who orders: chatgpt_facade | hestia | cli | ... (default: derived from --client)")
    a.add_argument("--escalation-reason", default=None, help="failed or rework lower-rung job id from this ticket/order, with context")
    a.add_argument("--urgent", action="store_true", default=False, help="the order must run now: passes a paid executor that the weekly pace gate closed to low-priority orders (pacing.json)")
    a.add_argument("--owner-approved", default=None, help="owner's reason for overriding the binding model guard; recorded on job and event")
    a.add_argument("--project-target", dest="project_target", default=None, help="semantic project name for ecology preflight")
    a.add_argument("--ref-sha", dest="ref_sha", default=None, help="expected commit at --ref; mismatch blocks stale runs")
    a.add_argument("--authority-pointer", dest="authority_pointer", default=None,
                   help="local file path (Archivarius/Proteus pointer) that must exist and be read")
    a.add_argument("--actor-mount", dest="actor_mount", default=None,
                   help="named actor/organ; never auto-MOUNTED without local proof")
    a.add_argument("--require-actor-mount", action="store_true", help="block if actor_mount is not proven mounted")
    a.add_argument("--goal-doc", dest="goal_doc", default=None,
                   help="link to the project / target-image doc (Google Doc); warned about when a project or organ is named without it")
    a.add_argument("--outcome", default=None, help="what must be TRUE at the end (one or two sentences)")
    a.add_argument("--goal-ref", dest="goal_refs", action="append", default=None, help="extra reference link; repeatable")
    a.add_argument("--drive-tools", dest="drive_tools", action="store_true", default=None,
                   help="attach the hub's Google Drive MCP tools to the agent (default: automatic when the job mentions a Drive/Docs link)")
    a.add_argument("--no-drive-tools", dest="drive_tools", action="store_false", help="never attach the Google Drive tools")
    a.add_argument("--tool", dest="tools", action="append", default=None,
                   help="attach a job tool (MCP server) from job_tools.json to the agent: " + ", ".join(job_tools.names()) + "; repeatable")
    a.add_argument("--allow-missing-sources", action="store_true",
                   help="start the agent even when the Google Drive tools are unavailable (default: the job fails SOURCE_UNAVAILABLE)")
    a.add_argument("--auto-plan-if-oversized", action="store_true",
                   help="if oversized_job/too_big advice fires on a code+repo job, hand over to executor_plan instead of queuing one unit")
    a.add_argument("--query", default=None, help="indago-hunt: force a caller-supplied ad hoc search (not a Tasks-and-Trails id)")
    a.add_argument("--task", default=None, help="indago-hunt: force a Tasks-and-Trails task id")
    a.add_argument("--waves", type=int, default=None, help="indago-hunt: wave count (1-70)")
    a.add_argument("--wave-timeout", dest="wave_timeout", type=int, default=None, help="indago-hunt: seconds per model wave")
    a.add_argument("--max-total", dest="max_total", type=int, default=None, help="indago-hunt: hard total seconds")
    a.add_argument("--defer-ok", action="store_true", help="allow a qualifying CHATGPT task to be returned as DEFER_TO_CALLER")
    a.add_argument("--prefer-queue", action="store_true", help="refuse deferral and use the normal queue")
    a.add_argument("--idle-kill", dest="idle_kill", action="store_true", default=None,
                   help="kill this job when it is provably idle (no log growth AND no CPU progress); default on")
    a.add_argument("--no-idle-kill", dest="idle_kill", action="store_false",
                   help="never idle-kill this job (the wall-clock limit still applies)")
    tr_ = sub.add_parser("transcribe", help="queue a Whisper organ job (no LLM): local path, drive:ID, url:, youtube:, plaud:<id>")
    tr_.add_argument("source")
    tr_.add_argument("--language", default="ru")
    tr_.add_argument("--deliver-inbox", action="store_true")
    tr_.add_argument("--ticket", required=True)
    tr_.add_argument("--max-seconds", type=int, default=organ_jobs.ORGAN_MAX_SECONDS)
    tr_.add_argument("--client", default="AIYE")
    tr_.add_argument("--chat", default=None)
    pr_ = sub.add_parser("procedure", help="owner-registered acceptance procedures: list | run <id> | arm <id> | disarm <id>")
    pr_.add_argument("rest", nargs=argparse.REMAINDER)
    j = sub.add_parser("submit-json")
    j.add_argument("path", type=Path)
    ri = sub.add_parser("repo-init", help="create or reuse a Git checkout under AIYE_PROJECTS_ROOT")
    ri.add_argument("name")
    r = sub.add_parser("route", help="show what agent=auto would pick, without submitting")
    r.add_argument("--kind", choices=KINDS, default="unknown")
    r.add_argument("--fast-path", action="store_true")
    r.add_argument("--long-context", action="store_true")
    r.add_argument("--structured", action="store_true")
    r.add_argument("--sensitive", action="store_true")
    c = sub.add_parser("cancel")
    c.add_argument("job_id")
    s = sub.add_parser("show")
    s.add_argument("job_id")
    sub.add_parser("models", help="show the model ladder per CLI with market prices")
    w = sub.add_parser("why", help="diagnose a failed, suspicious or still-running (maybe hung) job")
    w.add_argument("job_id")
    w.add_argument("--sample-seconds", type=float, default=5.0)
    sub.add_parser("list")
    pf_ = sub.add_parser("project-forecast", help="how long until a project is done: open backlog items x measured cost of one accepted item (ranges, rework counted)")
    pf_.add_argument("--remaining", type=int, default=None, help="open items; or use --backlog")
    pf_.add_argument("--backlog", default="", help="markdown file under the projects root; numbered items not marked DONE are counted")
    pf_.add_argument("--prefix", default="", help="ticket prefix that defines the project (e.g. HUB); empty = the whole hub")
    pf_.add_argument("--parallel", type=int, default=0)
    rc = sub.add_parser("recommend", help="read-only: compare ways to get a task done before submitting (planner); see --template")
    rc.add_argument("request", nargs="?", type=Path, help="JSON request file")
    rc.add_argument("--template", action="store_true", help="print a request template and exit")
    rc.add_argument("--no-record", action="store_true", help="do not append to the planner ledger")
    db = sub.add_parser("dashboard", help="one-page dashboard: live at http://127.0.0.1:8765 (served by the supervisor)")
    db.add_argument("--snapshot", type=Path, help="write a self-contained HTML with the current data embedded")
    rp = sub.add_parser("report", help="print the human-readable report of a finished job (what was produced, commits, tests claimed)")
    rp.add_argument("job_id")
    bf = sub.add_parser("backfill-reports", help="write reports for finished jobs that have none (approximate, from the live worktree)")
    bf.add_argument("--limit", type=int, default=20)
    jn = sub.add_parser("janitor", help="list the job worktrees under <root>/worktrees and which of them are safe to remove (dry run; --apply removes)")
    jn.add_argument("--apply", action="store_true", help="actually remove the worktrees judged removable and write <root>/logs/janitor-<date>.json")
    jn.add_argument("--days", type=float, default=worktree_janitor.DEFAULT_JOB_DAYS,
                    help="keep a finished job's worktree for this many days (default %(default)s)")
    jn.add_argument("--other-days", type=float, default=worktree_janitor.DEFAULT_OTHER_DAYS,
                    help="the same for non-job worktrees (integ-*, hand-made checkouts; default %(default)s)")
    jn.add_argument("--keep-last", type=int, default=0, help="always keep the newest K job worktrees, whatever their age")
    jn.add_argument("--no-size", action="store_true", help="skip the on-disk size walk (much faster on a large worktrees folder)")
    jn.add_argument("--json", action="store_true")
    rt = sub.add_parser("rate", help="record whether a finished job's result was good: feeds `stats`")
    rt.add_argument("job_id")
    rt.add_argument("verdict", choices=("accepted", "rework", "rejected"))
    rt.add_argument("--note", default="")
    rt.add_argument("--no-deliver", action="store_true", help="accepted normally merges the job's branch into master; skip that")
    dl = sub.add_parser("deliver", help="merge an accepted code job's aiye/exec-* branch into master, push, remove branch + worktree")
    dl.add_argument("job_id")
    st = sub.add_parser("stats", help="outcomes per (agent, model, role): the evidence behind the advice")
    st.add_argument("--json", action="store_true")
    st.add_argument("--no-experiments", action="store_true")
    uj = sub.add_parser("usage-by-job", help="read-only token attribution and account reconciliation")
    uj.add_argument("--days", type=int, default=7)
    uj.add_argument("--json", action="store_true")
    ev = sub.add_parser("evolution", help="show/advance the separate durable evolution cycle")
    evs = ev.add_subparsers(dest="evolution_action", required=True)
    evs.add_parser("list")
    ev_tick = evs.add_parser("tick")
    ev_tick.add_argument("--no-dispatch", action="store_true")
    ev_admit = evs.add_parser("admit")
    ev_admit.add_argument("case_id")
    ev_admit.add_argument("--verified-sha", required=True)
    ev_admit.add_argument("--owner-approved", action="store_true")
    args = p.parse_args(argv)
    root: Path = args.root
    if args.action == "procedure":
        import procedures
        return procedures.main(args.rest, root=args.root)
    if args.action == "outside":
        rows = [] if os.environ.get("AIYE_OUTSIDE_WATCH", "").lower() == "off" else outside_hub.observe(root)
        print(json.dumps(rows, ensure_ascii=False, indent=2) if args.json else outside_hub.table(rows))
        return
    if args.action == "hosts":
        root_init(root)
        columns = (("host", 12), ("ready", 7), ("ip", 16), ("found_by", 10), ("free_gb", 9), ("slots", 6), ("clis", 28))
        print(" ".join(f"{name:<{width}}" for name, width in columns))
        for item in remote_host.statuses(root):
            values = (item["host"], str(item["ready"]), item.get("ip") or "-", item.get("found_by") or "-",
                      str(item.get("free_gb") if item.get("free_gb") is not None else "-"), str(item["slots"]),
                      ",".join(item["clis"]))
            print(" ".join(f"{value:<{width}}" for value, (_, width) in zip(values, columns)) + " " + item["reason"])
        return
    if args.action == "tabs":
        import tab_registry
        act = args.tabs_action
        if act != "list":
            res = (tab_registry.get_tab(root, args.address) if act == "get" else
                   tab_registry.send_order(root, args.address, (args.address2 or [""])[0]) if act == "send" else
                   tab_registry.send_status(args.address) if act == "status" else
                   tab_registry.chat_read(root, args.address, args.turns) if act == "read" else
                   tab_registry.chat_send(root, args.address, args.task) if act == "say" else
                   tab_registry.uzda_start(root, args.mode, [a for a in [args.address, *args.address2] if a],
                                           args.lead, args.task, args.max_turns) if act == "uzda-start" else
                   tab_registry.uzda_control(root, "status", args.address) if act == "uzda-status" else
                   tab_registry.uzda_control(root, "stop", args.address) if act == "uzda-stop" else
                   tab_registry.uzda_result(args.address))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return
        res = tab_registry.list_tabs(root, args.q, args.window, args.project, args.host,
                                     include_stale=not args.fresh_only, limit=args.limit)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else tab_registry.table(res))
        return
    if args.action == "ci-runner":
        import ci_runner
        raise SystemExit(ci_runner._main(args.rest))
    if args.action == "surplus":
        columns = (("provider", 14), ("window", 8), ("state", 10), ("used", 8), ("reserve", 8), ("usable", 8), ("forecast", 9),
                   ("hours_to_reset", 16), ("headroom", 9), ("bonus", 7),
                   ("eligible", 9), ("age_min", 8))
        print(" ".join(f"{name:<{width}}" for name, width in columns) + " reason")
        now = datetime.now(timezone.utc)
        for provider in budget.WINDOWS:
            s = budget.surplus(provider, now)
            fmt = lambda value: "-" if value is None else f"{value:.3f}"
            values = (provider, str(s["window"] if s["window"] is not None else "-"), s["state"], *(fmt(s[k]) for k in
                      ("used", "reserve", "usable", "forecast", "hours_to_reset", "headroom", "bonus")),
                      str(s["eligible"]), str(s["observed_age_minutes"] if s["observed_age_minutes"] is not None else "-"))
            print(" ".join(f"{value:<{width}}" for value, (_, width) in zip(values, columns)) + f" {s['reason']}")
        print("per-window reserves (AIYE_RESERVE_MODE=%s):" % budget.reserve_mode())
        for provider in budget.WINDOWS:
            bits = [f"{w}m={r:.3f}" for w, r in budget.provider_reserves(provider).items()]
            print(f"  {provider}: " + (", ".join(bits) if bits else f"default={budget.reserve_for(provider):.3f}"))
        return
    if args.action == "outreach":
        import hub_outreach, sleepwalk
        if args.ou_action == "register":
            if len(args.ou_args) != 3:
                raise SystemExit("usage: outreach register PROJECT telegram|local-session ADDRESS [--label NAME]")
            print(json.dumps(hub_outreach.register_address(root, args.ou_args[0].upper(), args.ou_args[1], args.ou_args[2], args.label), ensure_ascii=False))
        elif args.ou_action == "pending":
            for pr_ in hub_outreach.pending(root):
                print(json.dumps(pr_, ensure_ascii=False))
        else:
            pv = sleepwalk.preview(root)
            good = [x for x in pv["providers"] if x.get("ok") and x.get("provider") != "claude"]
            cfg_ = sleepwalk.config(root)
            cfg_["outreach"] = {**cfg_.get("outreach", {}), "enabled": True, "dry_run": True, "chatgpt_web": True}
            rows_ = []
            res = hub_outreach.run(root, cfg_, provider=good[0]["provider"] if good else "preview", provider_hours=None, journal=lambda r_, row: rows_.append(row), persist=False)
            print("provider:", good[0]["provider"] if good else "none idle now (preview assumes one)")
            for row in rows_:
                print(f"[{row['status']}] {row['project']} via {row['channel']} -> {row['to'] or '(no address)'}: {row['text']}")
            if not rows_:
                print("nothing to write: no recipient known (callers.jsonl / sessions) or all in cooldown / never")
        return
    if args.action == "sleepwalk-preview":
        import sleepwalk
        pv = sleepwalk.preview(root)
        for pr in pv["providers"]:
            print(f"provider {pr['provider']:<12} {'OK ' if pr['ok'] else 'no '} {pr['reason'][:110]}")
        for pj in pv["projects"]:
            print(f"project  {pj['id']:<12} {'OK ' if pj['ok'] else 'no '} {pj['reason'][:140]}")
        print("decision:", pv["reason"], json.dumps(pv.get("start"), ensure_ascii=False) if pv.get("start") else "")
        return
    if args.action == "project-map":
        import project_map
        project_map.offers_config(root, create=True)
        pm_data = project_map.build(root, days=args.days, with_issues=not args.no_issues)
        project_map.save(root, pm_data)
        print(json.dumps(pm_data, ensure_ascii=False, indent=2) if args.json else project_map.table(pm_data))
        return
    if args.action == "order-continue":
        import order_hold
        root_init(root)
        print(json.dumps(order_hold.release(root, args.order_id), ensure_ascii=False, indent=1))
        return
    if args.action == "daily-cap-status":
        root_init(root)
        print(json.dumps(daily_token_cap.status(root, refresh=True), ensure_ascii=False, indent=2))
        return
    root_init(root)
    if args.action == "doctor" and args.review_args:
        # Owner's explicit command only (bugreports.py): one bug, <=2 attempts, token cap, never started by a tick/counter/receipt.
        if args.review_args[0] != "review":
            raise SystemExit("usage: aiye-exec doctor review <bug_id> [--max-tokens N] [--model M] [--allow-edits]")
        try:
            bug_arg = args.review_args[1] if len(args.review_args) == 2 else ""

            def _doctor_submit(sp: dict[str, Any]) -> str:
                jid_ = submit(root, sp)
                with contextlib.suppress(Exception):
                    start_daemon(root)       # the job must run while this command waits for it
                return jid_
            result = bugreports.run_doctor_review(root, bug_arg, submit=_doctor_submit, max_tokens=args.max_tokens,
                                                  model=args.model, allow_edits=args.allow_edits)
        except bugreports.BugError as exc:
            raise SystemExit(f"REFUSED: {exc}") from None
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.action == "doctor":
        # Get shared tree information
        shared_info = {}
        try:
            # Get shared tree info (executor.py + supervisor worktree)
            shared_info["shared_tree"] = {
                "branch": git(SOURCE.parents[2], "symbolic-ref", "--short", "HEAD", timeout=10),
                "sha": git(SOURCE.parents[2], "rev-parse", "HEAD", timeout=10)
            }
        except Exception:
            shared_info["shared_tree"] = {"branch": "unknown", "sha": ""}
    
        # Get supervisor info
        supervisor = supervisor_health(root)
    
        # Get supervisor source SHA if available
        supervisor_source_sha = ""
        try:
            if Path(root / "supervisor.json").exists():
                data = json_read_safe(Path(root) / "supervisor.json")
                if data and "source_sha" in data:
                    supervisor_source_sha = data["source_sha"]
        except Exception:
            pass
    
        # Resolve the default base even when owner configuration is absent.
        default_base_info = {"default_ref": "", "default_ref_source": "unknown", "default_base_sha": ""}
        default_ref_path = root / "default_ref.json"
        repo_path = SOURCE.parents[2]
        if default_ref_path.exists():
            try:
                config = json_read(default_ref_path)
                repo_path = Path(config.get("repo") or repo_path)
            except Exception:
                pass
        try:
            ref, base_sha, source = resolve_default_base(repo_path, root)
            default_base_info.update(default_ref=ref, default_ref_source=source, default_base_sha=base_sha)
        except Exception:
            pass
    
        # Check if supervisor source_sha is an ancestor of the default base sha
        ancestor_check = "unknown"
        if supervisor_source_sha and default_base_info.get("default_base_sha"):
            try:
                result = git(SOURCE.parents[2], "merge-base", supervisor_source_sha, default_base_info["default_base_sha"], timeout=10)
                if result == supervisor_source_sha:
                    ancestor_check = "is_ancestor"
                else:
                    ancestor_check = "not_ancestor"
            except Exception:
                ancestor_check = "error"
    
        # Get scheduled task script paths
        scheduled_task_paths = []
        if os.name == "nt":
            try:
                import subprocess
                result = subprocess.run(["schtasks", "/query", "/fo", "LIST", "/v", "FULL"],
                                       capture_output=True, text=True, encoding="utf-8", errors="replace")
                if result.returncode == 0:
                    lines = result.stdout.splitlines()
                    in_task = False
                    current_task = []
                    for line in lines:
                        if line.strip().startswith("Task:"):
                            if current_task:
                                scheduled_task_paths.append("\n".join(current_task))
                            current_task = [line.strip()]
                        elif line.strip() and (line.startswith("\\t") or line.startswith("  ")) and current_task:
                            current_task.append(line.strip())
                    if current_task:
                        scheduled_task_paths.append("\n".join(current_task))
            except Exception:
                scheduled_task_paths = ["Windows Task Scheduler tools unavailable"]

        available = {}
        for agent in PROVIDERS:
            try:
                available[agent] = tool_path(agent)
            except RuntimeError:
                available[agent] = None
    
        readiness = json_read_safe(root / "provider-readiness.json", {}) or {}
        readiness = {**readiness, "reachability": {
            name: reachability.health(root, name) for name in PROVIDERS}}

        treasurer_human = _treasurer_human_lines(root) + watch.human_lines(root)

        # Print doctor information
        human = evolution_cycle.owner_alerts(root)
        print(json.dumps({
            "root": str(root),
            "tools": available,
            "supervisor": supervisor,
            "provider_readiness": readiness,
            "shared_tree": shared_info["shared_tree"],
            "supervisor_source_sha": supervisor_source_sha,
            "default_base": default_base_info,
            "ancestor_check": ancestor_check,
            "warnings": (["supervisor_runs_unmerged_code"] if ancestor_check == "not_ancestor" else []) + treasurer_human + human,
            "human": human,
            "scheduled_tasks": scheduled_task_paths
        }, indent=2))
        return
    elif args.action == "plan":
        record = plan.create_plan(root, json_read(args.path), submit, pipeline.GoalRequired)
        start_daemon(root)
        print(json.dumps({k: record[k] for k in ("plan_id", "state", "planner_job")}, ensure_ascii=False, indent=1))
    elif args.action == "plan-status":
        plan_refresh(root, args.plan_id)
        print(json.dumps(plan.status(root, args.plan_id, lambda p: json_read_safe(p)), ensure_ascii=False, indent=1))
    elif args.action == "plan-accept":
        plan_refresh(root, args.plan_id)
        rec = plan.accept(root, args.plan_id, submit, args.by)
        start_daemon(root)
        print(json.dumps({"plan_id": rec["plan_id"], "state": rec["state"], "jobs": rec["jobs"]}, ensure_ascii=False, indent=1))
    elif args.action == "order":
        record = pipeline.create_order(root, json_read(args.path), submit,
                                       lambda r, j: json_read(job_dir(r, j) / "spec.json"), estimate=plan_estimator(root, str(json_read(args.path).get("urgency") or "now")))
        record = start_daemon_soft(root, record)
        print(json.dumps(record, ensure_ascii=False, indent=1))
    elif args.action == "order-status":
        print(json.dumps(pipeline.order_status(root, args.order_id, lambda p: json_read_safe(p)), ensure_ascii=False, indent=1))
    elif args.action == "web-order":
        if args.web_order_action == "create":
            raw = json_read(args.file) if args.file else {
                "ticket": args.ticket, "decision_id": args.decision_id, "role": args.role or args.kind,
                "title": args.title, "instructions": args.instructions, "repo": args.repo,
                "ref": args.ref, "result_format": args.result_format, "test_cmd": args.test_cmd,
                "stop_conditions": args.stop_condition, "max_cycles": args.max_cycles,
            }
            rec = web_order.create(root, raw)
            out = {"ok": True, "order_id": rec["order_id"], "status": rec["status"]}
        elif args.web_order_action == "ready":
            rec = web_order.ready(root, args.order_id)
            out = {"ok": True, "order_id": rec["order_id"], "status": rec["status"]}
        elif args.web_order_action == "get":
            rec = web_order.get(root, args.order_id)
            out = {"ok": True, "order": rec, "brief": web_order.brief(rec)}
        elif args.web_order_action == "list":
            out = {"ok": True, "orders": web_order.list_orders(root, args.status)}
        elif args.web_order_action == "next":
            try:
                # HYDRA may launch this from a console-less native host. Ensure any future child process
                # inherits a hidden console instead of flashing a new one (no effect in an existing console).
                hidden_console.hide_console()
                rec = web_order.next_ready(root)
                payload = {"order": rec}
            except Exception as exc:  # stable polling contract: errors are data, not a second protocol
                payload = {"order": None, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            # This command is consumed by HYDRA: stdout is exactly one JSON value, including when empty.
            print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            return
        elif args.web_order_action == "submit":
            rec = web_order.submit(root, args.order_id, args.branch, args.drive_url,
                                   args.summary, args.claimed_test,
                                   chat_model_setting=args.chat_model_setting, effort=args.effort,
                                   tool_calls_total=args.tool_calls_total, started_at=args.started_at,
                                   ended_at=args.ended_at, chat_url=args.chat_url)
            out = {"ok": True, "order": rec}
        elif args.web_order_action == "progress":
            rec = web_order.progress(root, args.order_id, args.note, args.tool_calls_so_far,
                                     chat_model_setting=args.chat_model_setting, effort=args.effort)
            out = {"ok": True, "order": rec}
        elif args.web_order_action == "defer":
            rec = defer_queued_job(root, args.job_id, route_hint="deferred")
            out = {"ok": True, "decision": "DEFER_TO_CALLER", "order_id": rec["order_id"],
                   "brief": web_order.brief(rec)}
        elif args.web_order_action == "stats":
            out = {"ok": True, "by": args.by, "rows": web_order.stats(root, args.by)}
        elif args.web_order_action == "ingest":
            rec = web_order.ingest(root, args.order_id, args.path)
            out = {"ok": True, "order": rec}
        elif args.web_order_action == "verify":
            rec = web_order.verify(root, args.order_id)
            out = {"ok": True, "order": rec, "verification": rec.get("verification")}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    elif args.action == "task-agent":
        import agent_task_hub_tools
        raise SystemExit(agent_task_hub_tools.main(args.task_agent_args))
    elif args.action == "backlog":
        import backlog_ops
        raise SystemExit(backlog_ops.main(root, args.backlog_args))
    elif args.action == "backlog-pull":
        binding = loop_adapters.backlog_pull(root, args.backlog, args.item,
            lambda order: pipeline.create_order(root, order, submit,
                lambda r, j: json_read(job_dir(r, j) / "spec.json")))
        print(json.dumps(binding, ensure_ascii=False, indent=1))
    elif args.action == "requeue":
        print(requeue(root, args.job_id), args.job_id)
    elif args.action == "continue":
        rec = continue_job(root, args.job_id, path_scope=args.path_scope, ticket=args.ticket,
                           agent=args.agent or "", model=args.model or "", max_seconds=args.max_seconds,
                           extra_prompt=args.prompt or "")
        pid = start_daemon(root)
        rec["supervisor_pid"] = pid
        print(json.dumps(rec, ensure_ascii=False, indent=1))
    elif args.action == "recover":
        print(json.dumps(recover_state(root), ensure_ascii=False, indent=1))
    elif args.action == "chat-follow":
        import chat_follow
        act = args.cf_action
        res = (chat_follow.list_follows(root) if act == "list" else
               chat_follow.follow(root, args.chat, args.jobs, args.label) if act == "add" else
               chat_follow.stop(root, args.chat, "owner via CLI") if act == "stop" else
               chat_follow.tick(root) if act == "tick" else
               chat_follow.set_global(root, act == "on", "owner via CLI"))
        print(json.dumps(res, ensure_ascii=False, indent=1))
    elif args.action == "watch":
        if args.set_:
            key, _, raw = args.set_.partition("=")
            try:
                value = json.loads(raw)
            except ValueError:
                value = raw
            print(json.dumps(watch.set_config(root, key.strip(), value), ensure_ascii=False, indent=1))
        elif args.once:
            print(json.dumps(watch.collect(root), ensure_ascii=False, indent=1))
        else:
            print(json.dumps(watch.read_latest(root), ensure_ascii=False, indent=1))
    elif args.action == "daemon":
        daemon(root, takeover=args.takeover, force_source=args.force_source)
    elif args.action == "set-live-source":
        rec = {"path": str(args.path.resolve()), "branch": args.branch}
        json_write(live_source_file(root), rec)
        print(json.dumps(rec, ensure_ascii=False))
    elif args.action == "grant-command":
        print(json.dumps(command_grants.grant(root, args.prefix, args.hours, args.reason), ensure_ascii=False))
    elif args.action == "revoke-command":
        print("REVOKED" if command_grants.revoke(root, args.prefix) else "NOT_GRANTED")
    elif args.action == "commands":
        print(json.dumps({p: {"hours_left": round((g["until"] - time.time()) / 3600, 1), "reason": g["reason"]}
                          for p, g in command_grants.active(root).items()}, ensure_ascii=False, indent=1))
    elif args.action == "safe-shell-prefixes":
        if args.repo:
            plan_ = pipeline.resolve_commands(args.repo, args.ref, args.repo)
            prefixes = command_grants.safe_shell_prefixes(plan_.get("commands"))
        else:
            plan_ = None
            prefixes = command_grants.safe_shell_prefixes()
        print(json.dumps({"enabled": command_grants.safe_shell_enabled(),
                          "source": (plan_ or {}).get("source", "static defaults only (no --repo given)"),
                          "prefixes": prefixes}, ensure_ascii=False, indent=1))
    elif args.action == "guard-check":
        spec_ = {"repo": str(args.repo), "ref": args.ref, "ref_sha": args.ref_sha,
                 "ticket": args.ticket, "role": args.role, "mode": args.mode,
                 "edits_source": bool(args.edits_source),
                 "base_ref_source": "explicit" if (args.ref or args.ref_sha) else ""}
        answer_ = seshat_archive_guard.guard_check(spec_, root=root)
        print(json.dumps(answer_, ensure_ascii=False, indent=1))
        raise SystemExit(3 if answer_["verdict"] == "REFUSED" else 0)
    elif args.action == "restart":
        print(json.dumps({"new_supervisor_pid": start_daemon(root, takeover=True, force_source=args.force_source), "root": str(root),
                          "note": "the old supervisor drains its running jobs and exits; the queue is served by the new one"}))
    elif args.action == "start":
        pid_ = start_daemon(root, force_source=args.force_source)
        if not args.quiet:
            print(json.dumps({"supervisor_pid": pid_, "root": str(root)}))
    elif args.action == "stop":
        (root / "stop.request").write_text(utc(), encoding="utf-8")
        print("STOP_REQUESTED (finishes running jobs, starts no new ones)")
    elif args.action in ("submit", "submit-json", "transcribe"):
        if args.action == "transcribe":
            spec = {"kind": "organ", "organ": "transcribe", "source": args.source,
                    "language": args.language, "deliver_inbox": args.deliver_inbox,
                    "ticket": args.ticket, "max_seconds": args.max_seconds,
                    "prompt": f"transcribe {args.source}", "client": args.client,
                    "chat": args.chat}
        elif args.action == "submit":
            spec = vars(args).copy()
            # Owner 2026-12-24: full access is the default. Read-only only when --mode audit is explicit.
            # A repo-less code job gets the hub checkout as its isolated worktree base (ecology preflight needs a repo).
            if spec.get("mode") is None:
                spec["mode"] = "audit" if (indago_job.eligible(spec) or spec.get("organ") or spec.get("host") not in (None, "local")) else "code"
            if spec["mode"] == "code":
                spec["allow_edits"] = True
                if not spec.get("repo") and not spec.get("organ"):
                    spec["repo"] = str(Path(__file__).resolve().parents[2])
            if args.prompt_file is not None:
                spec["prompt"] = args.prompt_file.read_text(encoding="utf-8-sig")
            elif spec.get("organ"):
                spec["kind"] = "organ"
                spec["prompt"] = f"organ {spec['organ']} {spec.get('source') or ''}"
            else:
                spec["prompt"] = ""
            if args.acceptance_criteria_file is not None:
                spec["acceptance_criteria"] = json_read(args.acceptance_criteria_file)
                if isinstance(spec["acceptance_criteria"], dict):
                    spec["acceptance_criteria"] = spec["acceptance_criteria"].get("acceptance_criteria")
            # Absent key lets the hub switch AIYE_AUTO_PLAN apply; store_true alone would always force off.
            if not spec.get("auto_plan_if_oversized"):
                spec.pop("auto_plan_if_oversized", None)
            # Absent key lets the hub's own max_turns default (and role/agent floor) apply instead of
            # a CLI-wide number (HUB-TURNS-DEFAULT-002).
            if spec.get("max_turns") is None:
                spec.pop("max_turns", None)
        else:
            spec = json_read(args.path)
        try:
            jid = submit(root, spec)
        except toobig.AutoPlanHandover as hand:
            pid = start_daemon(root)
            print(json.dumps({"plan_id": hand.rec["plan_id"], "state": hand.rec["state"],
                              "planner_job": hand.rec["planner_job"], "supervisor_pid": pid,
                              "advice": hand.advice}, ensure_ascii=False))
            return
        deferred = maybe_defer(root, jid, bool(spec.get("defer_ok")), bool(spec.get("prefer_queue")))
        if deferred:
            print(json.dumps({"ok": True, **deferred}, ensure_ascii=False))
            return
        pid = start_daemon(root)
        sp = json_read(job_dir(root, jid) / "spec.json")
        print(json.dumps({"job_id": jid, "state": "QUEUED", "supervisor_pid": pid,
                          "job_path": str(job_dir(root, jid)),
                          "repo": sp.get("repo"), "repo_state": sp.get("repo_state"),
                          "agent": sp["agent"], "host": sp.get("host") or "local",
                          "model": sp["model"] or "(cli default)", "model_tier": sp["model_tier"],
                          "role": sp["role"], "ticket": sp.get("ticket"), "base_ref": sp.get("base_ref"),
                          "base_sha": sp.get("base_sha"), "advice": sp.get("advice") or [],
                          "remote_handoff": handoff(jid, job_path=job_dir(root, jid))},
                         ensure_ascii=False))
    elif args.action == "evolution":
        if args.evolution_action == "list":
            rows = evolution_cycle.all_cases(root)
            print(json.dumps([{"case_id": c["case_id"], "phase": c["phase"],
                              "source_job": c["source_job"], "ticket": c["ticket"],
                              "failure_class": c["failure_class"]} for c in rows],
                             ensure_ascii=False, indent=2))
        elif args.evolution_action == "tick":
            print(json.dumps(evolution_cycle.tick(root, dispatch=not args.no_dispatch),
                             ensure_ascii=False, indent=2))
        else:
            print(json.dumps(evolution_cycle.admit(root, args.case_id,
                            verified_sha=args.verified_sha,
                            owner_approved=args.owner_approved), ensure_ascii=False, indent=2))
    elif args.action == "project-forecast":
        print(json.dumps(project_forecast(root, args.remaining, args.prefix, args.backlog, args.parallel), ensure_ascii=False, indent=1))
    elif args.action == "recommend":
        import recommend
        if args.template or not args.request:
            print(json.dumps(recommend.template(), ensure_ascii=False, indent=2))
        else:
            out = recommend.recommend(root, json_read(args.request), record=not args.no_record)
            out.pop("planner", None)
            print(json.dumps(out, ensure_ascii=False, indent=2))
    elif args.action == "dashboard":
        if args.snapshot:
            print(dashboard.snapshot(root, args.snapshot))
        else:
            print(f"http://127.0.0.1:{dashboard.PORT}/  (supervisor must be running: executor.py start)")
    elif args.action == "backfill-reports":
        done = []
        for folder in sorted((root / "jobs").glob("jx-*"), key=lambda f: f.stat().st_mtime, reverse=True):
            if len(done) >= args.limit:
                break
            rec_path = folder / "receipt.json"
            if not rec_path.exists() or (folder / "report.md").exists():
                continue
            rec, spec = json_read(rec_path), json_read(folder / "spec.json")
            ws = rec.get("workspace") or ""
            status_short, head_end, head_start = rec.get("git_status_short") or "", rec.get("git_head") or "", ""
            if ws and spec.get("repo") and Path(ws).exists():
                with contextlib.suppress(Exception):
                    status_short = git(Path(ws), "status", "--short", raw=True)
                    head_end = git(Path(ws), "rev-parse", "HEAD")
                    head_start = git(Path(spec["repo"]), "rev-parse", str(spec.get("ref") or "HEAD"))
            rec["outcome"] = report.outcome(spec["mode"], bool(spec.get("allow_edits")), bool(spec.get("repo")), status_short,
                                            head_start, head_end, git, ws if Path(ws).exists() else "", len(_tail(folder / "stdout.log")))
            rec["git_status_short"] = status_short or rec.get("git_status_short")
            rec["report_path"] = str(report.write_report(folder, spec, rec, _tail(folder / "stdout.log"), backfilled=True))
            json_write(rec_path, rec)
            done.append((folder.name, rec["outcome"]["evidence"]))
        print(json.dumps({"reports_written": len(done), "jobs": done}, ensure_ascii=False, indent=1))
    elif args.action == "janitor":
        janitor_report = worktree_janitor.run(root, apply=args.apply, job_days=args.days,
                                              other_days=args.other_days, keep_last=args.keep_last,
                                              with_size=not args.no_size)
        print(json.dumps(janitor_report, ensure_ascii=False, indent=1) if args.json
              else worktree_janitor.format_table(janitor_report))
    elif args.action == "report":
        path = job_dir(root, args.job_id) / "report.md"
        print(path.read_text(encoding="utf-8") if path.exists() else "no report yet (job unfinished or older than reports)")
    elif args.action == "rate":
        path = job_dir(root, args.job_id)
        if not path.exists():
            raise SystemExit("unknown job")
        json_write(path / "rating.json", {"verdict": args.verdict, "note": args.note, "at": utc()})
        print(f"RATED {args.job_id} {args.verdict}")
        if args.verdict == "accepted" and not args.no_deliver:
            import master_delivery
            print("DELIVER " + json.dumps(master_delivery.deliver_job(path), ensure_ascii=False))
    elif args.action == "deliver":
        import master_delivery
        path = job_dir(root, args.job_id)
        if not path.exists():
            raise SystemExit("unknown job")
        print(json.dumps(master_delivery.deliver_job(path), ensure_ascii=False, indent=1))
    elif args.action == "stats":
        records = jobstats.load_records(root)
        rows = jobstats.summarize(records, include_experiments=not args.no_experiments)
        tier_rows = jobstats.summarize_by_tier(records, include_experiments=not args.no_experiments)
        reason_rows = jobstats.summarize_by_reason(records)
        if args.json:
            print(json.dumps({"by_agent_model": rows, "by_tier_role": tier_rows, "by_source_reason": reason_rows}, ensure_ascii=False, indent=2))
        else:
            print(jobstats.format_table(rows))
            print()
            print(jobstats.format_tier_table(tier_rows))
            print()
            print(jobstats.format_reason_table(reason_rows))
    elif args.action == "usage-by-job":
        if args.days < 1:
            raise SystemExit("--days must be positive")
        cursor_total = None
        cursor_window = None
        if args.days in (1, 7):
            snapshot = json_read_safe(budget.BUDGET_DIR / "token_totals.json", {}) or {}
            cursor_period = (snapshot.get("cursor") or {}).get("day" if args.days == 1 else "week") or {}
            cursor_total = cursor_period.get("tokens")
            cursor_window = {"start": cursor_period.get("window_start"), "end": cursor_period.get("window_end")}
        result = job_attribution.usage_by_job(root, args.days, cursor_total=cursor_total, cursor_window=cursor_window)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif result.get("disabled"):
            print("Job attribution disabled (AIYE_JOB_ATTRIBUTION=off)")
        else:
            print(f"{'job':23} {'agent':10} {'ticket':24} {'source':10} {'tokens':>12}  provenance")
            for row in result["jobs"]:
                t = row["tokens"]
                print(f"{row['job_id'][:23]:23} {str(row['agent'])[:10]:10} {str(row['ticket'] or '-')[:24]:24} {t['source']:10} {t['input'] + t['output']:12,d}  {', '.join(t['provenance'])}")
            print("Job window:", result["window"])
            print("Account snapshot window:", result["account_snapshot_window"])
            if result.get("reconciliation"):
                print("Reconciliation:", result["reconciliation"])
            print("Account totals:", result["account_totals"])
            print("Unattributed:", result["unattributed"])
    elif args.action == "route":
        result = route({"kind": args.kind, "fast_path": args.fast_path,
                        "long_context": args.long_context, "structured": args.structured,
                        "sensitive": args.sensitive}, root)
        with contextlib.suppress(Exception):   # display only: a stats read problem must never break `route`
            result["tyumgu_queue"] = tyumgu_queue.stats()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.action == "models":
        t = json_read(MODEL_TIERS)
        prices = t["prices_usd_per_mtok"]
        def price(agent: str, model: str) -> str:
            for label, p in prices.get(agent, {}).items():
                if label.split(" ")[0] == model or (model and model in label) or (not model and "default" in label):
                    return "n/a" if p["in"] is None else f"${p['in']:g}/${p['out']:g}"
            return "?"
        for agent, table in t["tiers"].items():
            for tier in LADDER:
                if tier not in table:
                    continue
                model = table.get(tier, "")
                marker = model_marker(agent, model)
                print(f"{agent:9s} {tier:9s} {model or '(cli default)':34s} {marker:7s} in/out per Mtok: {price(agent, model)}")
        print("kind -> tier:", ", ".join(f"{k}={v}" for k, v in t["kind_tier"].items()))
        print("reserves (AIYE_RESERVE_MODE=%s):" % budget.reserve_mode())
        for agent in t["tiers"]:
            key = budget_key_of(agent, "")
            bits = [f"{w}m={r:.2f}" for w, r in budget.provider_reserves(key).items()] or [
                f"default={budget.reserve_for(key):.2f}"]
            print(f"  {agent}: " + ", ".join(bits))
        with contextlib.suppress(Exception):   # display only: a stats read problem must never break `models`
            q = tyumgu_queue.stats()
            print(f"tyumgu queue: queued={q['queued']} running={q['running']} max_in_flight={q['max_in_flight']}"
                  + (" (unknown)" if q["unknown"] else ""))
    elif args.action == "why":
        print(json.dumps(why(root, args.job_id, args.sample_seconds), ensure_ascii=False, indent=2))
    elif args.action == "cancel":
        path = job_dir(root, args.job_id)
        if not path.exists():
            raise SystemExit("unknown job")
        (path / "cancel.request").write_text(utc(), encoding="utf-8")
        print("CANCEL_REQUESTED " + args.job_id)
    elif args.action == "show":
        print_job(root, args.job_id)
    elif args.action == "list":
        items = []
        for folder in sorted((root / "jobs").glob("jx-*")):
            item = json_read_safe(folder / "status.json")
            if item is not None:
                items.append(item)
            elif (folder / "status.json").exists():
                items.append({"job_id": folder.name, "state": "UNREADABLE", "note": "damaged state file: run `executor.py recover`"})
        print(json.dumps(items, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
