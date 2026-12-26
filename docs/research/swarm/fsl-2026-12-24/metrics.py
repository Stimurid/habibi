"""Offline descriptive measures. Standard library only. No network or dispatch."""
from collections import Counter
from math import comb,log2,isfinite
from statistics import mean
import csv,json,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent

def contrast(k0,k1,n):
    if not all(type(v) is int and 0<=v<=n for v in (n,k0,k1)):
        raise ValueError("invalid counts")
    if not n: return dict(n=0,status='no_pairs',bits=None)
    label='finite' if k0*k1 else ('both_zero' if k0==k1 else ('ref_zero' if k0==0 else 'target_zero'))
    return dict(n=n,k0=k0,k1=k1,p0=k0/n,p1=k1/n,delta=(k1-k0)/n,
                ratio=k1/k0 if k0 else None,status=label,bits=log2(k1/k0) if k0*k1 else None,
                sensitivity_bits={str(a):log2((k1+a)/(k0+a)) for a in (.25,.5,1)},
                interval=None,causal_claim=False)

def pairs(rows):
    """One preregistered row per case/repeat. Null means missing, 0 means adjudicated failure."""
    keys=set();table=Counter();excluded=Counter();ident=None
    for row in rows:
        h=tuple(row[k] for k in ('goal','family','protocol','ref','target','budget_id','support_id'))
        if not all(h) or row['ref']==row['target'] or (ident is not None and ident!=h):
            raise ValueError('mixed, incomplete or identical conditions')
        ident=h
        key=(row['case'],row['repeat'])
        if key in keys: raise ValueError("duplicate case/repeat")
        keys.add(key)
        a,b=row['y0'],row['y1']
        if not all(x is None or (type(x) is int and x in (0,1)) for x in (a,b)):
            raise ValueError("need 0, 1, null")
        if a is None or b is None:
            excluded['both' if a==b else 'ref' if a is None else 'target']+=1
        else: table[str(a)+str(b)]+=1
    r=contrast(table['10']+table['11'],table['01']+table['11'],sum(table.values()))
    r.update(conditions=ident,scheduled=len(keys),table={k:table[k] for k in ('00','01','10','11')},
             missing=dict(excluded))
    if keys:
        d=table['01']-table['10']; u=sum(excluded.values())
        r['worst_best_delta_if_missing']=[(d-u)/len(keys),(d+u)/len(keys)]
    return r

def lutsenko(nij,ni,nj,n,w,m):
    """Single contingency cell. Common unit of observation and declared state space required."""
    if not all(type(v) is int for v in (nij,ni,nj,n,w,m)) or n<=1 or w<=1 or not 1<=m<=w or not (0<ni<=n and 0<nj<=n and max(0,ni+nj-n)<=nij<=min(ni,nj)):
        raise ValueError('inconsistent margins or state space')
    log_states=log2(sum(comb(w,k) for k in range(1,m+1)))
    psi=log_states/log2(n); h=log2(nij*n/(ni*nj)) if nij else None
    return dict(phi=log_states/log2(w),psi=psi,h=h,system=psi*h if nij else None,
                status='finite' if nij else 'zero_joint')

def prediction(triples):
    """Same future target, forecasts sealed before observation, different information sets."""
    t=list(triples)
    if any(y not in (0,1) or not 0<=p<=1 or not 0<=q<=1 for p,q,y in t):
        raise ValueError('invalid forecast')
    return mean((p-y)**2-(q-y)**2 for p,q,y in t) if t else None

def transfer(curve):
    """Held-out success rates, e.g. [(0,0.4),(1,0.6),(3,0.8)]. Matched priors."""
    if len(curve)<2 or any(not (type(x) is int and x>=0 and 0<=p<=1) for x,p in curve) or any(x>=z for (x,_),(z,_) in zip(curve,curve[1:])):
        raise ValueError('ordered experience levels needed')
    (a,p),(b,q)=curve[0],curve[-1]
    return (q-p)/(b-a)

def trajectory(onset,losses,window=4):
    """Half-recovery and proposed additional last-window stability. Missing tail never imputed."""
    if not (isfinite(onset) and onset>0 and losses and all(isfinite(l) and l>=0 for l in losses) and type(window) is int and window>0):
        raise ValueError('need positive onset and complete nonnegative trajectory')
    return dict(t_first=next((i for i,v in enumerate(losses,1) if v<=onset/2),None),
                last_window_ok=max(losses[-window:])<=onset/2 if len(losses)>=window else None,
                auc_mean=mean(losses))

def complement(errors):
    """Paired binary error indicators where 1 means the answer was wrong."""
    e=list(errors)
    if any(x not in (0,1) or y not in (0,1) for x,y in e): raise ValueError('binary only')
    n=len(e);a=sum(x for x,y in e);b=sum(y for x,y in e);joint=sum(x*y for x,y in e)
    return {'n':n,'cofailure':joint/n if n else None,'potential_rescue':(a-joint)/a if a else None,
            'excess_cofailure':joint/n-a*b/n**2 if n else None}

def adaptation(blocks):
    """Each independent block has four judged outcomes. Diagnostic interaction only."""
    vals=[]
    for b in blocks:
        outcomes=[b[k] for k in ('adaptive_shift','fixed_shift','adaptive_normal','fixed_normal')]
        if not all(x is None or (type(x) is int and x in (0,1)) for x in outcomes):
            raise ValueError('invalid outcome')
        vals.append(outcomes)
    complete=[x for x in vals if None not in x]
    result=dict(scheduled=len(vals),n=len(complete),delta_shift=None,delta_normal=None,omega=None)
    if complete:
        a,f,b,g=map(mean,zip(*complete))
        result.update(rates=dict(adaptive_shift=a,fixed_shift=f,adaptive_normal=b,fixed_normal=g),
                      delta_shift=a-f,delta_normal=b-g,omega=(a-f)-(b-g))
    return result

def genesis(discovered,validated,reused,delivered):
    """Version G2. Supply judged stages, including independent reuse. No imputation."""
    s=(discovered,validated,reused,delivered)
    if any(v is not None and (type(v) is not int or v not in (0,1)) for v in s):
        raise ValueError('invalid stage')
    if 0 in s: return 0
    return None if None in s else 1

def morph():
    with (ROOT/'morph.csv').open() as f: rows=list(csv.DictReader(f))
    allrows={r['arm']:r for r in rows if r['slice']=='ALL_EFFECTIVE'}
    fam=sorted({r['slice'] for r in rows if r['slice'].startswith('FAMILY_')})
    if len(fam)!=5 or len(allrows)!=11 or len(rows)!=88: raise ValueError('unexpected dimensions')
    data={(r['slice'],r['arm']):r for r in rows}
    for a,tot in allrows.items():
        groups=[data[f,a] for f in fam]
        assert sum(int(u['n']) for u in groups)==int(tot['n'])==45
        assert sum(int(u['hits']) for u in groups)==int(tot['hits'])
        assert abs(mean(float(u['loss']) for u in groups)-float(tot['loss']))<1.1e-6
    h,c,w='STATIC_HOLD','C_REPAIRED','W38_LEARNED'
    def loss(f,a):return float(data[f,a]['loss'])
    def oracle(arms):return mean(min(loss(f,a) for a in arms) for f in fam)
    def count(a):return int(allrows[a]['hits'])
    def cuts(f):return c if 'NICHE' in f else h
    niche=mean(loss(f,cuts(f)) for f in fam)
    gain=mean(loss(f,h)-loss(f,c) for f in fam if 'NICHE' in f)
    harm=mean(loss(f,c)-loss(f,h) for f in fam if 'NICHE' not in f)
    return dict(source='MORPH_C2_FINAL; rounded aggregates, dependent units; no joint binary counts',
                C_vs_hold=contrast(count(h),count(c),45), C_vs_W38=contrast(count(w),count(c),45),
                changes_vs_hold={f:loss(f,c)-loss(f,h) for f in fam},
                exploratory_only=dict(label_niche_C_else_hold=niche, label_oracle_two=oracle([h,c]),
                                      label_oracle_eleven=oracle(allrows),niche_gain=gain,other_harm=harm,
                                      break_even_given_uniform_subtypes_and_zero_cost=harm/(harm+gain)))
if __name__=='__main__':
    result=pairs(json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))) if len(sys.argv)>1 else morph()
    print(json.dumps(result,indent=2,ensure_ascii=False,allow_nan=False))
