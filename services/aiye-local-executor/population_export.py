"""Export allowlisted evidence, never a database, credentials or session history."""
from pathlib import Path
import json,sys
from population_replay import replay

def export(base,gym,out):
    root=Path(base)
    out=Path(out)
    out.mkdir(exist_ok=True,parents=True)
    def put(name,data):
        (out/name).write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    reviews=root/"pop6-reviews"
    a=json.loads((reviews/"article.json").read_text(encoding="utf8"))
    a["receipt"]={k:a["receipt"][k] for k in ("status","model","semantic_acceptance","applied","latency_ms","hub_model")}
    put("article.json",a)
    put("indago.json",json.loads((reviews/"indago.json").read_text(encoding="utf8")))
    waves=root/"pop6-waves1"/"waves.jsonl"
    import sqlite3
    with sqlite3.connect(waves.parent/"life.sqlite") as db:
        calls={t:(m,json.loads(r)) for t,m,r in db.execute("select ticket,model,receipt from calls where receipt is not null")}
    with (out/"waves.jsonl").open("w",encoding="utf8") as f:
        for line in waves.read_text(encoding="utf8").splitlines():
            row=json.loads(line)
            if "ticket" in row:
                model,receipt=calls[row["ticket"]]
                if receipt!=[row["answer"],row["tokens"]]: raise ValueError("receipt conflict")
                row["model"]=model
            print(json.dumps(row,ensure_ascii=False),file=f)
    metrics=replay(out/"waves.jsonl",gym)
    put("replay.json",metrics)
    for name in ("control","repair","challenge","challenge2","reuse","reuse2","open38","open39","open35","clean38","clean39","clean35","fix39","test35","independent35","short35","blind33","blind34"):
        p=root/("pop6-"+name)/"waves.jsonl"
        if p.exists(): (out/(name+".jsonl")).write_bytes(p.read_bytes())
    print(metrics)
if __name__=="__main__":
    export(*sys.argv[1:])
