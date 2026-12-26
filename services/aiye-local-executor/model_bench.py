"""A small fixed battery to rank models the same way (owner 2026-10-13: "ranks" need speed, tokens, limits, context and specialisation,
not just a feeling about how smart a model is).

Six short tasks with automatic checkers (no model grades another): strict one-word classification, JSON extraction, writing a function that
is then RUN against assertions, a word problem, an exact-length summary, an answer in Russian. For every model and task we record: passed or not,
seconds, prompt/completion tokens, completion tokens per second. Per model we add what the catalogue says (context window, tools, modality) and the
rate-limit headers the API sent back. Results go to `<root>/model_profiles.json`; this is a SNAPSHOT of one run, not a verdict: models, prices
and free lineups change, rerun it.

Direct API calls on purpose: the hub's CLI preamble confuses small models (first trial 2026-10-13), and we want to measure the model.
Only FREE OpenRouter ids and the owner's MiniMax plan key are used; nothing here can spend money on OpenRouter.

  python model_bench.py --root C:\\AI\\llm\\aiye-executor [--only <substring>]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, r"C:\projects\Proteus\src")

MODELS = [
    {"id": "particle-ai/particle-1:free", "via": "openrouter"},
    {"id": "nvidia/nemotron-3.5-super-vl:free", "via": "openrouter"},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "via": "openrouter"},
    {"id": "MiniMax-M3.1-Flash", "via": "minimax"},
    {"id": "MiniMax-M3", "via": "minimax"},
    {"id": "qwen3.8-27b-w4a16-awq", "via": "tyumgu"},          # the university's shared Qwen: only while the owner's gate is open, one request at a time
]
# facts the OpenRouter catalogue cannot give (not listed there): measured or read from the server
MANUAL_META = {"tyumgu:qwen3.8-27b-w4a16-awq": {"context_length": 32768, "supports_tools": True, "modality": "text->text"}}
ENDPOINTS = {"openrouter": ("https://openrouter.ai/api/v1/chat/completions", "secret://llm/openrouter/api-key"),
             "minimax": ("https://api.minimaxi.chat/v1/chat/completions", "secret://llm/minimax/api-key"),
             "tyumgu": (__import__("tyumgu_endpoint").base_url() + "/chat/completions", "secret://llm/tyumgu/queue-token")}


def _extract_code(text: str) -> str:
    m = re.findall(r"```(?:python)?\s*(.*?)```", text, re.S)
    return (m[0] if m else text).strip()


def run_hidden_tests(text: str, assertions: str) -> bool:
    """Run returned Python in a temporary module against a separate test file.

    This executes model output. Python -I limits imports but is not a security sandbox.
    Run the benchmark only with trusted model providers on a disposable host.
    """
    directory = HERE / ("bench_case_" + uuid.uuid4().hex)
    directory.mkdir()
    try:
        module = directory / "candidate.py"
        test = directory / "hidden_test.py"
        module.write_text(_extract_code(text), encoding="utf-8")
        test.write_text("import importlib.util\n"
                        "spec = importlib.util.spec_from_file_location('candidate', " + repr(str(module)) + ")\n"
                        "candidate = importlib.util.module_from_spec(spec)\n"
                        "spec.loader.exec_module(candidate)\n" + assertions, encoding="utf-8")
        try:
            return subprocess.run([sys.executable, "-I", str(test)], cwd=directory,
                                  capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    finally:
        shutil.rmtree(directory)


def check_code(text: str) -> bool:
    return run_hidden_tests(text, "assert candidate.is_palindrome('A man, a plan, a canal: Panama') is True\n"
                            "assert candidate.is_palindrome('hello') is False\n"
                            "assert candidate.is_palindrome('') is True\n")


IMPLEMENT_TESTS = """def check_merge(source, expected):
    intervals = list(source)
    before = intervals.copy()
    result = candidate.merge_intervals(intervals)
    assert result == expected
    assert result is not intervals
    assert intervals == before

check_merge([], [])
check_merge([(5, 7)], [(5, 7)])
check_merge([(5, 7), (1, 3), (2, 6), (9, 10)], [(1, 7), (9, 10)])
check_merge([(1, 2), (2, 4), (8, 9)], [(1, 4), (8, 9)])
check_merge([(10, 12), (3, 4), (1, 2)], [(1, 2), (3, 4), (10, 12)])
check_merge([(0, 10), (2, 3), (4, 5)], [(0, 10)])
"""

FIX_TESTS = """assert candidate.first_unique('swiss') == 'w'
assert candidate.first_unique('aabb') is None
assert candidate.first_unique('') is None
assert candidate.first_unique('abac') == 'b'
assert candidate.first_unique('x') == 'x'
"""


def check_implement(text: str) -> bool:
    return run_hidden_tests(text, IMPLEMENT_TESTS)


def check_fix(text: str) -> bool:
    return run_hidden_tests(text, FIX_TESTS)


def check_review(text: str) -> bool:
    answer = text.lower()
    # A keyword mention is not a finding when the answer explicitly dismisses it.
    offset_denial = re.search(
        r"\b(?:negative|less than zero)\s+(?:offsets?|pages?|skips?)\s+"
        r"(?:are|is|remain|will be)\s+(?:perfectly\s+)?(?:safe|valid|fine|harmless|correct)\b"
        r"|\b(?:offsets?|pages?|skips?)\b[^;.!?\n]{0,50}"
        r"\b(?:do(?:es)?\s+not|don't|doesn't|never|cannot|can't)\s+"
        r"(?:cause|break|affect|select|slice)\b"
        r"|\b(?:negative\s+)?offsets?\b[^;.!?\n]{0,35}"
        r"\b(?:not\s+(?:a|an)\s+|no\s+)(?:bug|problem|issue)\b", answer)
    mutation_denial = re.search(
        r"\b(?:cache|cached|sort|sorting|input|original)\b[^;!?\n]{0,60}"
        r"\b(?:do(?:es)?\s+not|don't|doesn't|will\s+not|won't|never|cannot|can't)\s+"
        r"(?:mutat\w*|modif\w*|chang\w*|sort\w*)\b"
        r"|\b(?:no|without)\s+(?:input\s+|original\s+|caller\s+)?"
        r"(?:mutation|modification|side.effect)\b"
        r"|\b(?:cache|cached|sort|sorting)\b[^;!?\n]{0,50}"
        r"\b(?:not\s+(?:a|an)\s+|no\s+)(?:bug|problem|issue)\b", answer)
    negative_offset = bool(re.search(r"offset|page|skip|pagination", answer)) and bool(
        re.search(r"negative|less than zero|<\s*0|invalid|unvalidated|clamp", answer))
    input_mutation = bool(re.search(r"cache|cached|shared|original|input|caller", answer)) and bool(
        re.search(r"mutat|modif|in.place|sorts|side.effect", answer))
    return negative_offset and input_mutation and not offset_denial and not mutation_denial


STRICT_SCHEMA = {"type": "object", "required": ["status", "count", "tags"], "additionalProperties": False,
                 "properties": {"status": {"type": "string", "enum": ["ready", "blocked"]},
                                "count": {"type": "integer", "minimum": 0},
                                "tags": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2}}}


def check_strict_format(text: str) -> bool:
    try:
        data = json.loads(text.strip())
    except (ValueError, TypeError):
        return False
    return (isinstance(data, dict) and set(data) == set(STRICT_SCHEMA["required"])
            and data["status"] == "ready" and type(data["count"]) is int and data["count"] == 3
            and type(data["tags"]) is list and data["tags"] == ["alpha", "beta"])


LONG_CONTEXT_FACT = "The cobalt ledger's access phrase is silver heron 47."
LONG_CONTEXT_PROMPT = ("Read this record and answer the question at the end with only the access phrase.\n"
                       + "Routine inventory notes record ordinary boxes labels shelves and dates. " * 300
                       + LONG_CONTEXT_FACT + "\n"
                       + "Routine inventory notes record ordinary boxes labels shelves and dates. " * 300
                       + "\nWhat is the cobalt ledger's access phrase?")


def check_long_context(text: str) -> bool:
    return text.strip().lower().strip(".\"'` ") == "silver heron 47"


REVIEW_DIFF = """@@ -1,7 +1,25 @@
 def list_items(items, offset=0, limit=10):
-    return items[max(0, offset):max(0, offset) + limit]
+    # Cache the sorted view for repeated requests.
+    cached = items
+    cached.sort(key=lambda item: item['name'])
+    if limit <= 0:
+        return []
+    end = offset + limit
+    selected = cached[offset:end]
+    return selected

 def render_page(items, offset, limit):
-    page = list_items(items, offset, limit)
+    page = list_items(items, offset, limit)
     return [item['name'] for item in page]

 def route(request, items):
     raw_offset = request.get('offset', '0')
     raw_limit = request.get('limit', '10')
     offset = int(raw_offset)
     limit = int(raw_limit)
     page = render_page(items, offset, limit)
     return {'items': page, 'count': len(page)}
     # Keep the response shape stable for callers.
"""


def check_json(text: str) -> bool:
    m = re.search(r"\{.*\}", text, re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except (ValueError, TypeError, AttributeError):
        return False
    try:
        return d.get("name") == "Anna Petrova" and str(d.get("date")) == "2026-03-14" and float(str(d.get("amount")).replace(",", ".") or 0) == 1250.5
    except (ValueError, TypeError, AttributeError):
        return False


def words(s: str) -> int:
    return len(re.findall(r"\w+", s))


TASKS = [
    {"id": "classify", "prompt": "Classify each sentence as billing, sales or support. Reply with exactly three lines, each only the label, nothing else.\n1) The invoice is overdue\n2) I would like a quote for 50 licences\n3) My login does not work",
     "check": lambda t: [l.strip().lower().strip(".") for l in t.strip().splitlines() if l.strip()][-3:] == ["billing", "sales", "support"]},
    {"id": "json_extract", "prompt": "Extract JSON with keys name, date (YYYY-MM-DD), amount (number) from: 'On 14 March 2026 Anna Petrova paid 1250.50 EUR.' Reply with the JSON object only.", "check": check_json},
    {"id": "code", "prompt": "Write a Python function is_palindrome(s) that ignores case and non-alphanumeric characters. Reply with only a python code block.", "check": check_code},
    {"id": "reasoning", "prompt": "A train leaves at 09:15 and arrives at 12:40, with a 25-minute stop in the middle. How many minutes was it actually moving? Reply with only the number.",
     "check": lambda t: re.findall(r"\d+", t.strip())[-1:] == ["180"]},
    {"id": "summary", "prompt": "Summarize in at most 20 words, one sentence: 'The hub routes jobs to several command-line agents, tracks their limits and costs, runs tests itself and asks a reviewer to check the result before a human accepts it.'",
     "check": lambda t: 0 < words(t.strip()) <= 22 and t.strip().count(".") <= 1},
    {"id": "russian", "role": "language", "prompt": "Ответь по-русски одним предложением: зачем нужен резервный план при сбое сервера?",
     "check": lambda t: len(re.findall(r"[а-яА-Я]", t)) > 15 and len(re.findall(r"[a-zA-Z]", t)) < len(re.findall(r"[а-яА-Я]", t))},
    {"id": "implement", "role": "implement", "prompt": "Write a Python module defining merge_intervals(intervals). Input is a list of (start, end) integer tuples with start <= end, in any order. Return a NEW sorted list of merged tuples. Overlapping or touching intervals merge. Empty input returns []. Return only module code.", "check": check_implement},
    {"id": "fix", "role": "fix", "prompt": "Fix this Python function and return only the complete function code. It should return the first character occurring exactly once, or None. The failing test is first_unique('swiss') == 'w'.\n\ndef first_unique(s):\n    for char in s:\n        if s.count(char) > 1:\n            return char\n    return None", "check": check_fix},
    {"id": "review", "role": "review", "prompt": "Review this diff. Name the two correctness defects and explain their effects.\n" + REVIEW_DIFF, "check": check_review},
    {"id": "long_context", "role": "context", "prompt": LONG_CONTEXT_PROMPT, "check": check_long_context},
    {"id": "strict_format", "role": "structured", "prompt": "Return only JSON conforming to this schema: " + json.dumps(STRICT_SCHEMA) + ". Set status to ready, count to three, and tags to alpha then beta.", "check": check_strict_format},
]

for task in TASKS:
    task.setdefault("role", {"classify": "classify", "json_extract": "extract", "code": "code_baseline",
                             "reasoning": "reason", "summary": "summarize"}.get(task["id"], task["id"]))


def request(url: str, body: bytes | None = None, headers: dict | None = None,
            timeout: int = 180) -> tuple[dict, dict]:
    """The only network boundary; replace this function in offline tests."""
    req = urllib.request.Request(url, body, headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read()), dict(response.headers)


def call(via: str, model: str, prompt: str, key: str) -> dict:
    url, _ = ENDPOINTS[via]
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 1800, "temperature": 0}).encode()
    t0 = time.monotonic()
    try:
        data, hdr = request(url, body, {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}", "seconds": round(time.monotonic() - t0, 1), "headers": dict(e.headers), "detail": e.read()[:160].decode("utf-8", "replace")}
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__, "seconds": round(time.monotonic() - t0, 1)}
    secs = time.monotonic() - t0
    msg = ((data.get("choices") or [{}])[0].get("message") or {})
    text = re.sub(r"<think>.*?</think>", "", msg.get("content") or "", flags=re.S).strip()
    u = data.get("usage") or {}
    out_tok = u.get("completion_tokens")
    return {"text": text, "seconds": round(secs, 1), "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": out_tok,
            "tok_per_s": round(out_tok / secs, 1) if out_tok and secs else None,
            "headers": {k: v for k, v in hdr.items() if k.lower().startswith(("x-ratelimit", "retry-after"))}}


def catalogue() -> dict[str, dict]:
    data, _ = request("https://openrouter.ai/api/v1/models", timeout=30)
    return {m["id"]: m for m in data["data"]}


def summarize_runs(task: dict, responses: list[dict]) -> dict:
    if not responses:
        raise ValueError("at least one response is required")
    runs = []
    for response in responses:
        answer = response.get("text") or ""
        try:
            passed = bool(answer) and "error" not in response and bool(task["check"](answer))
        except (ValueError, TypeError, AttributeError, KeyError):
            passed = False
        runs.append({"pass": passed, **{key: value for key, value in response.items()
                                          if key not in ("text", "headers")}, "answer": answer[:160]})
    seconds = [item["seconds"] for item in runs if isinstance(item.get("seconds"), (int, float))]
    passed_runs = sum(item["pass"] for item in runs)
    return {**runs[0], "pass": passed_runs == len(runs), "pass_rate": passed_runs / len(runs),
            "passed_runs": passed_runs, "repeat": len(runs), "runs": runs,
            "seconds_min": min(seconds) if seconds else None,
            "seconds_max": max(seconds) if seconds else None,
            "seconds_spread": round(max(seconds) - min(seconds), 3) if seconds else None,
            "seconds_median": statistics.median(seconds) if seconds else None}


def role_scores(tasks: dict) -> dict:
    scores: dict[str, dict] = {}
    for task in TASKS:
        result = tasks.get(task["id"])
        if result is None:
            continue
        entry = scores.setdefault(task["role"], {"passed_runs": 0, "total_runs": 0, "score": 0.0})
        entry["passed_runs"] += result["passed_runs"]
        entry["total_runs"] += result["repeat"]
    for entry in scores.values():
        entry["score"] = entry["passed_runs"] / entry["total_runs"] if entry["total_runs"] else 0.0
    return scores


def run(root: Path, only: str | None, repeat: int = 1) -> dict:
    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    import executor  # noqa: F401  (puts aorus_llm on the path)
    from aorus_llm import secrets
    keys = {}
    cat = catalogue()
    out_path = root / "model_profiles.json"
    profiles = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
    for m in MODELS:
        if only and only not in m["id"]:
            continue
        if m["via"] == "tyumgu":
            from aorus_llm import gates
            if not gates.is_open("tyumgu"):
                print("skipped", m["id"], "- the owner's TyumGU gate is closed")
                continue
        keys.setdefault(m["via"], secrets.resolve(ENDPOINTS[m["via"]][1]))
        manual = MANUAL_META.get(f"{m['via']}:{m['id']}")
        meta = cat.get(m["id"]) or {}
        prof = {"via": m["via"], "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "context_window": (manual or {}).get("context_length", meta.get("context_length")),
                "supports_tools": (manual or {}).get("supports_tools", "tools" in (meta.get("supported_parameters") or [])),
                "modality": (manual or {}).get("modality", (meta.get("architecture") or {}).get("modality")),
                "tasks": {}, "limit_headers": {}, "repeat": repeat}
        for t in TASKS:
            responses = []
            for _ in range(repeat):
                response = call(m["via"], m["id"], t["prompt"], keys[m["via"]])
                prof["limit_headers"].update(response.pop("headers", {}) or {})
                responses.append(response)
                time.sleep(4 if m["via"] == "openrouter" else 1)  # free-model rate limit
            prof["tasks"][t["id"]] = summarize_runs(t, responses)
        all_runs = [item for task in prof["tasks"].values() for item in task["runs"]]
        done = [item for item in all_runs if "error" not in item]
        prof["passed"] = f"{sum(v['pass'] for v in prof['tasks'].values())}/{len(TASKS)}"
        prof["median_seconds"] = statistics.median(v["seconds"] for v in done) if done else None
        speeds = [v["tok_per_s"] for v in done if v.get("tok_per_s")]
        prof["median_tok_per_s"] = statistics.median(speeds) if speeds else None
        prof["role_scores"] = role_scores(prof["tasks"])
        profiles[f"{m['via']}:{m['id']}"] = prof
        out_path.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
    return profiles


def table(profiles: dict) -> str:
    lines = [f"{'model':58s} {'pass':>5s} {'ctx':>9s} {'tools':>5s} {'med s':>6s} {'tok/s':>6s}  failed"]
    for name, p in profiles.items():
        failed = ",".join(t for t, v in p["tasks"].items() if not v["pass"])
        lines.append(f"{name[:58]:58s} {p['passed']:>5s} {str(p['context_window']):>9s} {str(p['supports_tools']):>5s} {str(p['median_seconds']):>6s} {str(p['median_tok_per_s']):>6s}  {failed}")
        for role, score in p.get("role_scores", {}).items():
            lines.append(f"  role {role}: {score['score']:.0%} ({score['passed_runs']}/{score['total_runs']})")
        for task_id, result in p["tasks"].items():
            if "pass_rate" in result:
                lines.append(f"  {task_id}: {result['pass_rate']:.0%} pass; seconds "
                             f"{result['seconds_min']}..{result['seconds_max']} "
                             f"(spread {result['seconds_spread']})")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path(r"C:\AI\llm\aiye-executor"))
    ap.add_argument("--only")
    ap.add_argument("--repeat", type=int, default=1)
    a = ap.parse_args()
    if a.repeat < 1:
        ap.error("--repeat must be at least 1")
    print(table(run(a.root, a.only, a.repeat)))
