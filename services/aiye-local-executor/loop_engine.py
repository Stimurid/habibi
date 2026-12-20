"""Hub-level loop engine: declarative loops with trigger/step/check/feed/stop/climb/escalate.

State per loop on disk like evolution_cycle (one JSONL row per round under state/loops/<loop_id>/).
B18 (until-green, pipeline.spawn_fix) is the first instance.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any



class LoopSignal(Enum):
    LOOP_CONTINUE = "LOOP_CONTINUE"
    LOOP_STOP_OK = "LOOP_STOP_OK"
    LOOP_STOP_ESCALATE = "LOOP_STOP_ESCALATE"
    LOOP_STOP_BUDGET = "LOOP_STOP_BUDGET"
    LOOP_STOP_NOPROGRESS = "LOOP_STOP_NOPROGRESS"


LOOP_SCHEMA = "AIYE_LOOP_v1"


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _loop_dir(root: Path, loop_id: str) -> Path:
    d = root / "state" / "loops" / loop_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _rotate_write(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


@dataclass
class Trigger:
    event: str | None = None
    profile: str | None = None
    gate: str | None = None
    instance_key: str | None = None


@dataclass
class Step:
    adapter: str | None = None
    template_ref: str | None = None


@dataclass
class Check:
    adapter: str | None = None
    success: str | None = None


@dataclass
class Feed:
    evidence: str | None = None
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class Stop:
    mode: str | None = None
    max_rounds: int | None = None
    max_seconds: float | None = None
    max_tokens: int | None = None
    no_progress_limit: int | None = None


@dataclass
class Climb:
    mode: str | None = None
    advance: str | None = None


@dataclass
class Escalate:
    adapter: str | None = None


@dataclass
class LoopBranch:
    trigger: Trigger | None = None
    step: Step | None = None
    check: Check | None = None
    feed: Feed | None = None
    stop: Stop | None = None
    climb: Climb | None = None
    escalate: Escalate | None = None


@dataclass
class LoopDef:
    schema: str = LOOP_SCHEMA
    loop_id: str = ""
    name: str = ""
    branches: list[LoopBranch] = field(default_factory=list)
    default_trigger: Trigger | None = None
    default_step: Step | None = None
    default_check: Check | None = None
    default_feed: Feed | None = None
    default_stop: Stop | None = None
    default_climb: Climb | None = None
    default_escalate: Escalate | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LoopDef":
        def _trigger(t: dict[str, Any] | None) -> Trigger | None:
            if not t:
                return None
            return Trigger(
                event=t.get("event"),
                profile=t.get("profile"),
                gate=t.get("gate"),
                instance_key=t.get("instance_key"),
            )

        def _step(s: dict[str, Any] | None) -> Step | None:
            if not s:
                return None
            return Step(adapter=s.get("adapter"), template_ref=s.get("template_ref"))

        def _check(c: dict[str, Any] | None) -> Check | None:
            if not c:
                return None
            return Check(adapter=c.get("adapter"), success=c.get("success"))

        def _feed(f: dict[str, Any] | None) -> Feed | None:
            if not f:
                return None
            return Feed(evidence=f.get("evidence"), properties=f.get("properties", {}))

        def _stop(s: dict[str, Any] | None) -> Stop | None:
            if not s:
                return None
            return Stop(
                mode=s.get("mode"),
                max_rounds=s.get("max_rounds"),
                max_seconds=s.get("max_seconds"),
                max_tokens=s.get("max_tokens"),
                no_progress_limit=s.get("no_progress_limit"),
            )

        def _climb(c: dict[str, Any] | None) -> Climb | None:
            if not c:
                return None
            return Climb(mode=c.get("mode"), advance=c.get("advance"))

        def _escalate(e: dict[str, Any] | None) -> Escalate | None:
            if not e:
                return None
            return Escalate(adapter=e.get("adapter"))

        def _branch(b: dict[str, Any]) -> LoopBranch:
            if_block = b.get("if", {})
            then_block = b.get("then", {})
            trigger = _trigger(if_block.get("trigger"))
            step = _step(then_block.get("step"))
            check = _check(then_block.get("check"))
            feed = _feed(then_block.get("feed"))
            stop = _stop(then_block.get("stop"))
            climb = _climb(then_block.get("climb"))
            escalate = _escalate(then_block.get("escalate"))
            return LoopBranch(
                trigger=trigger,
                step=step,
                check=check,
                feed=feed,
                stop=stop,
                climb=climb,
                escalate=escalate,
            )

        raw_branches = d.get("branches", [])
        branches = [_branch(b) for b in raw_branches] if isinstance(raw_branches, list) else []

        return cls(
            schema=d.get("schema", LOOP_SCHEMA),
            loop_id=d.get("loop_id", ""),
            name=d.get("name", ""),
            branches=branches,
            default_trigger=_trigger(d.get("trigger")),
            default_step=_step(d.get("step")),
            default_check=_check(d.get("check")),
            default_feed=_feed(d.get("feed")),
            default_stop=_stop(d.get("stop")),
            default_climb=_climb(d.get("climb")),
            default_escalate=_escalate(d.get("escalate")),
        )


def load_loop(path: str | Path) -> LoopDef:
    with Path(path).open("r", encoding="utf-8") as f:
        content = f.read()
    try:
        raw = json.loads(content)
    except ValueError:
        try:
            import yaml  # optional for legacy definitions
        except ImportError as exc:
            raise RuntimeError("PyYAML is required for legacy YAML loop definitions") from exc
        raw = yaml.safe_load(content)
    return LoopDef.from_dict(raw or {})


@dataclass
class RoundRecord:
    round: int
    at: str
    signal: str
    step_job_id: str | None = None
    check_result: dict[str, Any] | None = None
    feed_written: dict[str, Any] | None = None
    climb_rung: str | None = None
    escalate_destination: str | None = None
    stop_reason: str | None = None
    budget_used_seconds: float | None = None
    no_progress_count: int = 0


@dataclass
class LoopState:
    schema: str = LOOP_SCHEMA
    loop_id: str = ""
    instance_key: str = ""
    created_at: str = ""
    updated_at: str = ""
    round: int = 0
    budget_seconds: float = 0.0
    budget_tokens: int = 0
    start_at: str | None = None
    last_signal: str = LoopSignal.LOOP_CONTINUE.value
    no_progress_count: int = 0
    current_rung: str = "cheap"
    last_signature: str | None = None
    history: list[RoundRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "loop_id": self.loop_id,
            "instance_key": self.instance_key,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "round": self.round,
            "budget_seconds": self.budget_seconds,
            "budget_tokens": self.budget_tokens,
            "start_at": self.start_at,
            "last_signal": self.last_signal,
            "no_progress_count": self.no_progress_count,
            "current_rung": self.current_rung,
            "last_signature": self.last_signature,
            "history": [
                {
                    "round": r.round,
                    "at": r.at,
                    "signal": r.signal,
                    "step_job_id": r.step_job_id,
                    "check_result": r.check_result,
                    "feed_written": r.feed_written,
                    "climb_rung": r.climb_rung,
                    "escalate_destination": r.escalate_destination,
                    "stop_reason": r.stop_reason,
                    "budget_used_seconds": r.budget_used_seconds,
                    "no_progress_count": r.no_progress_count,
                }
                for r in self.history
            ],
        }


def _state_path(root: Path, loop_id: str) -> Path:
    return _loop_dir(root, loop_id) / "state.jsonl"


def load_state(root: Path, loop_id: str) -> LoopState | None:
    path = _state_path(root, loop_id)
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        if not lines:
            return None
        last = json.loads(lines[-1])
        state = LoopState(
            schema=last.get("schema", LOOP_SCHEMA),
            loop_id=last.get("loop_id", ""),
            instance_key=last.get("instance_key", ""),
            created_at=last.get("created_at", ""),
            updated_at=last.get("updated_at", ""),
            round=last.get("round", 0),
            budget_seconds=last.get("budget_seconds", 0.0),
            budget_tokens=last.get("budget_tokens", 0),
            start_at=last.get("start_at"),
            last_signal=last.get("last_signal", LoopSignal.LOOP_CONTINUE.value),
            no_progress_count=last.get("no_progress_count", 0),
            current_rung=last.get("current_rung", "cheap"),
            last_signature=last.get("last_signature"),
            history=[],
        )
        for h in last.get("history", []):
            state.history.append(
                RoundRecord(
                    round=h["round"],
                    at=h["at"],
                    signal=h["signal"],
                    step_job_id=h.get("step_job_id"),
                    check_result=h.get("check_result"),
                    feed_written=h.get("feed_written"),
                    climb_rung=h.get("climb_rung"),
                    escalate_destination=h.get("escalate_destination"),
                    stop_reason=h.get("stop_reason"),
                    budget_used_seconds=h.get("budget_used_seconds"),
                    no_progress_count=h.get("no_progress_count", 0),
                )
            )
        return state
    except (OSError, ValueError, KeyError):
        return None


def save_state(root: Path, state: LoopState) -> None:
    path = _state_path(root, state.loop_id)
    state.updated_at = utc()
    _rotate_write(path, state.to_dict())


def advance_rung(current: str) -> str:
    ladder = ("cheap", "standard", "premium", "extra")
    try:
        idx = ladder.index(current)
        return ladder[min(idx + 1, len(ladder) - 1)]
    except ValueError:
        return "standard"


class Runner:
    def __init__(self, root: Path):
        self.root = root

    def run(self, loop_def: LoopDef, ctx: dict[str, Any]) -> LoopSignal:
        loop_id = loop_def.loop_id or "loop-" + uuid.uuid4().hex[:12]
        instance_key = str(ctx.get("instance_key") or "")

        state = load_state(self.root, loop_id)
        if state is None:
            state = LoopState(
                loop_id=loop_id,
                instance_key=instance_key,
                created_at=utc(),
                updated_at=utc(),
                start_at=utc(),
            )

        if instance_key and state.instance_key != instance_key:
            state = LoopState(
                loop_id=loop_id,
                instance_key=instance_key,
                created_at=utc(),
                updated_at=utc(),
                start_at=utc(),
            )

        if state.last_signal != LoopSignal.LOOP_CONTINUE.value:
            return LoopSignal(state.last_signal)

        branch = self._select_branch(loop_def, ctx)
        stop_cfg = branch.stop or loop_def.default_stop or Stop()
        if not stop_cfg.max_rounds or not stop_cfg.max_seconds or not stop_cfg.max_tokens:
            raise ValueError("loop needs max_rounds, max_seconds and max_tokens")
        usage = ctx.get("usage_tokens")
        if state.round:
            if type(usage) is not int or usage < 0:
                state.last_signal = LoopSignal.LOOP_STOP_BUDGET.value
                save_state(self.root, state)
                return LoopSignal.LOOP_STOP_BUDGET
            state.budget_tokens += usage
        if state.budget_tokens >= stop_cfg.max_tokens:
            state.last_signal = LoopSignal.LOOP_STOP_BUDGET.value
            save_state(self.root, state)
            return LoopSignal.LOOP_STOP_BUDGET

        state.round += 1
        now = utc()
        started_seconds = (datetime.fromisoformat(now) - datetime.fromisoformat(state.start_at or now)).total_seconds()

        climb_cfg = branch.climb or loop_def.default_climb or Climb()
        escalate_cfg = branch.escalate or loop_def.default_escalate or Escalate()

        if stop_cfg.max_rounds and state.round > stop_cfg.max_rounds:
            state.last_signal = LoopSignal.LOOP_STOP_NOPROGRESS.value
            state.history.append(
                RoundRecord(
                    round=state.round,
                    at=now,
                    signal=LoopSignal.LOOP_STOP_NOPROGRESS.value,
                    stop_reason="max_rounds",
                )
            )
            save_state(self.root, state)
            return LoopSignal.LOOP_STOP_NOPROGRESS

        if stop_cfg.max_seconds and stop_cfg.max_seconds - started_seconds < 20:
            state.last_signal = LoopSignal.LOOP_STOP_BUDGET.value
            state.history.append(
                RoundRecord(
                    round=state.round,
                    at=now,
                    signal=LoopSignal.LOOP_STOP_BUDGET.value,
                    budget_used_seconds=started_seconds,
                    stop_reason="max_seconds",
                )
            )
            save_state(self.root, state)
            return LoopSignal.LOOP_STOP_BUDGET

        ctx["loop_deadline_at"] = datetime.fromisoformat(state.start_at or now).timestamp() + stop_cfg.max_seconds
        ctx["loop_seconds_remaining"] = stop_cfg.max_seconds - started_seconds
        ctx["loop_tokens_remaining"] = stop_cfg.max_tokens - state.budget_tokens

        try:
            step_job_id = self._trigger_and_submit(loop_def, branch, ctx, state)
        except StopIteration:
            return LoopSignal.LOOP_STOP_OK
        check_result = self._check(branch, step_job_id, ctx, state)
        self._feed(branch, check_result, ctx, state)

        if check_result and check_result.get("ok"):
            if stop_cfg.mode == "strict":
                state.last_signal = LoopSignal.LOOP_STOP_OK.value
                state.history.append(
                    RoundRecord(
                        round=state.round,
                        at=now,
                        signal=LoopSignal.LOOP_STOP_OK.value,
                        step_job_id=step_job_id,
                        check_result=check_result,
                    )
                )
                save_state(self.root, state)
                return LoopSignal.LOOP_STOP_OK
            else:
                state.last_signal = LoopSignal.LOOP_CONTINUE.value
                state.no_progress_count = 0
                state.history.append(
                    RoundRecord(
                        round=state.round,
                        at=now,
                        signal=LoopSignal.LOOP_CONTINUE.value,
                        step_job_id=step_job_id,
                        check_result=check_result,
                    )
                )
                save_state(self.root, state)
                return LoopSignal.LOOP_CONTINUE

        if stop_cfg.mode == "strict":
            failures = check_result.get("failures") if isinstance(check_result, dict) else None
            sig = failure_signature(str((branch.check or loop_def.default_check or Check()).adapter or "check"), failures or [])
            if not sig:
                state.last_signal = LoopSignal.LOOP_STOP_ESCALATE.value
                state.history.append(RoundRecord(round=state.round, at=now, signal=state.last_signal,
                    step_job_id=step_job_id, check_result=check_result, stop_reason="UNKNOWN_EVIDENCE"))
                save_state(self.root, state)
                return LoopSignal.LOOP_STOP_ESCALATE
            if sig == state.last_signature:
                state.last_signal = LoopSignal.LOOP_STOP_NOPROGRESS.value
                state.no_progress_count = 2
                state.history.append(RoundRecord(round=state.round, at=now, signal=state.last_signal,
                    step_job_id=step_job_id, check_result=check_result, no_progress_count=2,
                    stop_reason="NO_PROGRESS"))
                save_state(self.root, state)
                return LoopSignal.LOOP_STOP_NOPROGRESS
            state.last_signature = sig
            state.no_progress_count = 1
            if state.current_rung in ("premium", "extra") or (stop_cfg.max_rounds and state.round >= stop_cfg.max_rounds):
                state.last_signal = LoopSignal.LOOP_STOP_ESCALATE.value
                state.history.append(RoundRecord(round=state.round, at=now, signal=state.last_signal,
                    step_job_id=step_job_id, check_result=check_result, stop_reason="ROUND_OR_RUNG_CAP"))
                save_state(self.root, state)
                return LoopSignal.LOOP_STOP_ESCALATE
        if climb_cfg.mode == "per_round" and climb_cfg.advance == "after_retryable_failure":
            new_rung = advance_rung(state.current_rung)
            state.current_rung = new_rung
            state.history.append(
                RoundRecord(
                    round=state.round,
                    at=now,
                    signal=LoopSignal.LOOP_CONTINUE.value,
                    step_job_id=step_job_id,
                    check_result=check_result,
                    climb_rung=new_rung,
                )
            )
            save_state(self.root, state)
            return LoopSignal.LOOP_CONTINUE

        no_progress_limit = stop_cfg.no_progress_limit or 2
        state.no_progress_count += 1
        if state.no_progress_count >= no_progress_limit:
            state.last_signal = LoopSignal.LOOP_STOP_NOPROGRESS.value
            state.history.append(
                RoundRecord(
                    round=state.round,
                    at=now,
                    signal=LoopSignal.LOOP_STOP_NOPROGRESS.value,
                    step_job_id=step_job_id,
                    check_result=check_result,
                    no_progress_count=state.no_progress_count,
                    stop_reason="no_progress_limit",
                )
            )
            save_state(self.root, state)
            return LoopSignal.LOOP_STOP_NOPROGRESS

        if escalate_cfg.adapter:
            state.last_signal = LoopSignal.LOOP_STOP_ESCALATE.value
            state.history.append(
                RoundRecord(
                    round=state.round,
                    at=now,
                    signal=LoopSignal.LOOP_STOP_ESCALATE.value,
                    step_job_id=step_job_id,
                    check_result=check_result,
                    escalate_destination=escalate_cfg.adapter,
                )
            )
            save_state(self.root, state)
            return LoopSignal.LOOP_STOP_ESCALATE

        state.last_signal = LoopSignal.LOOP_CONTINUE.value
        state.history.append(
            RoundRecord(
                round=state.round,
                at=now,
                signal=LoopSignal.LOOP_CONTINUE.value,
                step_job_id=step_job_id,
                check_result=check_result,
            )
        )
        save_state(self.root, state)
        return LoopSignal.LOOP_CONTINUE

    def _select_branch(self, loop_def: LoopDef, ctx: dict[str, Any]) -> LoopBranch:
        trigger_event = ctx.get("trigger", {}).get("event") if isinstance(ctx.get("trigger"), dict) else None
        for branch in loop_def.branches:
            if branch.trigger and branch.trigger.event and branch.trigger.event == trigger_event:
                return branch
        return LoopBranch()

    def _trigger_and_submit(
        self, loop_def: LoopDef, branch: LoopBranch, ctx: dict[str, Any], state: LoopState
    ) -> str | None:
        adapter = (branch.step or loop_def.default_step or Step()).adapter
        callback = (ctx.get("step_adapters") or {}).get(adapter)
        if not callable(callback):
            raise ValueError(f"unregistered loop step adapter: {adapter}")
        return callback(ctx, state)

    def _check(
        self, branch: LoopBranch, step_job_id: str | None, ctx: dict[str, Any], state: LoopState
    ) -> dict[str, Any]:
        adapter = (branch.check or Check()).adapter
        callback = (ctx.get("check_adapters") or {}).get(adapter)
        if not callable(callback):
            raise ValueError(f"unregistered loop check adapter: {adapter}")
        return callback(step_job_id, ctx, state)

    def _feed(
        self, branch: LoopBranch, check_result: dict[str, Any] | None, ctx: dict[str, Any], state: LoopState
    ) -> None:
        adapter = (branch.feed or Feed()).evidence
        callback = (ctx.get("feed_adapters") or {}).get(adapter)
        if callback is not None:
            if not callable(callback):
                raise ValueError(f"invalid loop feed adapter: {adapter}")
            callback(check_result, ctx, state)


# Strict order loops use a separate instance per order. B18 is deliberately left
# on pipeline.spawn_fix: its historical fix-cycle contract is authoritative.
STRICT_ROUNDS = 2
STRICT_SECONDS = 48 * 3600  # owner 2026-12-09: MiniMax jobs run 4-5 h to a day; 45 min ended repairs on TIME_CAP (order budget.max_seconds still wins)
# Owner 2026-12-09 (claim.6b7efc174b84): the loop stops a STUCK repair, not a big one. Implement/fix jobs run p90 ~300 K
# ordinary tokens, so the old 90 K / 15 K made an honest reservation refuse every repair round.
STRICT_TOKENS = 1_000_000
TOKEN_RESERVATION = 200_000  # charged even when a CLI does not report usage


def loops_enabled() -> bool:
    return os.environ.get("AIYE_LOOPS", "on").lower() != "off"


def _strict_path(root: Path, order_id: str, kind: str) -> Path:
    if not re.fullmatch(r"od-[a-f0-9]{12}", order_id):
        raise ValueError("invalid order id")
    return root / "state" / "loops" / f"{kind}-{order_id}.json"


def _strict_load(root: Path, order_id: str, kind: str) -> dict[str, Any]:
    path = _strict_path(root, order_id, kind)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"order_id": order_id, "kind": kind, "started_at": utc(), "round": 0,
            "reserved_tokens": 0, "last_signature": None, "phase": "ACTIVE", "history": []}


def _strict_save(root: Path, state: dict[str, Any]) -> None:
    _rotate_write(_strict_path(root, state["order_id"], state["kind"]), state)


def failure_signature(check_id: str, failures: list[dict[str, Any]]) -> str | None:
    """Stable across jobs and commits; preserves substantive diagnostics."""
    if not failures:
        return None
    rows = []
    for failure in failures:
        diagnostic = str(failure.get("diagnostic") or "").strip()
        if not diagnostic:
            return None
        diagnostic = re.sub(r"jx-[a-f0-9]{12}", "<job>", diagnostic)
        diagnostic = re.sub(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z?\b", "<time>", diagnostic)
        rows.append({"check_id": check_id, "test_or_criterion_id": str(failure.get("id") or ""),
                     "error_class": str(failure.get("error_class") or "FAIL"),
                     "normalized_diagnostic": diagnostic})
    return hashlib.sha256(json.dumps(sorted(rows, key=lambda x: json.dumps(x, sort_keys=True)),
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def strict_decide(root: Path, order_id: str, kind: str, source_id: str,
                  failures: list[dict[str, Any]], *, jobs_to_reserve: int = 2,
                  round_limit: int = STRICT_ROUNDS) -> tuple[dict[str, Any], str]:
    """Persist a decision before submissions. A repeated event is idempotent."""
    state = _strict_load(root, order_id, kind)
    if source_id in state.get("sources", {}):
        return state, state["sources"][source_id]
    reason = None
    signature = failure_signature(kind, failures)
    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(state["started_at"])).total_seconds()
    order_path = root / "orders" / f"{order_id}.json"
    order = json.loads(order_path.read_text(encoding="utf-8")) if order_path.exists() else {}
    limits = order.get("budget") or {}
    seconds_limit = limits.get("max_seconds", STRICT_SECONDS)
    token_limit = limits.get("max_tokens", STRICT_TOKENS)
    round_limit = min(round_limit, limits.get("max_rounds", round_limit))
    if limits and not state.get("budget_jobs"):
        state["budget_jobs"] = [jid for jid in (order.get("jobs") or {}).values() if
                                isinstance(jid, str) and re.fullmatch(r"jx-[a-f0-9]{12}", jid)]
    consumed = 0
    usage_known = True
    for job_id in state.get("budget_jobs", []):
        # The next review is recorded in budget_jobs when it is queued behind
        # the fix. It has not spent anything yet and has no receipt to read.
        status_path = root / "jobs" / job_id / "status.json"
        try:
            job_status = json.loads(status_path.read_text(encoding="utf-8")).get("state")
        except (OSError, ValueError):
            job_status = None
        if job_status == "QUEUED":
            continue
        receipt_path = root / "jobs" / job_id / "receipt.json"
        try:
            import cost_line                  # measured input+output; opencode receipts carry no usage_tokens
            tokens = cost_line.ordinary_tokens(json.loads(receipt_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            tokens = None
        if tokens is None:
            usage_known = False
            break
        consumed += tokens
    state["used_tokens"] = consumed if usage_known else None
    remaining = seconds_limit - elapsed
    if order.get("loop_deadline_at"):
        remaining = min(remaining, float(order["loop_deadline_at"]) - time.time())
    if state["phase"] != "ACTIVE":
        reason = state["phase"]
    elif not signature:
        reason = "UNKNOWN_EVIDENCE"
    elif not usage_known:
        reason = "UNKNOWN_TOKEN_USAGE"
    elif state["last_signature"] == signature:
        reason = "NO_PROGRESS"
    elif state["round"] >= round_limit:
        reason = "ROUND_CAP"
    elif remaining < 20:
        reason = "TIME_CAP"
    elif consumed >= token_limit or jobs_to_reserve * TOKEN_RESERVATION > token_limit - consumed:
        reason = "BUDGET_CAP"
    elif state["round"] >= 3:
        reason = "PREMIUM_EXHAUSTED"
    state.setdefault("sources", {})[source_id] = reason or "ENQUEUE"
    state["last_signature"] = signature
    if reason:
        state["phase"] = "ESCALATED"
        state["reason"] = reason
    else:
        state["round"] += 1
        state["rung"] = ("cheap", "standard", "premium")[state["round"] - 1]
        state["reserved_tokens"] += jobs_to_reserve * TOKEN_RESERVATION
        state["deadline_at"] = time.time() + remaining
        state["pending_source"] = source_id
    state["history"].append({"at": utc(), "source": source_id, "signature": signature,
                             "decision": reason or "ENQUEUE", "round": state["round"]})
    _strict_save(root, state)
    return state, reason or "ENQUEUE"


def strict_record(root: Path, state: dict[str, Any], **fields: Any) -> None:
    state.update(fields)
    _strict_save(root, state)
