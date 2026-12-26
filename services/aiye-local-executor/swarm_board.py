"""Habibi swarm keeper v1. Only the hub writes; workers supply messages, never decisions.

board.json is the atomic journal/checkpoint. Markdown and JSONL are derived views.
A claim is durable before dispatch: use its token as the dispatch idempotency key.
Reconcile a missing binding against the hub before considering another dispatch.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import loop_engine


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def label(value, limit=500):
    require(isinstance(value, str) and value.strip() and len(value) <= limit, "invalid text")
    return value.strip()


def ident(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,79}", value)
            and not value.endswith(".") and not re.match(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\.|$)", value),
            "invalid id")
    return value


def limits(value, card=False):
    require(isinstance(value, dict), "budget required")
    for key in ("max_seconds", "max_tokens", "max_rounds"):
        require(type(value.get(key)) is int and value[key] > 0, "positive budget: " + key)
    require(not card or value["max_rounds"] <= 3, "at most three rounds")
    return dict(value)


def validate_sprint(doc, kind="PROBLEM"):
    """Check structured input before rendering PROBLEM.md or RESULT.md."""
    require(isinstance(doc, dict) and kind in ("PROBLEM", "RESULT"), "invalid sprint")
    for key in ("problem", "recipe", "acceptance") if kind == "PROBLEM" else (
            "problem", "result", "gaps", "decisions", "cost"):
        label(doc.get(key), 10000)
    if kind == "PROBLEM":
        limits(doc.get("budget"))
        require(doc.get("duration") in ("day", "week"), "invalid duration")
    return doc


def parse_message(output, cid):
    lines = output.rstrip().splitlines() if isinstance(output, str) else []
    if not lines or not lines[-1].startswith("SWARM_MSG"):
        return None
    m = re.fullmatch(r"SWARM_MSG v1 \| card=([^ |]+) \| kind=(note|ask|done|block|abstain) \| (.{1,500})", lines[-1])
    require(m and m[1] == cid, "bad SWARM_MSG")
    return {"kind": m[2], "text": label(m[3])}


def scope_key(path):
    parts = label(path).replace("\\", "/").casefold().rstrip("/").split("/")
    require(all(p and p not in (".", "..") and p == p.strip() for p in parts), "invalid scope")
    return "/".join(parts) + "/"


def overlap(a, b):
    return any(x.startswith(y) or y.startswith(x)
               for x in map(scope_key, a["scope"]) for y in map(scope_key, b["scope"]))


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)


def atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def locked(root):
    # The OS releases a lock across crashes. Keep the lock outside the git tree.
    key = hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()
    with (Path(tempfile.gettempdir()) / ("habibi-swarm-" + key + ".lock")).open("a+b") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield


def stop(card, reason):
    card.update(state="frozen", reason=reason, lease_until=0, fencing_token=None)


def exhausted(obj, now, dispatch=False):
    b = obj["budget"]
    if "admission_usage" in obj:
        # Only invitations spend the negotiation allowance. The job itself has
        # independent execution limits enforced by the native scheduler.
        obj=obj["admission_usage"]
        now=obj["closed"]
    if now - obj["created"] >= b["max_seconds"] or obj["seconds"] > b["max_seconds"]:
        return "TIME_CAP"
    if obj["tokens"] > b["max_tokens"] or dispatch and obj["tokens"] >= b["max_tokens"]:
        return "BUDGET_CAP"
    if dispatch and obj["attempts"] >= b["max_rounds"]:
        return "ROUND_CAP"


def retry(c, reason, mode, now):
    # Project the card's strict-loop instance into the existing order engine.
    # No hub order is written. Keep the decision and state in the same CAS as the receipt.
    oid = "od-" + hashlib.sha256(c["id"].encode()).hexdigest()[:12]
    failures = [{"id": c["id"], "diagnostic": reason, "error_class": mode}]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        if c.get("loop"):
            loop_engine._strict_save(root, c["loop"])
        state, decision = loop_engine.strict_decide(
            root, oid, "swarm", str(c["revision"]), failures, jobs_to_reserve=0,
            round_limit=c["budget"]["max_rounds"] - 1)
    c.update(loop=state, failure_signature=reason, fail_mode=mode, state="rework", reason=decision)
    if decision != "ENQUEUE" or exhausted(c, now, True):
        stop(c, decision if decision != "ENQUEUE" else exhausted(c, now, True))


class Board:
    def __init__(self, root, clock=time.time):
        self.root = Path(root).resolve()
        self.path = self.root / "board.json"
        self.clock = clock

    def init(self, goal, anchor, budget, wip=3, reviews=2):
        with locked(self.root):
            require(not self.path.exists(), "board exists")
            require(type(wip) is int and 1 <= wip <= 5 and type(reviews) is int and 1 <= reviews <= 5, "bad WIP")
            require(len(label(anchor, 2000).splitlines()) <= 5, "anchor over five lines")
            now = self.clock()
            d = dict(schema="habibi.swarm.v1", goal=self.root.name, text=label(goal, 100000),
                     anchor=anchor.strip(), budget=limits(budget), wip=wip, reviews=reviews,
                     created=now, updated=now, tokens=0, seconds=0, attempts=0, cards={},
                     notes=[], events=[], sources={}, breakers={}, revision=0)
            self._save(d)
            return d

    def snapshot(self):
        d = json.loads(self.path.read_text(encoding="utf-8"))
        require(d["schema"] == "habibi.swarm.v1", "unknown schema")
        return d

    def _save(self, d):
        atomic(self.path, dump(d) + "\n")
        self._render(d)

    def rebuild(self):
        with locked(self.root):
            self._render(self.snapshot())

    def _render(self, d):
        lines = [f'# {d["goal"]} r{d["revision"]} | {d["tokens"]} tokens']
        for cid, c in d["cards"].items():
            title = c["title"].replace("\n", " ")
            lines.append(f'{cid} r{c["revision"]} {c["state"]} {title[:70]} {c.get("reason") or ""}'.rstrip())
            atomic(self.root / "cards" / (cid + ".md"), f"---\n{dump(c)}\n---\n# {title}\n{c['acceptance']}\n")
        atomic(self.root / "GOAL.md", d["text"] + "\n")
        atomic(self.root / "anchor.md", d["anchor"] + "\n")
        atomic(self.root / "notes.jsonl", "".join(dump(n) + "\n" for n in d["notes"]))
        atomic(self.root / "board.md", "\n".join(lines)[:1999] + "\n")

    def _event(self, d, c, action, actor):
        c["revision"] += 1
        d["revision"] += 1
        c["updated"] = d["updated"] = self.clock()
        d["events"].append(dict(card=c["id"], revision=d["revision"], at=d["updated"],
                                action=action, state=c["state"], actor=actor, card_revision=c["revision"]))

    def wake(self, since, actor="planner"):
        return [e for e in self.snapshot()["events"] if e["revision"] > since and e["actor"] != actor]

    def add(self, spec):
        with locked(self.root):
            d = self.snapshot()
            cards = d["cards"]
            cid = ident(spec.get("id"))
            require(cid.casefold() not in {k.casefold() for k in cards}, "duplicate id")
            require(spec.get("size") in ("XS", "S", "M"), "invalid size")
            deps, parent = spec.get("depends_on", []), spec.get("parent")
            require(isinstance(deps, list) and all(isinstance(x, str) and x in cards for x in deps), "invalid dependency")
            require(parent is None or parent in cards and cards[parent]["depth"] < 2, "bad parent or depth")
            scope = spec.get("scope")
            require(isinstance(scope, list) and scope and all(map(scope_key, scope)), "scope required")
            c = dict(id=cid, goal=d["goal"], title=label(spec.get("title")), size=spec["size"],
                     acceptance=label(spec.get("acceptance"), 2000), scope=scope, depends_on=deps,
                     ticket=spec.get("ticket"),
                     sprint=ident(spec.get("sprint")), recipe=label(spec.get("recipe")), parent=parent,
                     depth=cards[parent]["depth"] + 1 if parent else 0, task_ledger=spec.get("task_ledger", []),
                     progress_ledger=[], state="ready" if all(cards[k]["state"] == "done" for k in deps) else "planned",
                     attempts=0, revision=0, budget=limits(spec.get("budget"), True), created=self.clock(),
                     lease_until=0, fencing_token=None, failure_signature=None, fail_mode=None, false_done=False,
                     artifacts=[], owner=None, tokens=0, seconds=0, job_id=None)
            cards[cid] = c
            self._event(d, c, "add", "planner")
            self._save(d)
            return c

    def context(self, cid):
        d = self.snapshot()
        c = d["cards"][cid]
        neighbors = [v for k, v in d["cards"].items() if cid != k and (
            cid in v["depends_on"] or k in c["depends_on"] or overlap(c, v))]
        return dict(anchor=d["anchor"], card=c, neighbors=neighbors[:7],
                    notes=[n for n in d["notes"] if n["card"] == cid])

    @staticmethod
    def _available(d, c, now):
        cards = d["cards"].values()
        running = [v for v in cards if v["state"] == "running"]
        return (c["state"] in ("ready", "rework") and not exhausted(c, now, True)
                and not exhausted(d, now, True) and len(running) < d["wip"]
                and sum(v["state"] == "review" for v in cards) < d["reviews"]
                and not any(overlap(c, v) for v in cards if v["state"] in ("running", "review", "review_pending"))
                and all(d["cards"][k]["state"] == "done" for k in c["depends_on"]))

    def ready(self):
        d = self.snapshot()
        cards = d["cards"]
        return sorted((k for k, c in cards.items() if self._available(d, c, self.clock())),
                      key=lambda k: (-sum(k in v["depends_on"] for v in cards.values()), k))

    @contextmanager
    def _edit(self, cid, revision, action, actor="planner", token=None):
        with locked(self.root):
            d = self.snapshot()
            c = d["cards"].get(cid)
            require(c and c["revision"] == revision, "stale revision or missing card")
            now = self.clock()
            if action in ("heartbeat", "receipt", "bind"):
                require(c["state"] == "running" and token and token == c["fencing_token"]
                        and c["lease_until"] > now, "invalid or expired lease")
            yield d, c, now
            self._event(d, c, action, actor)
            cap = exhausted(d, now)
            for v in d["cards"].values():
                # Leave all outstanding leases intact until the terminal receipt.
                # Freezing a live sibling would orphan the job and hide its cost.
                if v["state"] in ("done", "frozen", "running"):
                    continue
                why = cap or exhausted(v, now)
                if why:
                    stop(v, why)
                    self._event(d, v, why, "keeper")
                elif v["state"] == "planned" and all(d["cards"][k]["state"] == "done" for k in v["depends_on"]):
                    v["state"] = "ready"
                    self._event(d, v, "unblocked", "keeper")
            capacity = d["reviews"] - sum(v["state"] == "review" for v in d["cards"].values())
            pending = sorted((v for v in d["cards"].values() if v["state"] == "review_pending"),
                             key=lambda v: (v["updated"], v["id"]))
            for v in pending[:max(0, capacity)]:
                v["state"] = "review"
                self._event(d, v, "review_slot", "keeper")
            self._save(d)

    @staticmethod
    def volunteer(c):
        previous = c["progress_ledger"]
        last = next((x["owner"] for x in reversed(previous) if "owner" in x), None)
        candidates = [a for a, v in c["answers"].items() if v["kind"] == "take"]
        return min(candidates, key=lambda a: (a == last, c["poll"][a]), default=None)

    def publish(self, cid, revision, invitations):
        with self._edit(cid, revision, "publish", "keeper") as (d, c, now):
            require(self._available(d, c, now), "not publishable")
            if c.get("poll"):
                require(c["answers"].keys() == c["poll"].keys(), "pending invitations")
                require(c["state"] in ("ready", "rework") and "awarded_attempt" in c,
                        "already published")
                c.setdefault("previous_polls", []).append(dict(poll=c["poll"], answers=c["answers"]))
                c.pop("awarded_attempt")
            minimum = 1 if c.get("sprint") == "native" and c.get("recipe") == "independent-review" else 2
            require(len(invitations) >= minimum and len(set(invitations.values())) == len(invitations),
                    "need distinct invitations")
            c.update(owner=None, job_id=None, poll=invitations, answers={})
        return c

    def respond(self, cid, revision, agent, jid, answer, tokens, seconds):
        with self._edit(cid, revision, "proposal", agent) as (d, c, now):
            require(c["poll"].get(agent) == jid and agent not in c["answers"], "wrong or repeated vote")
            require(answer["kind"] in ("take", "help", "ask", "pass", "invalid", "unavailable"), "bad response")
            self._charge(d, c, tokens, seconds)
            c["answers"][agent] = dict(answer, job_id=jid, tokens=tokens, seconds=seconds)
            d["notes"].append(dict(card=cid, actor=agent, at=now, kind=answer["kind"], text=answer["text"]))
        return c

    def claim(self, cid, revision, owner, lease_s=1200):
        with self._edit(cid, revision, "claim", label(owner)) as (d, c, now):
            require(self._available(d, c, now), "not ready, capacity, scope or budget")
            require(0 < lease_s <= 172800, "invalid lease")
            if c.get("poll"):
                votes = c["answers"]
                require(votes.keys() == c["poll"].keys() and all(
                    v["kind"] != "invalid" for v in votes.values()), "incomplete proposals")
                require(owner == self.volunteer(c), "no winning commitment")
                require("awarded_attempt" not in c, "renew proposals first")
                c["awarded_attempt"] = c["attempts"] + 1
            breaker = d["breakers"].get(owner, {})
            require(now >= breaker.get("until", 0), "circuit open")
            if breaker.get("count", 0) >= 3 or owner.lower().startswith(("local", "qwen4")):
                require(not any(v["state"] == "running" and (v["owner"] == owner or (
                    owner.lower().startswith(("local", "qwen4")) and v["owner"].lower().startswith(("local", "qwen4"))))
                                for v in d["cards"].values()), "slot busy")
            c.update(state="running", owner=owner, lease_until=now + lease_s, fencing_token=uuid.uuid4().hex,
                     job_id=None, reason=None)
            c["attempts"] += 1
            d["attempts"] += 1
        return c

    def bind(self, cid, revision, token, job_id):
        with self._edit(cid, revision, "bind", "hub", token) as (d, c, now):
            used = any(row.get("job_id") == job_id for v in d["cards"].values()
                       for row in v["progress_ledger"])
            require(not used and not c["job_id"],
                    "job already bound")
            c["job_id"] = label(job_id)
            if c["recipe"] in ("native","independent-review") and self.root.parent.name=="swarm-live" and len(d["cards"])==1:
                for item in (c,d):
                    item["admission_usage"]=dict(created=item["created"],closed=now,seconds=item["seconds"],
                                                 tokens=item["tokens"],attempts=item["attempts"])
            c["progress_ledger"].append(dict(job_id=job_id, at=now, owner=c["owner"]))
        return c

    def heartbeat(self, cid, revision, token, lease_s=1200):
        with self._edit(cid, revision, "heartbeat", "hub", token) as (d, c, now):
            require(0 < lease_s <= 172800, "invalid lease")
            require(not exhausted(d, now) and not exhausted(c, now), "budget exhausted")
            c["lease_until"] = now + lease_s
        return c

    @staticmethod
    def _charge(d, c, tokens, seconds=0):
        require(type(tokens) is int and tokens >= 0, "missing or invalid tokens")
        require(type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0, "invalid seconds")
        for item in (d, c):
            item["tokens"] += tokens
            item["seconds"] += seconds

    def receipt(self, cid, revision, token, data):
        return self._receive(cid, revision, token, data, "receipt")

    def reconcile(self, cid, revision, data):
        """Hub-only reconciliation. ABSENT explicitly certifies no live job or recoverable result."""
        return self._receive(cid, revision, None, data, "reconcile")

    def _receive(self, cid, revision, token, data, action):
        source = label(data.get("id"))
        digest = hashlib.sha256(dump(data).encode()).hexdigest()
        snap = self.snapshot()
        if source in snap["sources"]:
            require(snap["sources"][source] == [cid, digest], "conflicting receipt")
            return snap["cards"][cid]
        with self._edit(cid, revision, action, "hub", token) as (d, c, now):
            require(source not in d["sources"], "receipt already consumed")
            status = data.get("status")
            if action == "reconcile":
                require(c["state"] == "running" and now >= c["lease_until"], "not expired")
                require(status in ("ABSENT", "SUCCEEDED", "FAILED", "NEEDS_INPUT"), "unknown outcome")
                require(c["job_id"] or data.get("dispatch_key") == c["fencing_token"], "unknown dispatch")
            else:
                require(status in ("SUCCEEDED", "FAILED", "NEEDS_INPUT"), "not terminal")
            require(c["job_id"] == data.get("job_id") and (c["job_id"] or action == "reconcile"), "wrong job")
            self._charge(d, c, data.get("tokens"), data.get("seconds", 0))
            entry = {k: data[k] for k in ("id", "job_id", "status", "artifact", "tokens", "seconds",
                                         "branch", "ref", "usage_estimated", "failure_signature", "model") if k in data}
            entry.update(owner=c["owner"], at=now)
            c["artifacts"].append(entry)
            c.update(lease_until=0, fencing_token=None)
            d["sources"][source] = [cid, digest]
            try:
                msg = parse_message(data.get("output"), cid)
            except ValueError:
                msg = {"kind": "invalid", "text": "Invalid SWARM_MSG"}
            if msg:
                d["notes"].append(dict(card=cid, at=now, **msg))
            kind = msg["kind"] if msg else None
            signature = str(data.get("failure_signature") or status)
            limited = bool(re.search(r"429|captcha|rate.limit", signature, re.I))
            breaker = d["breakers"].setdefault(c["owner"], {"count": 0})
            artifact = data.get("artifact")
            if status == "FAILED" or data.get("truncated") or limited or kind == "invalid":
                breaker["count"] += 1
                if limited or breaker["count"] >= 3:
                    breaker.update(until=now + 300, count=3)
                retry(c, "TRUNCATED" if data.get("truncated") else
                      "INVALID_MESSAGE" if kind == "invalid" else signature, "INFRA", now)
            elif status == "ABSENT":
                retry(c, "LEASE_EXPIRED", "INFRA", now)
                if c["state"] == "rework":
                    c["state"] = "ready"
            elif status == "NEEDS_INPUT" or kind in ("ask", "block", "abstain"):
                c.update(state="question", reason=kind or "NEEDS_INPUT")
                if kind == "abstain":
                    c["attempts"] -= 1
                    d["attempts"] -= 1
            elif not isinstance(artifact, str) or not artifact.strip():
                c["false_done"] = True
                retry(c, "NO_ARTIFACT", "FM-3.3", now)
            else:
                breaker.update(count=0, until=0)
                busy = sum(v["state"] == "review" for v in d["cards"].values())
                c.update(state="review" if busy < d["reviews"] else "review_pending", reason=None)
        return c

    def review(self, cid, revision, reviewer, tests, accepted, evidence, signature="", tokens=0, family_ok=True):
        with self._edit(cid, revision, "review", label(reviewer)) as (d, c, now):
            require(c["state"] == "review", "not ready for review")
            author_names = {c["owner"].strip().casefold(), str(c["artifacts"][-1].get("model") or "").strip().casefold()}
            require(reviewer.strip().casefold() not in author_names
                    and family_ok is True, "independent review required")
            require(type(tests) is bool and type(accepted) is bool, "expected verdicts")
            self._charge(d, c, tokens)
            c["progress_ledger"].append(dict(reviewer=reviewer, tests=tests, accepted=accepted,
                                             evidence=label(evidence, 2000), tokens=tokens, at=now))
            if exhausted(d, now) or exhausted(c, now):
                stop(c, exhausted(d, now) or exhausted(c, now))
            elif tests and accepted:
                c["state"] = "acceptance"
                self._event(d, c, "checks_passed", reviewer)
                c.update(state="done", reason=None)
            else:
                c["false_done"] = True
                retry(c, signature or evidence, "FM-3.2", now)
        return c

    def answer(self, cid, revision, text):
        with self._edit(cid, revision, "answer") as (d, c, now):
            require(c["state"] == "question", "no question")
            d["notes"].append(dict(card=cid, at=now, kind="answer", text=label(text)))
            c.update(state="ready", reason=None)
            if exhausted(c, now, True):
                stop(c, exhausted(c, now, True))
        return c

    def freeze(self, cid, revision, reason):
        with self._edit(cid, revision, "freeze") as (d, c, now):
            require(c["state"] not in ("done", "frozen"), "terminal")
            require(c["state"] != "running", "reconcile or cancel the hub job first")
            stop(c, label(reason))
        return c

    def thaw(self, cid, revision, budget=None):
        with self._edit(cid, revision, "thaw") as (d, c, now):
            require(c["state"] == "frozen", "not frozen")
            if budget is not None:
                c["budget"] = limits(budget, True)
            require(not exhausted(c, now, True) and not exhausted(d, now, True), "budget exhausted")
            c["progress_ledger"].append(dict(at=now, thaw=c["reason"], previous_loop=c.pop("loop", None)))
            c.update(state="ready", reason=None, failure_signature=None)
        return c

    def tick(self):
        """Run on scheduler wake; report expired leases, never dispatch on silence."""
        with locked(self.root):
            d, now = self.snapshot(), self.clock()
            rev = d["revision"]
            expired = []
            for c in d["cards"].values():
                if c["state"] == "running":
                    if now >= c["lease_until"]:
                        expired.append(c["id"])
                    continue
                if c["state"] not in ("done", "frozen", "review", "review_pending"):
                    reason = exhausted(d, now, True) or exhausted(c, now, True)
                    if reason:
                        stop(c, reason)
                        self._event(d, c, reason, "keeper")
            if rev != d["revision"]:
                self._save(d)
            return {"expired": expired, "revision": d["revision"], "stalled": now - d["updated"] >= 600 and
                    any(c["state"] not in ("done", "frozen") for c in d["cards"].values())}
