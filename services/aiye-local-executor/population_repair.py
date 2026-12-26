"""Reopen a rejected transfer with evidence of failure, retaining both original verdicts."""
from population_generations import Trial,Path,json,sys,require,MODELS

def repair(root,gym,log):
    rows=[json.loads(x) for x in Path(log).read_text(encoding="utf8").splitlines()]
    previous=next(e["selection"] for e in rows if e.get("case")==36)
    parent=next(e["candidate"] for e in rows if e.get("candidate",{}).get("stage")==previous)
    require(any(e.get("case")==37 and e["selection"] is None for e in rows),"no failed transfer")
    rejects=[e["candidate"] for e in rows if e.get("candidate",{}).get("case")==37]
    evidence=[]
    for c in rejects:
        worker=c["stage"]+"-r"+str(len(c["calls"])-1)
        answer=next(e["answer"] for e in rows if e.get("agent")==worker)
        critic=next(e["answer"] for e in rows if e.get("agent")==c["stage"]+"-review")
        evidence.append(dict(decision=answer["finding"],check=c["check"],review=critic))
    t=Trial(root,gym)
    t.born(previous,MODELS,method=parent["method"])
    t.note(imported=previous,failures=evidence)
    msg="Коллектив не прошёл проверку. Разберите причины и самостоятельно пересмотрите организацию и способ. "+json.dumps(evidence,ensure_ascii=False)
    candidate=t.compete("repair",MODELS[1],37,previous,parent["method"],[parent["step"]],msg)
    if candidate["step"]["pass"]:
        (Path(root)/"packet.json").write_text(json.dumps({"source":"repair","method":candidate["method"]},ensure_ascii=False),encoding="utf8")
    print(candidate["step"])

if __name__=="__main__":
    repair(*sys.argv[1:])
