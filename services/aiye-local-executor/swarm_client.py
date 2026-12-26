"""Pull one task from a permitted batch. Arguments come only from local recipes."""
import json
import secrets
import subprocess
import sys
import time
from pathlib import Path


def facade(tool, /, **arguments):
    request = dict(op="call", tool=tool, arguments=arguments, chat_label="swarm-client")
    output = subprocess.run([sys.executable, str(Path(__file__).with_name("remote_dispatch.py"))],
                            input=json.dumps(request), capture_output=True, text=True, check=True)
    response = json.loads(output.stdout)
    if not response["ok"]:
        raise RuntimeError(response.get("error", "inspect before retry"))
    return response["result"]


def run(actor, recipes, cards, call=facade, *, listen_seconds=0):
    """One slot per invocation. Never retry a launch."""
    def board(action, **args):
        result = call("executor_swarm_exchange", action=action, **args)
        if not result.get("ok"):
            raise RuntimeError(result.get("error", "exchange failed"))
        return result

    if not isinstance(cards, list) or not isinstance(recipes, list):
        raise ValueError("cards and recipes must be lists")
    for recipe in recipes:
        if (not isinstance(recipe, dict) or not isinstance(recipe.get("arguments"), dict)
                or not all(isinstance(recipe.get(k), str) and recipe[k].strip()
                           for k in ("route", "brief", "acceptance"))):
            raise ValueError("invalid local recipe")
    if not isinstance(listen_seconds, int) or not 0 <= listen_seconds <= 3600:
        raise ValueError("invalid listen_seconds")
    if listen_seconds and cards:
        raise ValueError("choose a batch or a listening window")
    def matches(r, p):
        return all(r[k] == p[k] for k in ("route", "brief", "acceptance"))

    until = time.monotonic() + listen_seconds
    while True:
        offers = board("list", actor=actor)["offers"]
        if not listen_seconds:
            break
        # Future invitations require a locally authorized recipe, including
        # explicit pass-only recipes for tasks this client cannot perform.
        offers = [p for p in offers if any(matches(r, p) for r in recipes)]
        if offers or time.monotonic() >= until:
            cards = [p["swarm_id"] for p in offers]
            break
        time.sleep(min(10, max(0, until - time.monotonic())))
    deadline = time.monotonic() + 302
    votes = {}
    selected = None
    for offer in sorted(offers, key=lambda p: p["expires"]):
        sid = offer["swarm_id"]
        if sid not in cards:
            continue
        recipe = next((r for r in recipes if matches(r, offer)
                       and not r.get("pass_only")), None)
        claim = dict(actor=actor, card=sid)
        if selected or recipe is None:
            decision = "pass"
            reason = "slot reserved" if selected else "no matching local recipe"
        else:
            decision = "take"
            reason = "local recipe available and slot free"
            claim["key"] = secrets.token_hex(16)
            selected = claim, recipe
        board("respond", decision=decision, reason=reason, **claim)
        votes[sid] = decision
    report = dict(actor=actor, votes=votes, launched=False)
    if not selected:
        return report
    claim, recipe = selected
    while True:
        p = board("inspect", card=claim["card"])
        if p["state"] != "ready" or time.monotonic() >= deadline:
            break
        time.sleep(3)
    report.update(state=p["state"], owner=p["owner"])
    if p["state"] == "running" and p["owner"] == actor and not p["dispatched"]:
        result = call(recipe["route"], swarm_claim=claim, **recipe["arguments"])
        report.update(launched=True, result=result)
        # A short host command can end before the first asynchronous receipt.
        if (recipe["route"] == "executor_host_exec" and isinstance(result, dict)
                and result.get("call_id") and type(result.get("exit")) is int):
            call("executor_host_exec_recent", call_id=result["call_id"])
            report["state"] = board("inspect", card=claim["card"])["state"]
    return report


if __name__ == "__main__":
    config = json.load(sys.stdin)
    report = run(config["actor"], config["recipes"], config.get("cards", []),
                 listen_seconds=config.get("listen_seconds", 0))
    print(json.dumps(report, ensure_ascii=True))
    result = report.get("result")
    if isinstance(result, dict) and (result.get("ok") is False or result.get("exit")):
        sys.exit(1)
