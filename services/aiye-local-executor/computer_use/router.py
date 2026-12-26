"""Select a route from structured targets. Never replay a dispatched write."""
import hashlib
import json


def automatic(args, dispatch, order, job, swarm):
    q = dict(args)
    intent = q.pop("action", "inspect")
    history = []

    def result(route, data):
        history.append(route)
        return dict(data, computer_route=route, route_history=list(history))

    def use(route, payload=None):
        return result(route, dispatch(route, q if payload is None else payload))

    def refuse(reason):
        return result("blocked", dict(ok=False, error=reason))

    if q.get("delivery_id"):
        return use("tab_result")
    if intent=="status" and not any(q.get(k) for k in ("order_id","job_id","swarm_id","method","address")):
        return refuse("missing status target")
    if intent in ("status", "inspect"):
        if q.get("order_id"):
            status = result("api.order", order(q["order_id"]))
            if status.get("ok") or not q.get("job_id"):
                return status
        if q.get("job_id"):
            return result("api.job", job(q["job_id"]))
        if q.get("swarm_id"):
            return result("api.swarm", swarm(q["swarm_id"]))
        if q.get("method"):
            return use("api")
    if q.get("address"):
        if q.get("selector") and intent!="status":
            action = {"inspect":"read","set":"fill","invoke":"click"}.get(intent,intent)
            return use("tab_css", dict(q,action=action))
        if intent in ("inspect","read","status"):
            return use("tab_status" if intent=="status" else "tab_dom")
        return refuse("selector required")
    if q.get("url"):
        if "steps" not in q and q.get("selector"):
            step = {k:q[k] for k in ("selector","value","appears") if k in q}
            step["op"] = {"inspect":"read","set":"fill","invoke":"click"}.get(intent,intent)
            q["steps"] = [step]
        if intent not in ("inspect","read") and not q.get("steps"):
            return refuse("explicit browser steps required")
        return use("dom")
    if q.get("command") and intent=="exec":
        return use("host_exec")
    if q.get("exe") and intent=="start":
        return use("isolated_start")
    if not q.get("hwnd"):
        if q.get("session") and q.get("pid") and intent=="inspect":
            return use("visual_windows")
        if q.get("app") and intent=="inspect":
            return use("windows")
        return refuse("missing target")
    if not q.get("pid"):
        return refuse("pid required")
    if intent in ("bounds","place"):
        return use(intent)
    if q.get("session") and not q.get("app") and intent=="inspect":
        return use("visual")
    if intent in ("invoke","click") and q.get("session") and q.get("frame") and not q.get("key"):
        return use("visual_click")
    if intent in ("inspect","read") or not q.get("key"):
        if not q.get("app"):
            return refuse("app required for UIA")
        tree = use("inspect")
        if tree.get("focus_event")=="target_activated":
            return tree
        rows = tree.get("elements", [])
        if intent in ("inspect","read") and len(rows)>1:
            return tree
        if intent not in ("inspect","read") and q.get("automation_id"):
            matches = [r for r in rows if r["id"]==q["automation_id"]]
            if len(matches)==1 and tree.get("ok"):
                q["key"] = matches[0]["key"]
            elif len(matches)>1:
                return refuse("ambiguous automation_id")
        if not q.get("key"):
            if q.get("session") and (len(rows)<=1 or q.get("automation_id")):
                frame = use("visual")
                if intent not in ("inspect","read"):
                    frame.update(ok=False, action_pending=True, reason="select point on current frame")
                return frame
            return tree if intent in ("inspect","read") else refuse("control key required")
    if intent in ("set","toggle","scroll","range","expand","invoke","click"):
        return use("invoke" if intent=="click" else intent)
    return refuse("unknown action")


def index(sid, response):
    delivery = response.get("delivery_id")
    if delivery and response.get("status")=="PENDING":
        return "pending", "cu_delivery:"+delivery
    digest = hashlib.sha256(json.dumps(response,sort_keys=True,default=str).encode()).hexdigest()
    state = "finished" if response.get("ok") is True else "check_result"
    if response.get("action_pending") or response.get("outcome")=="unknown" or response.get("running") is True:
        state = "check_result"
    if response.get("exit") not in (None,0) or response.get("status") in ("RUNNING","PENDING","FAILED"):
        state = "check_result"
    return state, "receipt:"+sid+":"+digest
