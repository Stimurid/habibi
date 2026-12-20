"""Measurement harness for tyumgu_agent.py: how many turns/tokens/seconds a SMALL coding unit actually costs TyumGU
Qwen 27B, and whether the deterministic checker then PASSES. Built before tyumgu_agent.py was wired into the hub so the
turn/token/no-progress budgets in that module are sized from real numbers, not guesses (owner 2026-10-19).

Live mode is OPT-IN (`AIYE_TYUMGU_BENCH_LIVE=1`) and NEVER runs in the hermetic test suite: it talks straight to the
university's queue API (not through the local tyumgu_proxy, which exists only for opencode's forced streaming) with a
bearer token resolved in-process via `aorus_llm.secrets.resolve(...)`, after checking the owner's gate
(`aorus_llm.gates.is_open('tyumgu')`) itself — a prior open does not exempt a later run from the check. A shared request
budget (default 60, `AIYE_TYUMGU_BENCH_MAX_REQUESTS`) caps the whole run regardless of how many units or turns there are.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "packages" / "llm_shell" / "src"))      # aorus_llm, for live_post_factory
import tyumgu_agent  # noqa: E402
import tyumgu_proxy  # noqa: E402

DEFAULT_MODEL = "qwen3.8-27b-w4a16-awq"
DEFAULT_MAX_REQUESTS = 60


def _run_check(workspace: Path, code: str, timeout: int = 20) -> tuple[bool, str]:
    try:
        p = subprocess.run([sys.executable, "-c", code], cwd=str(workspace), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "checker timed out"
    if p.returncode != 0:
        return False, (p.stdout + p.stderr)[-500:].strip()
    return True, (p.stdout.strip() or "ok")


# ------------------------------------------------------------------------------------------------------- bench units
# Each unit is a tiny, well-specified change: a temp copy of 1-2 files, a task description, a deterministic checker
# run with a fresh `python -c` subprocess (never the agent's own claim). Keep these small: the whole point is to
# measure what a SMALL unit costs, not what a large one costs.

UNITS: list[dict[str, Any]] = [
    {"name": "add_function_with_test",
     "files": {"calc.py": "def add(a, b):\n    return a + b\n"},
     "task": ("In calc.py, add a function `multiply(a, b)` that returns a*b. Keep `add` unchanged. Then create "
              "test_calc.py with plain Python asserts (no pytest import) checking multiply(2,3)==6 and multiply(-1,5)==-5."),
     "check": lambda ws: _run_check(ws, "import calc; assert calc.multiply(2,3)==6; assert calc.multiply(-1,5)==-5; print('ok')")},
    {"name": "fix_failing_assertion",
     "files": {"calc2.py": "def square(x):\n    return x * x + 1\n"},
     "task": ("The function square(x) in calc2.py is buggy: square(3) must equal 9 but currently returns 10. Fix the "
              "bug. Do not change the function's name or signature."),
     "check": lambda ws: _run_check(ws, "import calc2; assert calc2.square(3) == 9; assert calc2.square(-2) == 4; print('ok')")},
    {"name": "rename_field_across_two_files",
     "files": {"model.py": "class User:\n    def __init__(self, uname):\n        self.uname = uname\n",
               "report.py": "from model import User\n\n\ndef describe(u):\n    return 'user=' + u.uname\n"},
     "task": ("Rename the attribute `uname` to `username` everywhere it is used in model.py and report.py (the "
              "constructor parameter may keep its name; the stored attribute and every read of it must become "
              "`username`). Keep behavior identical otherwise."),
     "check": lambda ws: _run_check(ws, "from report import describe; from model import User; u = User('bob'); "
                                         "assert u.username == 'bob'; assert describe(u) == 'user=bob'; print('ok')")},
    {"name": "add_argparse_flag",
     "files": {"tool.py": ("import argparse\n\n\ndef build_parser():\n    p = argparse.ArgumentParser()\n"
                            "    p.add_argument('--name', default='world')\n    return p\n\n\n"
                            "def greet(args):\n    return f'hello {args.name}'\n\n\n"
                            "if __name__ == '__main__':\n    print(greet(build_parser().parse_args()))\n")},
     "task": ("Add a new `--loud` boolean flag (argparse action='store_true', default False) to the parser in tool.py. "
              "When --loud is given, greet() must return the greeting in uppercase. Keep the existing --name flag working."),
     "check": lambda ws: _run_check(ws, "import tool; p = tool.build_parser(); a = p.parse_args(['--name','bob','--loud']); "
                                         "assert tool.greet(a) == 'HELLO BOB', tool.greet(a); "
                                         "a2 = p.parse_args(['--name','bob']); assert tool.greet(a2) == 'hello bob'; print('ok')")},
    {"name": "write_unit_test_for_existing_function",
     "files": {"stringutils.py": "def is_palindrome(s):\n    s = s.lower()\n    return s == s[::-1]\n"},
     "task": ("Write test_stringutils.py with plain Python asserts (no pytest import) that test is_palindrome from "
              "stringutils.py: at least one palindrome case and one non-palindrome case. Running `python "
              "test_stringutils.py` directly must exit with code 0."),
     "check": lambda ws: _run_check(ws, "import subprocess, sys; r = subprocess.run([sys.executable, 'test_stringutils.py'], "
                                         "capture_output=True, text=True); assert r.returncode == 0, r.stdout + r.stderr; print('ok')")},
    {"name": "fix_off_by_one",
     "files": {"seq.py": "def last_n(items, n):\n    return items[len(items) - n - 1:]\n"},
     "task": ("last_n(items, n) in seq.py must return the LAST n items of the list. It currently returns one extra "
              "item (an off-by-one error). Fix it so last_n([1,2,3,4,5], 2) == [4,5] and last_n([1,2,3], 0) == []."),
     "check": lambda ws: _run_check(ws, "import seq; assert seq.last_n([1,2,3,4,5], 2) == [4,5]; "
                                         "assert seq.last_n([1,2,3], 0) == []; assert seq.last_n([1,2,3], 3) == [1,2,3]; print('ok')")},
    {"name": "change_a_constant",
     "files": {"discount.py": "def price_after_discount(price):\n    return price - price * 0.1\n"},
     "task": "Change the discount rate in discount.py from 10% to 15% (0.1 -> 0.15). Keep the function name and behavior otherwise identical.",
     "check": lambda ws: _run_check(ws, "import discount; assert abs(discount.price_after_discount(100) - 85.0) < 1e-6; print('ok')")},
]


# -------------------------------------------------------------------------------------------------------- instrumentation

class RequestBudget:
    """A shared cap on live calls across the whole bench run, regardless of how many units/turns ask for one."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def wrap(self, post: Callable[..., tuple[int, dict[str, Any]]]) -> Callable[..., tuple[int, dict[str, Any]]]:
        def wrapped(*a: Any, **kw: Any) -> tuple[int, dict[str, Any]]:
            if self.used >= self.limit:
                return 429, {"error": {"message": f"local bench request budget ({self.limit}) exhausted"}}
            self.used += 1
            return post(*a, **kw)
        return wrapped


class Instrumented:
    """Wraps a `post` callable and records per-call metrics for the measurement table."""

    def __init__(self, post: Callable[..., tuple[int, dict[str, Any]]]):
        self.post = post
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: int = tyumgu_agent.HTTP_TIMEOUT) -> tuple[int, dict[str, Any]]:
        t0 = time.time()
        status, data = self.post(url, headers, body, timeout=timeout)
        seconds = time.time() - t0
        msg = ((data.get("choices") or [{}])[0].get("message") or {}) if isinstance(data, dict) else {}
        think = "".join(tyumgu_agent.THINK_RE.findall(msg.get("content") or ""))
        self.calls.append({"seconds": round(seconds, 1), "status": status,
                            "request_chars": len(json.dumps(body, ensure_ascii=False)),
                            "think_chars": len(think), "had_native_tool_calls": bool(msg.get("tool_calls"))})
        return status, data


def run_unit(unit: dict[str, Any], base_url: str, model: str, post: Callable[..., tuple[int, dict[str, Any]]],
             max_turns: int = tyumgu_agent.MAX_TURNS_DEFAULT) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="tyumgu-bench-") as tmp:
        workspace = Path(tmp)
        for rel, content in unit["files"].items():
            path = workspace / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        instrumented = Instrumented(post)
        agent = tyumgu_agent.TyumguAgent(workspace, model, base_url, unit.get("allowlist"), max_turns=max_turns, post=instrumented)
        t0 = time.time()
        result = agent.run(unit["task"])
        seconds = time.time() - t0
        passed, detail = unit["check"](workspace)
        calls = instrumented.calls
        avg = (lambda key: round(sum(c[key] for c in calls) / len(calls))) if calls else (lambda key: 0)
        return {"name": unit["name"], "turns": result["turns"], "tool_calls": result["tool_calls"],
                "stop_reason": result["stop_reason"], "protocol": result["protocol"], "requests": len(calls),
                "seconds": round(seconds, 1), "avg_latency_s": round(sum(c["seconds"] for c in calls) / len(calls), 1) if calls else 0.0,
                "avg_prompt_tokens": avg("request_chars") // 4, "think_tokens": sum(c["think_chars"] for c in calls) // 4,
                "native_tool_calls": sum(c["had_native_tool_calls"] for c in calls), "passed": passed, "detail": detail}


def run_bench(units: list[dict[str, Any]] | None = None, base_url: str = "", model: str = DEFAULT_MODEL,
              post: Callable[..., tuple[int, dict[str, Any]]] = tyumgu_agent.post_json,
              max_turns: int = tyumgu_agent.MAX_TURNS_DEFAULT, max_requests: int = DEFAULT_MAX_REQUESTS) -> list[dict[str, Any]]:
    budget = RequestBudget(max_requests)
    wrapped = budget.wrap(post)
    return [run_unit(u, base_url, model, wrapped, max_turns=max_turns) for u in (units or UNITS)]


def render_table(records: list[dict[str, Any]]) -> str:
    cols = [("Unit", "name"), ("Pass", "passed"), ("Turns", "turns"), ("Requests", "requests"), ("Avg s/call", "avg_latency_s"),
            ("Avg prompt tok", "avg_prompt_tokens"), ("Think tok", "think_tokens"), ("Protocol", "protocol"), ("Stop", "stop_reason")]
    header = "| " + " | ".join(c[0] for c in cols) + " |"
    sep = "| " + " | ".join("---" for _ in cols) + " |"
    rows = []
    for r in records:
        cells = []
        for label, key in cols:
            v = r.get(key)
            cells.append(("PASS" if v else "FAIL") if key == "passed" else str(v))
        rows.append("| " + " | ".join(cells) + " |")
    total = len(records)
    passed = sum(1 for r in records if r["passed"])
    summary = f"\n{passed}/{total} units passed."
    return "\n".join([header, sep, *rows]) + summary


# ------------------------------------------------------------------------------------------------------------- live run

def live_post_factory(gate: str = "tyumgu", key_uri: str = "secret://llm/tyumgu/queue-token") -> Callable[..., tuple[int, dict[str, Any]]]:
    """Talks directly to the upstream queue API (never through the local proxy): resolves the bearer token in-process
    per call (cached a minute, same convention as tyumgu_proxy.start_default) and never returns/prints it."""
    from aorus_llm import gates, secrets
    cache: dict[str, Any] = {"at": 0.0, "key": ""}

    def post(url: str, headers: dict[str, str], body: dict[str, Any], timeout: int = tyumgu_agent.HTTP_TIMEOUT) -> tuple[int, dict[str, Any]]:
        if not gates.is_open(gate):
            return 503, {"error": {"message": f"owner gate {gate!r} is closed"}}
        if time.time() - cache["at"] > 60 or not cache["key"]:
            cache.update(at=time.time(), key=secrets.resolve(key_uri))
        clamped = dict(body)
        clamped["max_tokens"] = min(int(clamped.get("max_tokens") or tyumgu_agent.MAX_TOKENS_PER_CALL), tyumgu_proxy.MAX_OUTPUT)
        return tyumgu_agent.post_json(url, {"Authorization": "Bearer " + cache["key"]}, clamped, timeout=timeout)
    return post


def main() -> int:
    if os.environ.get("AIYE_TYUMGU_BENCH_LIVE") != "1":
        print("AIYE_TYUMGU_BENCH_LIVE is not '1': refusing to run (this harness's live mode is opt-in and must never "
              "run unattended or in the test suite).", file=sys.stderr)
        return 1
    max_requests = int(os.environ.get("AIYE_TYUMGU_BENCH_MAX_REQUESTS", str(DEFAULT_MAX_REQUESTS)))
    records = run_bench(base_url=tyumgu_proxy.UPSTREAM, post=live_post_factory(), max_requests=max_requests)
    print(render_table(records))
    return 0


if __name__ == "__main__":
    sys.exit(main())
