"""POP-003/004: audit actual POP-001 forecast provenance with bounded model calls."""
import json, random, secrets, sys, time
from pathlib import Path
from population_life import Colony, MODELS, require
from population_pilot import F, Board, digest, infer

ROOT=Path(__file__).resolve().parents[2]
def evidence():
    log=[json.loads(x) for x in (ROOT/"docs/swarm/pilot26.jsonl").read_text(encoding="utf8").splitlines()]
    stages={}
    for e in log:
        if e["kind"]=="forecast":
            stage=e["stage"]
            stages[stage]=[e["prior"],e["model"]]
        elif e["kind"]=="response":
            stages[stage].append(e["result"]["confidence"])
        elif e["kind"]=="revision":
            stages[stage].append(e["q"])
    return stages

def audit(root,transport=infer,models=MODELS):
    root=Path(root)
    root.mkdir(exist_ok=False,parents=True)
    life=Colony(root)
    board=Board(root)
    budget=dict(max_seconds=1800,max_tokens=48000,max_rounds=3)
    question="Audit the provenance of POP-001 forecasts and decide which stages have actual model confidence. Explain limits."
    board.init(question,"Use only recorded inputs. Independent review required.",budget,reviews=1)
    board.add(dict(id="audit",title=question,size="S",scope=["forecast"],recipe="research",
                   acceptance="Exact attribution, including priors",sprint="audit",budget=budget))
    run="pop3-"+secrets.token_hex(5)
    events=[]
    def emit(kind,**kw):
        event=dict(kind=kind,**kw)
        events.append(event)
        with (root/"audit.jsonl").open("a",encoding="utf8") as f:
            print(json.dumps(event,ensure_ascii=False),file=f)
    def ask(who,task,prompt):
        t=time.monotonic()
        result,n=life.ask(who,run+"-"+task,prompt,transport)
        dt=time.monotonic()-t
        emit("call",who=who,model=life.state(who)["model"],task=task,prompt=prompt,
             answer=result,tokens=n,seconds=dt)
        return result,n,dt
    invitations={}
    for idx,model in enumerate(models):
        name="member"+str(idx)
        life.birth(name,[model],32000,["research"])
        cid=next(cid for cid in board.ready() if board.context(cid)["card"]["recipe"] in life.state(name)["skills"])
        invitations[name]=run+"-"+name
    c=board.publish(cid,board.context(cid)["card"]["revision"],invitations)
    plans={}
    context=" Rows: [prior, provider or null, optional provider confidence, final q]. "+json.dumps(evidence())+" Source code: prior=.5; if model: q=float(out['confidence']); else: q=.95 if probe is None or count(probe,method)==oracle(probe) else .1. The scope is classification of the four recorded stages, including deterministic stages. A finding of missing model involvement is a valid audit finding."
    for name,jid in invitations.items():
        proposal,n,dt=ask(name,name,board.context(cid)["card"]["title"]+context+
          ' Choose whether to lead. Return only JSON: vote (take or pass), reason (short), mode (fusion for a shared prompt or split for separate analyst and critic), forecast (probability of exact attribution).')
        require(proposal["vote"] in ["take","pass"] and proposal["mode"] in ["fusion","split"],"proposal")
        require(0<=float(proposal["forecast"])<=1,"forecast")
        plans[name]=proposal
        c=board.respond(cid,c["revision"],name,jid,dict(kind=proposal["vote"],text=proposal["reason"]),n,dt)
    owner=board.volunteer(c)
    if not owner:
        emit("unclaimed",reason="no volunteers")
        return dict(state="unclaimed")
    chosen=plans[owner]["mode"]
    emit("award",holder=owner,mode=chosen,tie_break="Board.volunteer")
    c=board.claim(cid,c["revision"],owner)
    c=board.bind(cid,c["revision"],c["fencing_token"],run)
    model=life.state(owner)["model"]
    rows=evidence()
    prompt=question+" Rows: [prior, provider or null, optional provider confidence, final q]. "+json.dumps(rows)+(
        " The code sets prior=0.5 for all. Without a provider q is assigned by a local test. "
        "Return only JSON: model_stages (array), code_stages (array), model_priors (array of stage NAMES whose prior was produced by a model, never numeric values), limit (short), confidence (0..1).")
    order=["fusion","split"]
    random.SystemRandom().shuffle(order)
    outcomes={}
    for mode in order:
        name=mode+"-analyst"
        life.birth(name,[model],15000,["research"],[owner])
        instruction="Analyze and critique the attribution in one context. " if mode=="fusion" else "Analyze the attribution. "
        out,n,dt=ask(name,mode,prompt+" "+instruction)
        if mode=="split":
            life.birth("critic",[model],15000,["research"],[owner])
            out,n2,dt2=ask("critic","critique",prompt+" Review and correct this provisional answer: "+json.dumps(out))
            n+=n2
            dt+=dt2
            life.change("critic","retire")
        life.change(name,"sleep")
        expected=sorted(k for k,v in rows.items() if v[1])
        ok=(sorted(out["model_stages"])==expected and sorted(out["code_stages"])==sorted(set(rows)-set(expected))
            and out["model_priors"]==[])
        gain=F["prediction"]([(float(plans[owner]["forecast"]),float(out["confidence"]),int(ok))]) if mode==chosen else None
        outcomes[mode]=dict(exact=ok,tokens=n,seconds=dt,gain=gain)
    best=min(order,key=lambda k:(not outcomes[k]["exact"],outcomes[k]["tokens"]))
    ok=outcomes[best]["exact"]
    if ok:
        life.birth("successor",[model],12000,["research"],[owner],dict(mode=best,scope="POP001 attribution only"))
    data=dict(id=run,job_id=run,status="SUCCEEDED",artifact=digest(events),
              tokens=sum(x["tokens"] for x in outcomes.values()),
              seconds=sum(x["seconds"] for x in outcomes.values()),branch="audit")
    c=board.receipt(cid,c["revision"],c["fencing_token"],data)
    c=board.review(cid,c["revision"],"event-oracle",ok,ok,"Exact role and prior attribution only")
    result=dict(order=order,chosen=chosen,selected=best if ok else None,outcomes=outcomes,state=c["state"],
                total=board.snapshot()["tokens"],holder=owner)
    emit("result",**result)
    return result

if __name__=="__main__":
    print(json.dumps(audit(sys.argv[1])))
