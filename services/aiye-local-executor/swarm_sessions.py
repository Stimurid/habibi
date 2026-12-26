"""Private cross-runtime index. A receipt is evidence, never permission to replay a call."""
import hashlib
import json
import re
import time
import uuid

import hub_kanban as kb

# family, native identifier, commands that start work and commands observing existing work
FAMILIES = [
    ("computer","computer_receipt","computer_use",""),
    ("hub","job_id","submit transcribe","status report cancel"),
    ("order","order_id","order","order_status order_deliver"),
    ("plan","plan_id","plan","plan_status plan_accept"),
    ("projectd","op_id","projectd_runtime_run","projectd_runtime_result"),
    ("web","order_id","web_order_create","web_order_get web_order_ready web_order_ingest web_order_verify web_order_submit web_order_progress"),
    ("delivery","delivery_id","web_order_send chat_send antigravity_send","web_order_send_status uzda_result"),
    ("conversation","address_hash","","chat_read"),
    ("uzda","session_id","uzda_start","uzda_status uzda_stop"),
    ("audio","job_id","transcribe_submit","transcribe_start transcribe_text transcribe_status"),
    ("stream","session_id","stream_start","stream_read stream_stop"),
    ("download","download_id","download_start","download_status"),
    ("process","proc_id","proc_start","proc_read proc_stop"),
    ("host","call_id","host_exec host_run","host_exec_recent"),
    ("procedure","run_id","procedure mcp_call",""),
    ("ci","runner_id","ci_runner_ensure","ci_runner_status ci_runner_stop"),
]
ROUTES = {"executor_"+op:(family,key,op in starts.split())
          for family,key,starts,reads in FAMILIES for op in (starts+" "+reads).split()}
SAFE = re.compile(r"[A-Za-z0-9_.:-]{1,150}")


def schema(c):
    c.execute("CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, parent TEXT, updated REAL, body TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS by_parent ON sessions(parent)")
    c.execute("CREATE TABLE IF NOT EXISTS addresses(addr TEXT PRIMARY KEY, id TEXT)")


def lookup(c, address):
    row = c.execute("SELECT id FROM addresses WHERE addr=?", (address,)).fetchone()
    return row[0] if row else address


def record(c, item):
    c.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)",
              (item["id"],item["parent"],time.time(),json.dumps(item)))


def begin(root, name, args, parent="", project=""):
    if name not in ROUTES or not kb.enabled(root):
        return
    family,key,start = ROUTES[name]
    if not start or (family in ("host","procedure","process","ci") and not parent):
        return
    with kb.db(root) as c:
        schema(c)
        if name == "executor_web_order_send" and not parent:
            parent = "web:"+str(args.get("order_id",""))
        parent = lookup(c,parent)
        if parent and not SAFE.fullmatch(parent):
            raise ValueError("invalid swarm_parent")
        sid = "sw-"+uuid.uuid4().hex[:16]
        record(c,dict(id=sid,parent=parent,route=name,project=project[:96],state="opening",refs=[],events=[]))
        return sid


def finish(root, name, args, res, sid=None):
    if name not in ROUTES or not isinstance(res,dict) or not kb.enabled(root):
        return
    family,key,start = ROUTES[name]
    if start and not sid:
        return
    data = dict(res)
    if name == "executor_host_exec_recent":
        wanted = args.get("call_id")
        match = next((r for r in (res.get("calls") or []) if isinstance(r, dict)
                      and wanted and r.get("call_id") == wanted), None)
        if match is None:
            return
        data = dict(match)
    for field in ("result","status","order","session","job","receipt"):
        sub = res.get(field)
        if isinstance(sub,dict):
            for k in (key,"state","status","verdict","job_id","tokens","exit_code","exit","terminal"):
                if k in sub and (k not in data or isinstance(data[k],dict) and k=="status"):
                    data[k] = sub[k]
    native = data.get(key) or args.get(key)
    if family == "uzda" and isinstance(res.get("session"), dict):
        session = res["session"]
        native = session.get("id") or native
        data["state"] = session.get("state")
        if data["state"] == "DONE" and not session.get("turnsUsed"):
            data["state"] = "check_result"
    if family=="delivery":
        native = native or data.get("op_key") or args.get("op_key")
    if family=="conversation":
        target = next((args[k] for k in ("address","conversation","chat","link","url","chat_id") if args.get(k)),None)
        if target:
            native=hashlib.sha256(str(target).encode()).hexdigest()[:20]
    refs = []
    if family=="computer":
        from computer_use.router import index
        computer_state, ref = index(sid,res)
        refs.append(ref)
    # Synchronous tools have no durable native id. Scope the output digest to this
    # launch so identical responses never collapse into another session.
    direct = {"executor_host_run": "output", "executor_mcp_call": "result"}.get(name)
    if direct and sid and not native and direct in res:
        payload = json.dumps(res[direct], sort_keys=True, default=str).encode()
        refs.append("receipt:" + sid + ":" + hashlib.sha256(payload).hexdigest())
    if native and SAFE.fullmatch(str(native)):
        refs.append(family+":"+str(native))
    for field,prefix in (("job_id","hub"),("planner_job","hub"),("plan_id","plan"),("proc_id","process")):
        value = data.get(field)
        if value and SAFE.fullmatch(str(value)) and not (family=="audio" and field=="job_id"):
            refs.append(prefix+":"+str(value))
    for obj in (res.get("jobs"),res.get("steps")):
        if isinstance(obj,dict):
            for val in obj.values():
                jid = val.get("job_id") if isinstance(val,dict) else val
                if isinstance(jid,str) and kb.JID.fullmatch(jid):
                    refs.append("hub:"+jid)
    if name in ("executor_ci_runner_ensure", "executor_ci_runner_status") and res.get("repo") == args.get("repo") and args.get("repo"):
        refs.append("ci:" + hashlib.sha256(args["repo"].encode()).hexdigest())
    refs = list(dict.fromkeys(refs))
    if not sid and not refs:
        return
    state = data.get("verdict") or data.get("state") or data.get("status")
    if not isinstance(state,str) or not SAFE.fullmatch(state):
        state = "observed" if not start else "submitted"
    if state.upper() in ("FAILED","EXPIRED","CANCELLED","TIMEOUT","TIMED_OUT","INTERRUPTED"):
        state=state.upper()
    elif data.get("ok") is False or data.get("sent") is False:
        state = "refused" if not refs else "check_result"
    elif data.get("sent") is True:
        state = "sent"
    if name == "executor_ci_runner_status" and res.get("repo") == args.get("repo") and args.get("repo"):
        if (res.get("github") or {}).get("status") == "online" and (res.get("mint") or {}).get("active") == "active":
            state = "finished"
    if name == "executor_antigravity_send" and sid and data.get("sent") is True and data.get("response") and data.get("running") is False:
        refs.append("receipt:" + sid + ":" + hashlib.sha256(str(data["response"]).encode()).hexdigest())
        state = "finished"
    if family == "delivery" and name != "executor_antigravity_send" and data.get("sent") is True:
        if data.get("stage") in ("SENT_CONFIRMED", "ANSWERED") and native:
            state = "finished"
    if family == "download" and state == "COMPLETE":
        state = "finished" if (data.get("actual_sha256") and data["actual_sha256"] == data.get("sha256")
                               and data.get("expected_size") and data.get("downloaded_bytes") == data["expected_size"]) else "check_result"
    if family == "stream" and state == "done" and data.get("total_segments") == 0:
        state = "failed"
    if name == "executor_ci_runner_ensure" and state == "ready" and data.get("github_status") == "online":
        state = "finished"
    if family == "host" and state.upper() == "DONE" and type(data.get("exit")) is not int:
        state = "check_result"
    if (data.get("terminal") or (family=="process" and data.get("running") is False)
            or (family=="host" and start and data.get("terminal") is not False
                and state.upper() not in {"RUNNING", "UNCERTAIN"})) and type(data.get("exit")) is int:
        state = "finished" if data["exit"]==0 else "failed"
    if direct and not native:
        value = res.get(direct)
        if res.get("ok") is False or (isinstance(value, dict) and value.get("ok") is False):
            state = "failed"
        elif direct == "result" and res.get("ok") is True and state == "submitted" and refs:
            state = "finished" if value not in (None, "", [], {}) else "check_result"
        elif direct == "output" and state == "finished" and not str(value or "").strip():
            state = "check_result"
    if family=="computer":
        state = computer_state
        # Keep our own native receipt, never claim a job being observed.
        refs = refs[:1] + [r for r in refs[1:] if r.startswith("computer:")]
    with kb.db(root) as c:
        schema(c)
        c.execute("BEGIN IMMEDIATE")
        if not sid:
            sid = lookup(c,refs[0])
        # A fast status read can register the browser session before start returns.
        # Resolve only an unambiguous real launch, never transfer between two launches.
        if family=="uzda" and refs and refs[0].startswith("uzda:"):
            addr=refs[0]
            mapped=lookup(c,addr)
            if mapped!=addr:
                prior=c.execute("SELECT body FROM sessions WHERE id=?",(mapped,)).fetchone()
                if prior and json.loads(prior[0])["route"]=="executor_uzda_status":
                    launches=[i for i,body in c.execute("SELECT id,body FROM sessions WHERE body LIKE ?",('%'+addr+'%',))
                              if json.loads(body)["route"]=="executor_uzda_start" and addr in json.loads(body)["refs"]]
                    if start and name=="executor_uzda_start" and sid not in launches:
                        launches.append(sid)
                    if len(launches)==1:
                        sid=launches[0]
                        c.execute("UPDATE addresses SET id=? WHERE addr=? AND id=?",(sid,addr,mapped))
        row = c.execute("SELECT body FROM sessions WHERE id=?",(sid,)).fetchone()
        if not row:
            if family in ("process","host","ci","procedure"):
                return
            sid = "sw-"+uuid.uuid4().hex[:16]
            item = dict(id=sid,parent="",route=name,project="",state="observed",refs=[],events=[])
        else:
            item = json.loads(row[0])
        for addr in refs:
            c.execute("INSERT OR IGNORE INTO addresses VALUES(?,?)",(addr,sid))
            if addr not in item["refs"]:
                item["refs"].append(addr)
        if family=="delivery" and start:
            target = next((args[k] for k in ("address","conversation","chat","link","url","chat_id") if args.get(k)),None)
            if target:
                item["target_hash"] = hashlib.sha256(str(target).encode()).hexdigest()[:20]
                c.execute("INSERT OR REPLACE INTO addresses VALUES(?,?)",("conversation:"+item["target_hash"],sid))
        if family=="conversation" and item["route"]!=name:
            state=item["state"]
        if family=="computer":
            item["computer_route"] = res.get("computer_route",args.get("op","auto"))
            delivery = (args.get("args") or {}).get("delivery_id")
            if delivery and res.get("status") in ("DONE","FAILED","EXPIRED"):
                prior=lookup(c,"cu_delivery:"+str(delivery))
                previous=c.execute("SELECT body FROM sessions WHERE id=?",(prior,)).fetchone()
                if previous and prior!=sid:
                    parent_item=json.loads(previous[0])
                    if parent_item["state"]=="pending":
                        parent_item["state"]=state
                        parent_item["refs"].append(refs[0])
                        parent_item["events"].append([time.time(),name,state])
                        record(c,parent_item)
        mark = [name,state]
        if not item["events"] or item["events"][-1][1:] != mark:
            item["events"] = (item["events"]+[[time.time(),*mark]])[-40:]
        item["state"] = state
        record(c,item)
    # Index first. A broken participation projection must not roll back an adapter receipt.
    import swarm_exchange
    swarm_exchange.observe(root,item)
    return sid


def view(root, address="", limit=20):
    with kb.db(root) as c:
        schema(c)
        if address:
            sid = lookup(c,address)
            rows = c.execute("WITH RECURSIVE tree(id) AS (SELECT id FROM sessions WHERE id=? UNION SELECT s.id FROM sessions s JOIN tree t ON s.parent=t.id) SELECT body FROM sessions JOIN tree USING(id) LIMIT 501",(sid,)).fetchall()
        else:
            rows = c.execute("SELECT body FROM sessions ORDER BY updated DESC LIMIT ?",(max(1,min(limit,100)),)).fetchall()
        items = [json.loads(r[0]) for r in rows[:500]]
        ids = {a[4:] for x in items for a in x["refs"] if a.startswith("hub:") and kb.JID.fullmatch(a[4:])}
        import swarm_native
        jobs, participation = {}, {}
        for jid in list(ids):
            p = swarm_native.summary(root,jid)
            if p:
                participation[jid] = p
                ids.update(j for j in p["invitations"].values() if kb.JID.fullmatch(j))
        for jid in ids:
            row = c.execute("SELECT body FROM cards WHERE id=?",(jid,)).fetchone()
            if row:
                jobs[jid] = json.loads(row[0])
        for jid,card in jobs.items():
            if jid in participation:
                card["participation"]=participation[jid]
            if card.get("state")=="CANCELLED" and card.get("tokens") is None:
                status=root/"jobs"/jid/"status.json"
                if status.is_file():
                    st=json.loads(status.read_text(encoding="utf8"))
                    if st.get("reason")=="cancelled in queue" and not st.get("started_at"):
                        card.update(tokens=0,usage_basis="never_started")
        import swarm_exchange
        for item in items:
            if len(item["refs"])==1 and item["refs"][0].startswith("hub:"):
                jid=item["refs"][0][4:]
                if jid in jobs:
                    item["state"]=jobs[jid]["state"]
                elif jid in participation:
                    item["state"]="published"
                    terminal=root/"swarm-live"/jid/"decision.json"
                    if terminal.exists():
                        item["state"]=json.loads(terminal.read_text(encoding="utf8"))["state"]
            swarm_exchange.observe(root,item)
        return dict(ok=True, sessions=items, jobs=jobs, participation=participation, truncated=len(rows)>500,
                    known_job_tokens=sum(j.get("tokens") or 0 for j in jobs.values()),
                    missing_jobs=sorted(ids-jobs.keys()),
                    unknown_job_usage=sum(j.get("tokens") is None for j in jobs.values())+len(ids-jobs.keys()))
