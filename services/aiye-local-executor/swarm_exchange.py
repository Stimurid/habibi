"""Pull work by public brief. An offer conveys no adapter arguments or permissions."""
import hashlib
import re
import secrets
import time
import uuid

import swarm_sessions as sessions
from swarm_board import Board, ident, require, label, locked

ROUTES={n for n,(family,key,start) in sessions.ROUTES.items()
        if start and family not in ("order","plan") and n!="executor_submit"}


def board(root,sid):
    require(re.fullmatch("sw-[0-9a-f]{16}",sid),"bad card")
    return Board(root/"swarm-exchange"/sid)


def public(b):
    d=b.snapshot()
    c=d["cards"]["work"]
    if c["state"]=="ready" and time.time()>=c["created"]+300:
        try:
            b.freeze("work",c["revision"],"offer expired")
        except ValueError:
            pass
        d=b.snapshot()
        c=d["cards"]["work"]
    if c["state"]=="running" and not c["job_id"] and time.time()>=c["lease_until"]:
        try:
            b.reconcile("work",c["revision"],dict(status="ABSENT",job_id=None,dispatch_key=c["fencing_token"],
                        id=b.root.name+"-expired",tokens=0,seconds=0))
        except ValueError:
            pass
        d=b.snapshot()
        c=d["cards"]["work"]
    return dict(swarm_id=b.root.name,route=c["recipe"],brief=c["title"],acceptance=c["acceptance"],
                dispatched=bool(c["job_id"]),lease_until=c["lease_until"],
                state=c["state"],owner=c["owner"],revision=c["revision"],readers=list(c["poll"]),
                votes={a:v["kind"] for a,v in c["answers"].items()},notes=d["notes"][-8:],
                expires=c["created"]+300,events=[x["action"] for x in d["events"]])


def exchange(root,action="list",route="",brief="",readers=None,actor="",card="",decision="",reason="",
             acceptance="",parent="",project="",key=""):
    require(sessions.kb.enabled(root) and (root/"swarm-live.enabled").exists(),"swarm disabled")
    if action=="publish":
        require(route in ROUTES,"expected external launch")
        readers=[ident(a) for a in (readers or [])]
        require(2<=len(readers)<=8 and len(set(a.casefold() for a in readers))==len(readers),"2-8 distinct readers")
        label(brief)
        label(acceptance)
        require(not parent or sessions.SAFE.fullmatch(parent),"invalid parent")
        sid="sw-"+uuid.uuid4().hex[:16]
        b=board(root,sid)
        limits=dict(max_tokens=16000,max_seconds=86400,max_rounds=1)
        b.init("External work "+sid,"Use the named adapter within existing authority.",limits)
        c=b.add(dict(id="work",title=brief,acceptance=acceptance,scope=[sid],recipe=route,
                     sprint="external",size="S",budget=limits))
        b.publish("work",c["revision"],{a:"offer-"+uuid.uuid4().hex[:12] for a in readers})
        with sessions.kb.db(root) as conn:
            sessions.schema(conn)
            parent=sessions.lookup(conn,parent)
            require(not parent or sessions.SAFE.fullmatch(parent),"invalid parent")
            sessions.record(conn,dict(id=sid,parent=parent,route=route,project=project[:96],
                            state="published",refs=[],events=[[time.time(),route,"published"]]))
        return dict(ok=True,**public(b))
    if action=="list":
        ident(actor)
        with sessions.kb.db(root) as conn:
            sessions.schema(conn)
            rows=conn.execute("SELECT id FROM sessions WHERE updated>? AND json_extract(body,'$.state')='published' ORDER BY updated DESC",
                              (time.time()-301,)).fetchall()
        offers=[]
        for (sid,) in rows:
            b=board(root,sid)
            if b.path.exists():
                p=public(b)
                if actor in p["readers"] and actor not in p["votes"] and p["state"]=="ready" and p["expires"]>time.time():
                    offers.append(p)
        return dict(ok=True,offers=offers)
    b=board(root,card)
    require(b.path.is_file(),"unknown offer")
    with locked(b.root/"exchange"):
        c=b.snapshot()["cards"]["work"]
        if action=="inspect":
            return dict(ok=True,**public(b))
        if action=="review":
            require(decision in ("accept","reject") and actor.strip(),"review decision required")
            b.review("work",c["revision"],actor,decision=="accept",decision=="accept",reason)
            return dict(ok=True,**public(b))
        require(action=="respond" and actor in c["poll"] and decision in ("take","pass","help","ask"),"bad response")
        require(c["state"]=="ready" and time.time()<c["created"]+300,"closed or expired")
        if decision=="take":
            require(24<=len(key)<=128,"supply a private per-offer nonce for later launch")
        answer=dict(kind=decision,text=label(reason),proof=hashlib.sha256(key.encode()).hexdigest())
        c=b.respond("work",c["revision"],actor,c["poll"][actor],answer,0,0)
        if c["answers"].keys()==c["poll"].keys():
            winner=b.volunteer(c)
            if winner:
                b.claim("work",c["revision"],winner,600)
            else:
                b.freeze("work",c["revision"],"no volunteer")
        return dict(ok=True,**public(b))


def consume(root,name,claim):
    require(sessions.kb.enabled(root) and (root/"swarm-live.enabled").exists(),"swarm disabled")
    sid=claim["card"]
    b=board(root,sid)
    with locked(b.root/"exchange"):
        c=b.snapshot()["cards"]["work"]
        require(c["state"]=="running" and c["recipe"]==name and c["owner"]==claim["actor"],"not awarded")
        require(secrets.compare_digest(c["answers"][c["owner"]]["proof"],
                                       hashlib.sha256(claim["key"].encode()).hexdigest()),"wrong commitment")
        require(not c["job_id"],"already dispatched; inspect session before any retry")
        b.bind("work",c["revision"],c["fencing_token"],sid)
        return sid


def observe(root,item):
    sid=item["id"]
    if not re.fullmatch("sw-[0-9a-f]{16}",sid):
        return
    b=board(root,sid)
    if not b.path.exists():
        return
    c=b.snapshot()["cards"]["work"]
    state=item["state"].upper()
    if c["state"]=="running" and c["job_id"]==sid:
        ok=state in {"DONE","SUCCEEDED","COMPLETED","FINISHED"} and bool(item["refs"])
        if (item["route"] == "executor_web_order_create" and state == "DRAFT"
                and any(ref.startswith("web:") for ref in item["refs"])):
            # The adapter creates a draft. Review its content separately from delivery.
            ok = True
        if ok or state in {"FAILED","REFUSED","CANCELLED","EXPIRED","TIMED_OUT","TIMEOUT","INTERRUPTED"}:
            receipt=dict(id=sid,job_id=sid,status="SUCCEEDED" if ok else "FAILED",artifact=" ".join(item["refs"]),
                         output="",tokens=0,usage_estimated=True,seconds=0,ref=sid,failure_signature=state)
            if b.clock()>=c["lease_until"]:
                b.reconcile("work",c["revision"],receipt)
            else:
                b.receipt("work",c["revision"],c["fencing_token"],receipt)
    item["participation"]=public(b)
    if item["state"]=="published":
        item["state"]=item["participation"]["state"]
