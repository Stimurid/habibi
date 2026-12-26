"""Admission of unassigned work. Native jobs retain the original jx and all execution gates."""
import time
import os
import uuid
import hashlib
from swarm_board import Board, require
import swarm_pull


def available(hub, root):
    disabled = set(hub.not_ready_providers(root)) | set(hub.block.agents(root)) | set(hub.reachability.unreachable(root))
    return [a for a in hub.PROVIDERS if a not in disabled and
            hub.budget.assess(hub.budget_key_of(a,"")).state != hub.budget.EXHAUSTED]


def prepare(root, raw, spec, hub):
    chain = bool(raw.get("order_id") or raw.get("mode") == "code")
    if chain:
        if (raw.get("sensitive") or spec.get("kind") in ("organ","indago-hunt") or raw.get("agent","auto") != "auto" or spec.get("sensitive") or spec.get("agent_locked")
                or spec.get("in_place") or spec.get("host") not in ("local",None)
                or spec.get("mode") not in ("audit","code")
                or (spec.get("routing") or {}).get("decision") == "PINNED"
                or any(raw.get(k) for k in ("model","owner_approved","extra_high","new_repo","experiment",
                    "retry_of","fix_for","not_before","actor_mount","branch_exception_id","defer_ok","prefer_queue"))):
            return
    # Standalone text audits retain their narrower contract.
    if not chain and (raw.get("agent","auto") != "auto" or raw.get("not_before") or raw.get("new_repo")
            or raw.get("order_id") or raw.get("plan_id") or raw.get("max_total")
            or raw.get("allow_edits") or raw.get("run_tests") or spec.get("agent_locked") or spec.get("sensitive")
            or spec.get("host") not in ("local",None) or spec.get("mode") != "audit"
            or spec.get("kind") not in ("reasoning","classification","extraction","unknown","structured")
            or spec.get("role") in ("review","fix","implement")
            or (spec.get("routing") or {}).get("decision") == "PINNED"
            or any(raw.get(k) for k in ("model","model_tier","extra_high","after","also_after","repo","new_repo",
                       "tools","allow_commands","owner_approved","actor_mount","allow_edits","experiment",
                       "retry_of","drive_tools","defer_ok","prefer_queue","project_target","decision_id"))):
        return
    routes = (spec.get("routing") or {}).get("candidates",[])
    pool = raw.get("swarm_pool") or [x["agent"] for x in routes]
    if chain and not raw.get("swarm_pool"):
        if spec.get("role")=="review":
            pool=[spec["agent"],*pool,"codex","codex2","claude","cursor"]
        elif spec.get("kind") in ("reasoning","classification","extraction","structured","code","unknown"):
            pool=[*pool,"mai","tyumgu"]
    if not pool:
        return
    ready = available(hub,root)
    options = list(dict.fromkeys(a for a in pool if a in ready and a not in (spec.get("avoid") or []) and a not in (raw.get("avoid") or [])))
    if raw.get("swarm_pool"):
        require(isinstance(pool,list) and 2<=len(set(pool))<=4 and all(a in hub.PROVIDERS for a in pool),"invalid pool")
    else:
        options = [a for a in options if a not in (*hub.WEB_CHAT_AGENTS,"local")]
        load=hub.agent_load(root,hub.slot_config(root))
        def rank(agent):
            stats=load.get(agent,{})
            full=stats.get("running",0)+stats.get("queued",0)>=stats.get("cap",1)
            return (agent not in hub.FREE_ANSWER_AGENTS,full,agent!=spec["agent"])
        options.sort(key=rank)
    # Check the exact invitation tier AND the execution contract. A provider may be up
    # while a named model, owner pin, or a particular job type is blocked.
    selected=[]
    for agent in options:
        invite=dict(agent=agent,agent_locked=True,mode="audit",kind="reasoning",
                    prompt="Offer an approach for the task",max_seconds=120,max_turns=1,
                    ticket=spec.get("ticket") or swarm_pull.TICKET)
        if agent in hub.FREE_ANSWER_AGENTS:
            invite["direct"]=True
        else:
            invite["model_tier"]="cheap"
        try:
            checks=[hub.validate(invite,root),hub.validate(dict(raw,agent=agent,agent_locked=True),root)]
        except ValueError:
            continue
        if all(x.get("agent")==agent and not hub.is_model_blocked(root,agent,x.get("model") or "")
               and hub.budget.assess(hub.budget_key_of(agent,x.get("model") or "")).state != hub.budget.EXHAUSTED
               for x in checks):
            selected.append(agent)
        if len(selected)>=(4 if raw.get("swarm_pool") else 2):
            break
    options=selected
    reserve_review = (len(options)==1 and raw.get("role")=="review" and raw.get("after")
                      and raw.get("swarm_pool") and raw.get("avoid")
                      and options[0] not in raw["avoid"])
    if len(options)<2 and not reserve_review:
        return
    # The only shared material is a caller-supplied public brief or task metadata.
    brief = raw.get("swarm_brief") or ("Task type: %s. Role: %s. Input length: %d characters. "
               "Offer an approach for this type of work." % (spec["kind"],spec.get("role"),len(raw["prompt"])))
    if chain:
        meta="Mode %s, role %s, up to %ss. %s" % (spec["mode"],spec.get("role"),spec["max_seconds"],
            "Isolated worktree on award." if spec["mode"]=="code" else "Read only.")
        brief=meta+" "+brief
    return dict(pool=options[:min(4,len(pool)) if raw.get("swarm_pool") else 2],
                brief=brief[:490],created=time.time(),phase="published",
                original={k:v for k,v in raw.items() if k not in ("prompt","swarm_pool","swarm_brief")})


def board_for(root,jid):
    return Board(root/"swarm-live"/jid)


def summary(root,jid):
    b = board_for(root,jid)
    if not b.path.exists():
        return None
    d = b.snapshot()
    c = d["cards"].get("work",{})
    return dict(state=c.get("state"), owner=c.get("owner"), revision=d["revision"],
                invitations=c.get("poll",{}), decisions={a:x["kind"] for a,x in c.get("answers",{}).items()},
                events=[e["action"] for e in d["events"]], tokens=d["tokens"],
                unknown_readers=[a for a,x in c.get("answers",{}).items() if x.get("estimated")],
                reserved_tokens=sum(x.get("reserved_tokens",0) for x in c.get("answers",{}).values()),
                reason=c.get("reason"))


def chain_submit(root, raw, hub):
    if not hub.kanban.enabled(root) or not (root/"swarm-live.enabled").is_file():
        require(not raw.get("swarm_pool"), "SWARM_POOL_UNAVAILABLE")
        return
    raw=dict(raw)
    raw.setdefault("agent","auto")
    if raw.get("mode")=="code" and raw["agent"]=="auto" and raw.get("in_place") is None:
        raw["in_place"]=False
    deps=[j for j in [raw.get("after"),*(raw.get("also_after") or [])] if j]
    if deps and raw.get("role") == "review" and raw.get("swarm_pool"):
        # Resolve all authors at admission, including dependencies already published.
        return enqueue(root,raw,hub,dict(wait_for=deps,created=time.time()),{})["job_id"]
    if any((board_for(root,hub.job_dir(root,j).name).root/"request.json").exists()
           and not (hub.job_dir(root,j)/"published.json").exists() for j in deps):
        return enqueue(root,raw,hub,dict(wait_for=deps,created=time.time()),{})["job_id"]
    result=accept(root,raw,hub,start=False)
    if not result and raw.get("swarm_pool"):
        raise ValueError("SWARM_POOL_UNAVAILABLE")
    return result and result["job_id"]


def waiting_state(root,jid):
    folder=board_for(root,jid).root
    if (folder/"request.json").exists() and not (root/"jobs"/jid/"published.json").exists():
        import json
        decision=folder/"decision.json"
        return json.loads(decision.read_text(encoding="utf8")) if decision.exists() else {"state":"QUEUED"}
    return {}


def accept(root,raw,hub,start=True):
    if (raw.get("agent")!="auto" or not hub.kanban.enabled(root)
            or not (root/"swarm-live.enabled").exists() or raw.get("sensitive")
            or raw.get("mode") not in ("audit","code") or raw.get("new_repo")
            or (raw.get("mode")=="audit" and not raw.get("order_id") and raw.get("repo"))
            or os.environ.get("AIYE_EXEC_JOB_ID")):
        return
    if raw.get("mode")=="code" and raw.get("in_place") is None:
        raw=dict(raw,in_place=False)
    clean=hub.validate(raw,root)
    call=prepare(root,raw,clean,hub)
    if not call:
        return
    require(clean.get("ticket") or not hub.ticket_gate.required(),"TICKET_REQUIRED")
    return enqueue(root,raw,hub,call,clean,start)


def enqueue(root,raw,hub,call,clean,start=False):
    jid="jx-"+uuid.uuid4().hex[:12]
    folder=board_for(root,jid).root
    folder.mkdir(parents=True,exist_ok=False)
    call.setdefault("original",{k:v for k,v in raw.items() if k!="prompt"})
    call["original"].setdefault("caller",hub.callerinfo.capture(label="swarm"))
    call["base_sha"]=clean.get("base_sha")
    # Store the raw prompt outside the shared card. Only the selected worker receives it.
    (folder/"prompt.txt").write_text(raw["prompt"],encoding="utf8")
    spec=dict(kind=clean.get("kind"),mode=clean.get("mode"),ticket=clean.get("ticket"),
              swarm_call=call,max_seconds=clean.get("max_seconds"))
    hub.json_write(folder/"request.json",spec)
    (root/"swarm-pending").mkdir(exist_ok=True)
    hub.json_write(root/"swarm-pending"/(jid+".json"),{"id":jid})
    hub.kanban.observe(root,jid,hub)
    return dict(ok=True,job_id=jid,state="QUEUED",agent=None,swarm_phase="published",
                pool=call.get("pool"),supervisor_pid=hub.start_daemon(root) if start else None)


def pending(root,jid,hub,cancel=False):
    folder=board_for(root,jid).root
    if not (folder/"request.json").exists() or (hub.job_dir(root,jid)/"published.json").exists():
        return
    if cancel:
        (folder/"cancel.request").touch()
        return dict(ok=True,cancel_requested=jid)
    status=hub.json_read_safe(folder/"decision.json",{}) or dict(state="QUEUED",swarm_phase="published")
    return dict(ok=True,status=dict(status,job_id=jid),kanban=summary(root,jid),receipt=None)


def close_unclaimed(root,folder,hub,reason):
    board=Board(folder)
    if not board.path.exists():
        return
    c=board.snapshot()["cards"].get("work")
    if not c:
        return
    for agent,jid in c.get("poll",{}).items():
        if agent in c["answers"]:
            continue
        path=hub.job_dir(root,jid)
        spec=hub.json_read_safe(path/"spec.json",{}) or {}
        if (spec.get("external_transport")=="SWARM" and
                spec.get("purpose")=="swarm:"+folder.name+":work:proposal" and
                not (path/"receipt.json").exists()):
            (path/"cancel.request").touch()
    if c["state"] in ("ready","rework"):
        board.freeze("work",c["revision"],reason[:200] or "admission failed")


def tick(root,hub):
    files=sorted((root/"swarm-pending").glob("jx-*.json"),key=lambda p:p.stat().st_mtime_ns)
    for file in files[:12]:
        jid=file.stem
        try:
            hub.job_dir(root,jid)
            folder=board_for(root,jid).root
            if (hub.job_dir(root,jid)/"published.json").exists() or (folder/"decision.json").exists():
                file.unlink(missing_ok=True)
                continue
            if (folder/"cancel.request").exists():
                raise ValueError("SWARM_CANCELLED")
            spec=hub.json_read(folder/"request.json")
            if gate(root,folder,spec,hub):
                file.unlink(missing_ok=True)
            else:
                file.touch(exist_ok=True)
        except Exception as exc:
            if not (hub.job_dir(root,jid)/"published.json").exists():
                hub.json_write(folder/"decision.json",dict(state="CANCELLED",reason=str(exc)[:260]))
                close_unclaimed(root,folder,hub,str(exc))
                hub.kanban.observe(root,jid,hub)
            file.unlink(missing_ok=True)


def gate(root,folder,spec,hub):
    jid = folder.name
    call = spec["swarm_call"]
    if call.get("wait_for"):
        require(hub.kanban.enabled(root),"SWARM_DISABLED")
        raw=dict(call["original"],prompt=(folder/"prompt.txt").read_text(encoding="utf8"))
        require(time.time()-call["created"]<3600,"dependency publication timeout")
        for dep in call["wait_for"]:
            status=waiting_state(root,dep)
            if status:
                require(status["state"]=="QUEUED","predecessor admission failed")
                return
            if raw.get("role")=="review":
                author=hub.json_read(hub.job_dir(root,dep)/"spec.json")["agent"]
                require(raw.get("agent")!=author,"reviewer must differ from author")
                raw["avoid"]=sorted(set(raw.get("avoid") or [])|{author})
        clean=hub.validate(raw,root)
        updated=prepare(root,raw,clean,hub)
        if not updated:
            require(not raw.get("swarm_pool"),"SWARM_POOL_UNAVAILABLE")
            digest=hashlib.sha256(swarm_pull.dump(raw).encode()).hexdigest()
            return hub.submit(root,raw,external_job_id=jid,external_transport="SWARM",
                              external_request_sha256=digest)
        call=updated
        call["base_sha"]=clean.get("base_sha")
        spec.update(swarm_call=call,kind=clean["kind"],mode=clean["mode"],
                    ticket=clean.get("ticket"),max_seconds=clean["max_seconds"])
        hub.json_write(folder/"request.json",spec)
    if call["phase"] == "bound":
        return spec
    board = board_for(root,jid)
    budget = dict(max_tokens=16000,max_seconds=300,max_rounds=1)
    if not board.path.exists():
        board.init("Hub "+jid,"Bounded invitation, participation is voluntary.",budget)
    if not board.snapshot()["cards"]:
        board.add(dict(id="work",title=call["brief"],scope=[jid],size="S",sprint="native",
                       acceptance="Keep the original output contract",recipe=("independent-review" if len(call["pool"]) == 1 and call["original"].get("role") == "review" else "native"),budget=budget,
                       ticket=spec.get("ticket")))
    if not hub.kanban.enabled(root) or time.time()-call["created"]>=300:
        raise ValueError("SWARM_DISABLED_OR_EXPIRED")
    if (folder/"cancel.request").exists():
        return
    def award(c,agent):
        require(agent in available(hub,root),"volunteer no longer available")
        require(time.time()-call["created"]<300 and (not c.get("lease_until") or
                board.clock()<c["lease_until"]),"expired commitment")
        prompt = (folder/"prompt.txt").read_text(encoding="utf8")
        fresh = hub.validate(dict(call["original"],agent=agent,agent_locked=True,prompt=prompt),root)
        require(not hasattr(hub,"budget") or not hub.is_model_blocked(root,agent,fresh.get("model") or "")
                and hub.budget.assess(hub.budget_key_of(agent,fresh.get("model") or "")).state!=hub.budget.EXHAUSTED,
                "model no longer available")
        original=call["original"]
        require(not fresh.get("in_place") and not fresh.get("owner_approved")
                and (not fresh.get("allow_edits") or (original.get("allow_edits") and spec["mode"]=="code"))
                and (not call.get("base_sha") or fresh.get("base_sha")==call["base_sha"]),
                "changed scope or base revision")
        require(fresh["agent"]==agent and fresh["mode"]==spec["mode"] and fresh["kind"]==spec["kind"],
                "incompatible volunteer")
        # Do not change prompt, privileges, lineage, preflight, tests or artefact requirements.
        if c["state"]!="running":
            c = board.claim("work",c["revision"],agent,min(172800,spec["max_seconds"]+600))
        if not c.get("job_id"):
            c = board.bind("work",c["revision"],c["fencing_token"],jid)
        require(c["job_id"]==jid and c["owner"]==agent,"stale claim")
        request=dict(call["original"],agent=agent,agent_locked=True,prompt=prompt)
        require(request.get("mode")==spec["mode"] and not request.get("owner_approved")
                and agent not in (request.get("avoid") or []),"invalid original scope")
        require(not (folder/"cancel.request").exists(),"SWARM_CANCELLED")
        digest=hashlib.sha256(swarm_pull.dump(request).encode()).hexdigest()
        actual=hub.submit(root,request,external_job_id=jid,external_transport="SWARM",
                          external_request_sha256=digest)
        require(actual==jid,"unexpected native id")
        if (folder/"cancel.request").exists():
            (hub.job_dir(root,jid)/"cancel.request").touch()
        return dict(swarm_call=dict(phase="bound"),agent=agent)
    c=board.snapshot()["cards"]["work"]
    if c["state"]=="frozen":
        raise ValueError("SWARM_"+str(c.get("reason") or "FROZEN"))
    if c["state"]=="running":
        return award(c,c["owner"])
    outcome=swarm_pull.advance(board,"work",hub,root,True,call["pool"],award)
    if isinstance(outcome,dict) and "swarm_call" in outcome:
        return outcome
    if isinstance(outcome,dict) and "waiting" in outcome:
        return
    latest=board.snapshot()["cards"]["work"]
    if latest["state"]=="frozen":
        raise ValueError("SWARM_"+str(latest.get("reason") or "FROZEN"))
    raise ValueError("SWARM_NO_COMMITMENT" if "unclaimed" in outcome else "SWARM_INVALID_PROPOSAL")


def deliver(root,jid,hub):
    board=board_for(root,jid)
    if not board.path.exists():
        return
    c=board.snapshot()["cards"].get("work")
    if not c or c["state"]!="running" or c.get("job_id")!=jid:
        return
    swarm_pull.sync(board,"work",hub,root)
