"""Independent complete enumeration. Run on the local, unmodified test_network27.py fixture.
Parses literals only. Does not import or run the historical solver or its test module."""
from pathlib import Path
import ast,json,sys
def verify(data):
    jobs=data['jobs']; arcs=data['arcs']
    # One path per indivisible job. Parallel arcs have their own indices.
    def find(u,t,load,seen):
        if u==t:
            yield ()
            return
        for j,(s,v,cap) in enumerate(arcs):
            if u==s and v not in seen and cap>=load:
                for p in find(v,t,load,seen|{v}):
                    yield (j,)+p
    paths=[list(find(s,t,w,{s})) for s,t,w,_ in jobs]
    avail=[a[2] for a in arcs]
    feasible={}
    def visit(i,chosen):
        if i==len(jobs):
            feasible.setdefault(frozenset(chosen),dict(chosen))
            return
        visit(i+1,chosen)
        demand=jobs[i][2]
        for p in paths[i]:
            if all(avail[e]>=demand for e in p):
                for e in p: avail[e]-=demand
                visit(i+1,{**chosen,i:p})
                for e in p: avail[e]+=demand
    visit(0,{})
    scores={k:sum(jobs[i][3] for i in k) for k in feasible}
    top=max(scores.values())
    winners=[k for k,v in scores.items() if v==top]
    return dict(total=sum(j[3] for j in jobs),value=top,loss=sum(j[3] for j in jobs)-top,
                nonempty_feasible=len(scores)-1,nonempty_subsets=2**len(jobs)-1,
                maximal=sum(not any(k<t for t in scores) for k in scores),
                winning_sets=[sorted(k) for k in winners],witness=feasible[winners[0]])
def read(path):
    tree=ast.parse(Path(path).read_text(encoding="utf-8-sig"))
    fixtures={f.name:ast.literal_eval(next(n for n in ast.walk(f) if isinstance(n,ast.Dict)))
              for f in ast.walk(tree) if isinstance(f,ast.FunctionDef) and f.name in ['test_first','test_transfer']}
    return [fixtures[k] for k in ('test_first','test_transfer')]
if __name__=="__main__":
    print(json.dumps([verify(z) for z in read(sys.argv[1])],indent=2))
