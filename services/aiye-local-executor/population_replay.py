"""Recompute evidence from saved POP-006 events without contacting inference endpoints."""
from pathlib import Path
import sys,json
from population_generations import fitness,F
from population_experts import gym_check,source,require

def replay(path,gym):
    events=[json.loads(row) for row in Path(path).read_text(encoding="utf8").splitlines()]
    answers={}
    history=[]
    batch=[]
    parent=None
    rows=[]
    for e in events:
        if "ticket" in e:
            require(e["agent"] not in answers,"duplicate")
            answers[e["agent"]]=e
        if "candidate" in e:
            c=e["candidate"]
            stage=c["stage"]
            plan=answers[stage]["answer"]
            require(c["parent"]==parent and c["calls"]==plan["calls"],"lineage")
            reviewer=answers[stage+"-review"]
            require(c["model"]!=reviewer["model"],"same endpoint")
            out=answers[stage+"-r"+str(len(c["calls"])-1)]["answer"]
            require(out["method"]==c["method"],"substitution")
            valid=gym_check(gym,out["quotes"],source(gym,c["case"]))["valid"]
            ok=int(valid and reviewer["answer"]["accept"] is True)
            toks=sum(a["tokens"] for k,a in answers.items() if k==stage or k.startswith(stage+"-"))
            forecast=float(plan["forecast"])
            step={"pass":ok,"forecast":forecast,"tokens":toks,
                  "gain":F["prediction"]([(forecast,float(out["confidence"]),ok)])}
            require(step==c["step"] and tuple(c["rank"])==fitness(history,step),"wrong score")
            rows.append((c["model"],ok))
            batch.append(c)
        if "selection" in e:
            best=max(batch,key=lambda x:x["rank"])
            winner=best["stage"] if best["step"]["pass"] else None
            require(e["selection"]==winner,"wrong selection")
            if winner:
                history.append(best["step"])
                parent=winner
            batch=[]
    require(not batch and len([e for e in events if "selection" in e])==3,"incomplete")
    cells={}
    total=sum(y for _,y in rows)
    for model in set(x for x,_ in rows):
        group=[y for x,y in rows if x==model]
        cells[model]=F["lutsenko"](sum(group),len(group),total,len(rows),2,1) if total and len(rows)>1 else None
    return dict(tokens=sum(x["tokens"] for x in answers.values()),passed=total,judged=len(rows),
                last=parent,cells=cells,unresolved=[e["unresolved"] for e in events if "unresolved" in e])

if __name__=="__main__":
    print(json.dumps(replay(*sys.argv[1:])))
