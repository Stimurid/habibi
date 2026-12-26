"""Isolated receipt-counting pilot. No generated code is executed."""
import json, hashlib, secrets, time, sys, random, runpy, os, subprocess, re
from pathlib import Path
from swarm_board import Board
from projectd_qwen import MODELS

F = runpy.run_path(str(Path(__file__).resolve().parents[2]/"docs/research/swarm/fsl-2026-12-24/metrics.py"))
fields = ["tenant", "job", "delivery", "state"]
def digest(x):
    return hashlib.sha256(json.dumps(x,sort_keys=True).encode()).hexdigest()

def count(rows, method):
    keys = method["keys"]
    if not keys or not set(keys)<=set(fields) or method["filter"] not in ("all","done"):
        raise ValueError("bad method")
    return len({tuple(row[fields.index(k)] for k in keys) for row in rows
                if method["filter"]=="all" or row[-1]=="done"})

def oracle(rows):
    return len(set((t,j) for t,j,d,s in rows if s=="done"))

def suite(seed, multi, n=32):
    r=random.Random(seed)
    for i in range(n):
        rows=[]
        for t in range(1+int(multi)):
            for j in range(r.randint(2,8)):
                for k in range(r.randint(2,4)):
                    rows.append([t,j,r.getrandbits(32),"done" if j==0 or r.random()<.5 else "pending"])
        r.shuffle(rows)
        yield rows

def score(method, cases):
    return sum(count(x,method)==oracle(x) for x in cases)/len(cases)

def infer(model, prompt, job):
    import executor as hub, direct_run
    if model not in MODELS: raise ValueError("provider")
    agent=model.split("/")[0]
    if (agent in hub.block.agents(direct_run.ROOT) or hub.is_model_blocked(direct_run.ROOT,agent,model)
        or hub.budget.assess(hub.budget_key_of(agent,model)).state==hub.budget.EXHAUSTED):
        raise RuntimeError("budget or provider unavailable")
    p=subprocess.run([sys.executable,direct_run.__file__,"--agent",agent,"--model",model],
        input=prompt.encode(),capture_output=True,timeout=115,env=dict(os.environ,AIYE_EXEC_JOB_ID=job))
    m=re.search(rb'input (\d+) output (\d+) cache_read (\d+) cache_write (\d+) tokens',p.stderr)
    if p.returncode or not m: raise RuntimeError(("failed or unmetered",p.returncode,job))
    raw=p.stdout.decode().strip()
    return json.loads(raw[raw.index("{"):raw.rindex("}")+1]),sum(map(int,m.groups()))

def receive(packet):
    # No seed, job history, training corpus or expected winner crosses this boundary.
    choices=packet["choices"]
    probe=packet["probe"]
    if not probe:
        if len(choices)!=1: raise ValueError("no discriminator")
        return choices[0]
    passed=[m for m in choices if count(probe,m)==packet["expected"]]
    if len(passed)!=1: raise ValueError("ambiguous transfer")
    return passed[0]

def isolated(choices,probe,expected):
    random.SystemRandom().shuffle(choices)
    packet=dict(choices=choices,probe=probe,expected=expected)
    return json.loads(subprocess.check_output([sys.executable,__file__,"receive"],
                      input=json.dumps(packet).encode(),timeout=10))

class Population:
    def __init__(self,root):
        self.root=Path(root)
        self.root.mkdir(parents=True,exist_ok=False)
        self.log=self.root/"events.jsonl"
        self.board=Board(self.root)
        self.budget=dict(max_tokens=12000,max_rounds=3,max_seconds=600)
        self.board.init("Count completed jobs","One completion per work item despite retries",
                        dict(self.budget,max_tokens=48000,max_rounds=12),reviews=1)
        self.members={}
        self.head="0"
    def emit(self,kind,**data):
        event=dict(kind=kind,at=time.time(),prev=self.head,**data)
        self.head=digest(event)
        with self.log.open("a",encoding="utf8") as f:
            print(json.dumps(event,ensure_ascii=False),file=f,flush=True)
            os.fsync(f.fileno())
    def birth(self,role,parents=(),method=None):
        if len(self.members)>=20 or any(p not in self.members for p in parents): raise ValueError("lineage")
        aid="ag-"+secrets.token_hex(6)
        self.members[aid]=dict(role=role,parents=list(parents),method=method)
        self.emit("birth",agent=aid,**self.members[aid])
        return aid
    def wave(self,stage,method,model=None,parents=(),probe=None):
        multi=stage in ("challenge","reuse")
        scope="new archive. Example rows with verified total 3: [[4,7,10,done],[8,7,11,done],[4,7,12,done],[4,8,13,done],[8,9,14,pending]]" if multi else "single tenant"
        b=self.board
        b.add(dict(id=stage,title=scope,size="S",acceptance="All unseen counts exact",
                   scope=[stage],budget=self.budget,recipe="research",sprint="pilot"))
        holder=self.birth("holder",parents,method)
        cid=next(x for x in b.ready() if b.context(x)["card"]["recipe"]=="research")
        ctx=b.context(cid)
        c=b.claim(cid,ctx["card"]["revision"],holder)
        actor=self.birth("solver",[holder],method)
        critic=self.birth("verifier")
        job="pop-"+actor
        c=b.bind(cid,c["revision"],c["fencing_token"],job)
        start=time.time()
        seed=secrets.randbits(64)
        self.emit("forecast",stage=stage,agent=actor,prior=.5,seed_commit=digest(seed),model=model)
        tokens=0
        if model:
            prompt=(ctx["anchor"]+". "+ctx["card"]["title"]+
              ". Rows [tenant,job,delivery,state], state done or pending. Count jobs ever done. "
              "Each retry has a fresh delivery number. Use distinct tuples of selected columns after filtering. "
              "Return only JSON with literal field named keys (array of column names), filter (done or all), confidence (0..1), reason (short).")
            if method:
                prompt+=" Audit inherited rule "+json.dumps(method)+". Derive a new minimal failing test from the evidence using fresh identifiers. Add field probe (array of rows) and repair the rule."
            self.emit("request",job=job,prompt=prompt)
            out,tokens=infer(model,prompt,job)
            self.emit("response",job=job,result=out,tokens=tokens)
            method=dict(keys=out.get("keys",out.get("columns")),filter=out["filter"])
            probe=out.get("probe")
            self.birth("variant",[actor],method)
            q=float(out["confidence"])
        else:
            q=.95 if probe is None or count(probe,method)==oracle(probe) else .1
        self.emit("revision",stage=stage,method=method,q=q,probe=probe)
        cases=list(suite(seed,multi))
        rate=score(method,cases)
        ok=rate==1
        gain=F["prediction"]([(.5,q,int(ok))])
        self.emit("audit",stage=stage,agent=critic,seed=seed,rate=rate,gain=gain)
        if gain < 0: self.emit("calibration_warning",agent=actor,stage=stage)
        data=dict(id=job,job_id=job,status="SUCCEEDED",artifact=digest(method),tokens=tokens,
                  seconds=max(1,int(time.time()-start)),branch="pilot")
        c=b.receipt(cid,c["revision"],c["fencing_token"],data)
        c=b.review(cid,c["revision"],critic,ok,ok,"Independent set oracle, 32 sealed cases "+str(rate))
        self.emit("review",stage=stage,state=c["state"],agent=critic)
        child=self.birth("carrier",[actor,critic],method) if ok and c["state"]=="done" else None
        return method,probe,child,cases

def experiment(root,model):
    p=Population(root)
    old,_,a,_=p.wave("origin",None,model)
    if not a: raise ValueError("G0 failed")
    _,_,b,held=p.wave("transfer",isolated([old],None,None),parents=[a])
    if not b: raise ValueError("G1 failed")
    new,probe,c,cases=p.wave("challenge",old,model,[b])
    if not c or not probe or not all(len(r)==4 and r[3] in ("done","pending") for r in probe):
        raise ValueError("missing evidence")
    discovered=count(probe,old)!=oracle(probe)
    valid=count(probe,new)==oracle(probe) and score(new,held)==1
    if not discovered or not valid: raise ValueError("counterexample failed")
    chosen=isolated([old,new],probe,oracle(probe))
    if chosen!=new: raise ValueError("rejected variant")
    p.emit("selection",winner=digest(chosen),expected=oracle(probe))
    _,_,d,fresh=p.wave("reuse",chosen,parents=[c],probe=probe)
    before=score(old,fresh)
    reused=before<1 and d is not None and count(probe,old)!=count(probe,new)
    baseline=dict(keys=["delivery"],filter="done")
    outcomes=[score(m,[x]) for m in [old,new] for x in fresh]
    size=len(fresh)
    summary=dict(agents=len(p.members),old=old,new=new,probe=probe,
        G0=bool(a),G1=bool(b),G2=F["genesis"](int(discovered),int(valid),int(reused),int(bool(d))),
        transfer=F["transfer"]([(0,score(baseline,held)),(1,score(old,held))]),
        lutsenko=F["lutsenko"](int(sum(outcomes[size:])),size,int(sum(outcomes)),2*size,2,1),
        recovery=F["trajectory"](1-before,[1-x for x in outcomes[size:]]) if before<1 else None,
        tokens=p.board.snapshot()["tokens"],prior_rate=before,after_rate=score(new,fresh))
    p.emit("result",**summary)
    print(json.dumps(summary))
if __name__=="__main__":
    if sys.argv[1]=="receive": print(json.dumps(receive(json.load(sys.stdin))))
    else: experiment(sys.argv[1],sys.argv[2])
