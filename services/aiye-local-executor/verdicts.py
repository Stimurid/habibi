"""What an independent reviewer said about a job's result, as evidence about the AUTHOR's model.

Owner 2026-10-13: when a good reviewer says "FAIL" about the work of a middle or weak model, that must correct the model's profile (so the choice is more
accurate) and the forecasts must count on rework instead of assuming everything works the first time. A review job (role `review` with `after` = the author's
job) ends with one verdict; this module reads it and maps it to the same words as the owner's manual ratings (`accepted` / `rework`).

The hub adds the demand `REVIEW_VERDICT: PASS|FAIL` to every such review prompt (VERDICT_SUFFIX); older and free-form reviews are read with a few patterns that
cover how reviewers actually wrote ("**PASS.**", "**FAIL - ...**", "Вердикт: требуется доработка"). Anything unclear is None: no evidence, no guess.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

VERDICT_SUFFIX = ("End your answer with exactly one last line: REVIEW_VERDICT: PASS (the work meets the brief) or REVIEW_VERDICT: FAIL "
                  "(anything is missing, wrong or could not be verified).")

_PATTERNS = (
    (re.compile(r"REVIEW_VERDICT:\s*\**\s*(rework|accepted)\b", re.I), lambda m: m.group(1).lower()),
    (re.compile(r"REVIEW_VERDICT:\s*\**\s*(PASS|FAIL)\b", re.I), lambda m: "accepted" if m.group(1).upper() == "PASS" else "rework"),
    (re.compile(r"\*\*\s*(PASS|FAIL)\b"), lambda m: "accepted" if m.group(1) == "PASS" else "rework"),
    (re.compile(r"(?:вердикт|verdict)\s*:?\s*\**\s*(PASS|FAIL)\b", re.I), lambda m: "accepted" if m.group(1).upper() == "PASS" else "rework"),
    (re.compile(r"(?:вердикт|verdict)\s*:?\s*\**\s*(требуется доработка|нужна доработка|нужны правки|нужны .{0,40}правки|не принято|отклонено)", re.I), lambda m: "rework"),
    (re.compile(r"(?:вердикт|verdict)\s*:?\s*\**\s*(принято|без замечаний|замечаний нет|проходит)", re.I), lambda m: "accepted"),
)


def parse_verdict(text: str) -> str | None:
    """The reviewer's FINAL verdict (the last match wins: the answer is at the end of the log) or None when unclear."""
    best: tuple[int, str] | None = None
    for rx, mapper in _PATTERNS:
        for m in rx.finditer(text or ""):
            if best is None or m.start() >= best[0]:
                best = (m.start(), mapper(m))
    return best[1] if best else None


# Plan final-review assembly (order D): one line per acceptance criterion; last line for an id wins.
CRITERION_RE = re.compile(
    r"(?im)^[\s>*_`#-]*CRITERION\s+([A-Za-z0-9_.-]+):\s*[*_`]*\s*(PASS|FAIL)\b")


def parse_assembly_criteria(text: str) -> dict[str, str]:
    """Map criterion id -> PASS|FAIL from a plan final-review answer (last line per id wins)."""
    out: dict[str, str] = {}
    for m in CRITERION_RE.finditer(text or ""):
        out[m.group(1)] = m.group(2).upper()
    return out


def assembly_counts(criterion_ids: list[str], parsed: dict[str, str]) -> dict[str, Any]:
    """Summarize declared criteria against parsed CRITERION lines for plan_status.assembly."""
    criteria: dict[str, str] = {}
    passed = failed = 0
    for cid in criterion_ids:
        verdict = parsed.get(cid)
        if verdict == "PASS":
            passed += 1
            criteria[cid] = "PASS"
        elif verdict == "FAIL":
            failed += 1
            criteria[cid] = "FAIL"
        else:
            criteria[cid] = "MISSING"
    return {"pass": passed, "fail": failed, "criteria": criteria}


SUBSTANTIVE_REFS = 3          # distinct code locations (path.ext or path.ext:line) that make a review substantive
SUBSTANTIVE_CHARS = 1500      # ... in an answer at least this long
SUBSTANTIVE_TAIL = 1500       # the closing part of a substantive answer where a refusal still invalidates it
SUBSTANTIVE_LONG = 4000       # a text review without code locations (papers, documents) is substantive at this length
_CODE_REF = re.compile(r"\b[\w./\\-]+\.(?:py|pyw|js|cjs|mjs|ts|tsx|json|ps1|md|toml|yaml|yml|sql|html|css|sh|go|rs|java|cs|txt)(?::\d+)?\b")


def _substantive(body: str) -> bool:
    if len(body) >= SUBSTANTIVE_LONG:
        return True
    return len(body) >= SUBSTANTIVE_CHARS and len(set(_CODE_REF.findall(body))) >= SUBSTANTIVE_REFS


def _closing_refusal(tail: str) -> bool:
    """A refusal that ends the answer: the reviewer read things, then declined to judge or tried to implement."""
    return bool(re.search(
        r"(?:can (?:this|the) worktree be made writable|cannot (?:write to|make) (?:the |this )?worktree(?: writable)?|"
        r"(?:could not|cannot|can't) (?:complete|perform) (?:or verify )?the requested (?:work|review)|"
        r"\bI\s+(?:have\s+)?implemented\b|\bI\s+will\s+implement\b|"
        r"\b(?:please\s+)?(?:provide|give\s+me)\b.{0,55}\b(?:writable\s+worktree|access)\b|"
        r"\bне\s+могу\s+(?:прочитать|проверить|изучить|рецензировать)\b|"
        r"\b(?:дайте|предоставьте)\b.{0,55}\b(?:доступ|записываем\w*\s+worktree|рабоч\w*\s+дерев\w*)\b)",
        tail, re.I))


def invalid_review(text: str) -> bool:
    """A reviewer that tried to implement the order has not judged the code."""
    body = re.sub(r"(?im)^\s*REVIEW_VERDICT:\s*(?:PASS|FAIL|rework|accepted)\s*$", "", text or "").strip()
    if not body:
        return True
    if _substantive(body):
        # A review that cites many places in the code has read it. Honest caveats inside it ("the sha256 I cannot verify
        # without running") are not refusals: 2026-12-09 they made 1111 of 1587 reviews 'invalid' and bought 247 repeat
        # reviews. Only a refusal in the closing part of the answer still counts.
        return _closing_refusal(body[-SUBSTANTIVE_TAIL:])
    # A location by itself is not a review, and cannot excuse a refusal.
    file_line = re.search(r"\b[\w./\\-]+\.[\w]+:\d+\b", body)
    refusal_patterns = (
        r"\bI\s+(?:have\s+not|haven't|did\s+not|didn't|cannot|can't|could\s+not|couldn't)\s+(?:read|review|inspect|check|access|verify)\b",
        r"\bI\s+am\s+unable\s+to\s+(?:read|review|inspect|check|access|verify)\b",
        r"\b(?:please\s+)?(?:provide|need|require|give\s+me)\b.{0,55}\b(?:writable\s+worktree|access)\b",
        r"\bI\s+(?:will|can|could)\s+(?:read|review|inspect|check)\b.{0,80}\b(?:once|later|when|after)\b",
        r"\bI\s+(?:have\s+)?implemented\b|\bI\s+will\s+implement\b",
        r"\bне\s+(?:читал[а]?|прочитал[а]?|изучил[а]?|проверил[а]?|смог(?:ла)?\s+(?:прочитать|проверить|изучить))\b",
        r"\bне\s+могу\s+(?:прочитать|проверить|изучить|рецензировать)\b",
        r"\b(?:нужен|дайте|предоставьте|прошу)\b.{0,55}\b(?:доступ|записываем\w*\s+worktree|рабоч\w*\s+дерев\w*)\b",
        r"\b(?:проверю|прочитаю|изучу)\b.{0,80}\b(?:позже|когда|после)\b",
        r"\b(?:внес[ла]?\s+правки|реализовал[а]?|исправлю|реализую)\b",
    )
    refusal = any(re.search(pattern, body, re.I) for pattern in refusal_patterns)
    if refusal:
        return True
    if re.search(
        r"(?:can (?:this|the) worktree be made writable|cannot (?:write to|make) (?:the |this )?worktree(?: writable)?|"
        r"(?:could not|cannot|can't) (?:complete|perform) (?:or verify )?the requested work)",
        body, re.I):
        return True
    if re.fullmatch(r"no\s+(?:bugs?|defects?|issues?)\s+(?:found|identified)[.!?]?", body, re.I):
        return True
    if file_line:
        # The words after the location must actually say something about code.
        statement = body[file_line.end():].partition("\n")[0].lstrip(" :;,-")
        describes_code = re.search(
            r"\b(?:rejects?|accepts?|handles?|returns?|raises?|fails?|passes?|breaks?|"
            r"omits?|miss(?:es)?|ignores?|allows?|checks?|parses?|changes?|changed|works?|correct|"
            r"incorrect|missing|defect|bug|regression|error|wrong|unhandled|"
            r"неверн\w*|ошибк\w*|сломан\w*|отсутств\w*)\b", statement, re.I)
        return not (describes_code and len(re.findall(r"\b\w+\b", statement)) >= 2)
    finding = re.search(r"\b(?:bug|broken|fails?|misses?|missing|ignor(?:e[ds]?|ing)|incorrect|defect|regression|error|wrong|"
                        r"rejects?|omits?|unhandled|неверн|ошибк|сломано|отсутств)\b", body, re.I)
    return not finding


# What a FAIL review complained about (B17 4): a keyword classifier over the review text, English and Russian. Deliberately coarse and honest:
# a finding that matches no class is `other`; the counts say what a model tends to get wrong, they are not a diagnosis.
CATEGORIES = {
    "checker_too_weak": r"(test|check|assert|проверк|тест)[^.\n]{0,60}(too weak|weak|does not (verify|check|catch)|doesn't (verify|check|catch)|"
                        r"vacuous|always pass|не проверя|слаб|ничего не ловит)|(too weak|vacuous|слаб)[^.\n]{0,40}(test|check|assert|тест|проверк)",
    "missing_requirement": r"\b(missing|not implemented|absent|omitted|forgot)|не реализован|отсутству|пропущен|не хватает|не сделан",
    "wrong_behavior": r"\b(bug|incorrect|wrong|broken|regression|crash|exception|fails to|failing|fails when)\b|неверн|ошибк|сломан|не работает",
    "wrong_structure": r"(architect|structure|design|layering|coupling|duplicat|dead code|структур|архитектур|дублир|лишн)",
    "unverified": r"(could not be verified|cannot verify|not verified|no evidence|not tested|untested|не проверен|не подтвержд|нет доказательств|без тестов)",
    "scope": r"(out of scope|scope creep|unrequested|beyond the (brief|task)|вне задач|не просил|лишние изменения)",
    "wording": r"(wording|typo|naming|docstring|comment|readme|documentation|формулиров|опечатк|именован|документац)",
}
_CATEGORY_RX = {k: re.compile(v, re.I) for k, v in CATEGORIES.items()}


def categorize(text: str) -> list[str]:
    """Categories mentioned in a review text (sorted by number of hits, most frequent first); [] when nothing matches. Call it for FAIL reviews only."""
    hits = {k: len(rx.findall(text or "")) for k, rx in _CATEGORY_RX.items()}
    found = sorted((k for k, n in hits.items() if n), key=lambda k: (-hits[k], k))
    return found or ["other"]


def _verdict_and_categories(log: bytes) -> tuple[Any, list[str]]:
    text = log.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")[-6000:]
    verdict = parse_verdict(text)
    return verdict, categorize(text) if verdict == "rework" else []


def review_verdicts(root: Path) -> dict[str, dict[str, Any]]:
    """author job id -> {"verdict": accepted|rework, "reviewer_job": ..., "reviewer": agent/model} from every finished review job that followed it
    (the latest review wins)."""
    import json_cache
    out: dict[str, dict[str, Any]] = {}
    for folder in sorted((Path(root) / "jobs").glob("jx-*")):
        try:
            spec = json_cache.read(folder / "spec.json")
            status = json_cache.read(folder / "status.json")
        except (OSError, ValueError):
            continue
        if spec.get("role") != "review" or not spec.get("after") or status.get("state") != "SUCCEEDED":
            continue
        try:
            verdict, categories = json_cache.derived(folder / "stdout.log", "review-verdict", _verdict_and_categories)
        except OSError:
            continue
        if verdict:
            out[spec["after"]] = {"verdict": verdict, "reviewer_job": spec["job_id"], "reviewer": f"{spec['agent']}/{spec.get('model') or 'default'}",
                                  "categories": categories}
    return out
