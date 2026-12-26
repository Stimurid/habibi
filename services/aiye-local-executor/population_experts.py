"""POP-006. Read-only Gymnasium case studies, explicit Qwen providers only."""
import json,sys,subprocess,time,os
from pathlib import Path
from population_life import Colony,MODELS,require
from population_pilot import digest,F,infer
import projectd_qwen


PIN="13d825bb5bb754ff78e5feeadc25e59ca3df3238"
def source(gym,n):
    require(n in (33,34,35,36,37,38,39),"case")
    return subprocess.check_output(["git","-C",str(gym),"show",PIN+":RESULT%d.md"%n]).decode("utf-8-sig")

def gym_check(gym,claims,doc):
    import types
    tool=types.ModuleType("witness35")
    # Only the reviewed harness at the immutable upstream revision, no generated code.
    code=subprocess.check_output(["git","-C",str(gym),"show",PIN+":witness35.py"])
    exec(compile(code,"witness35.py","exec"),tool.__dict__)
    contract=dict(completeness=lambda q:len(q)>0,return_type=list,unique=True,bound=1,
                  objective=lambda q,d:sum(x in d for x in q)/max(1,len(q)),
                  range=lambda q:all(isinstance(x,str) and len(x.strip())>=12 and x in doc for x in q))
    return tool.harness(lambda _:claims,doc,contract)

def article(root,doc):
    import projectd_runtime_hub_tools as art
    op="pop6-"+root.name
    q="Разбери аргументацию отчёта. Какие выводы о самостоятельности участников нельзя делать и какой опыт их различит? Ответь кратко."
    envelope=art.build_request("LOGIC",[],q,[MODELS[0]],"","",doc,op)["envelope"]
    req=dict(envelope=envelope,question=q,models=[MODELS[0]],user_confirmed=True)
    res=projectd_qwen.ask(req,root,op)
    require(res["ok"] and res["receipt"]["hub_model"]==MODELS[0],"Projectd unavailable")
    return dict(text=res["text"],model=MODELS[0],source=digest(doc),op=op,receipt=res["receipt"])

def indago(root,doc):
    sys.path.append("C:/projects/pantheon-runtimes")
    from pantheon_runtimes.runtimes.indago import proof
    c=Colony(root)
    c.birth("reader",[MODELS[0]],24000,["quote"])
    prompt=proof.find("S0038","ГИМ-38",doc,{1:"Вне зачёта исследователь нашёл допустимый промежуточный результат Гефеста на пяти экземплярах."})
    answer,n=c.ask("reader",root.name+"-find",prompt)
    quotes=[s for s in proof.check_find(answer).get(1,[]) if s and s in doc]
    require(quotes,"unconfirmed")
    return dict(quotes=quotes,tokens=n,source=digest(doc))

if __name__=="__main__":
    root=Path(sys.argv[1])
    root.mkdir(exist_ok=False,parents=True)
    gym=Path(sys.argv[2])
    doc=source(gym,38)
    for func in [indago,article]:
        try:
            out=func(root,doc)
            (root/(func.__name__+".json")).write_text(json.dumps(out,ensure_ascii=False,default=str),encoding="utf8")
            print(func.__name__,str(out)[:320])
        except Exception:
            import traceback
            traceback.print_exc()
