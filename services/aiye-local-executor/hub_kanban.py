"""Shared kanban for native jobs. Existing jobs are cards, never copied into another queue."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

JID = re.compile(r'jx-[a-f0-9]{12}')
REGISTRY = Path('C:/projects/agentum-gui-feed/09_ECOSYSTEM/CAPABILITY_REGISTRY_CURRENT.json')
CAP = {'research': 'indago:native_hunt', 'fulltext': 'indago:CAP_AUTHORIZED_FULLTEXT_ACQUISITION',
       'writing': 'projectd:VOICE', 'citations': 'projectd:CITE_V5'}
_cache = {}


def enabled(root):
    return bool(root and not (root / 'swarm-v2.off').exists()
                and os.environ.get('AIYE_SWARM_V2', '').lower() != 'off')


def registry(path=None):
    path = path or REGISTRY
    try:
        key = (path, path.stat().st_mtime_ns)
        if key not in _cache:
            obj = json.loads(path.read_text(encoding='utf-8-sig'))
            data = {x['local_capability_id']: x['owner_handle'] for x in obj['entries']
                    if x.get('local_capability_id') in {*CAP.values(), 'hub:execution_and_evolution'}}
            _cache.clear()
            _cache[key] = (obj['schema'], data)
        return _cache[key]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 'unavailable', {}


def recipe(s):
    if s.get('kind') == 'indago-hunt':
        return 'fulltext' if s.get('fulltext') else 'research'
    if s.get('role') == 'review' or s.get('loop_review_of'):
        return 'review'
    if s.get('mode') == 'code':
        return 'code'
    if str(s.get('ticket') or '').upper().startswith(('PROJECTD-', 'ART-MODE-', 'RC23-')):
        return 'citations' if 'CITE' in str(s.get('ticket')).upper() else 'writing'
    return 'analysis' if s.get('kind') == 'reasoning' else 'audit'


def plan(s, jid, path=None):
    role = recipe(s)
    schema, entries = registry(path)
    cap = CAP.get(role, 'hub:execution_and_evolution')
    owner = entries.get(cap)
    deps = [x for x in [s.get('after'), *(s.get('also_after') or [])] if isinstance(x, str) and JID.fullmatch(x)]
    order = s.get('order_id')
    goal = s.get('plan_id') or order or s.get('parent') or s.get('fix_for') or s.get('after') or jid
    pending=(s.get("swarm_call") or {}).get("phase")=="published"
    return dict(id=jid, goal=goal, order=order, depends=deps, role=role, agent=None if pending else s.get('agent'),
                model=s.get('model'), capability=cap if owner else None, organ=owner,
                registry=schema, ticket=s.get('ticket'), budget_s=s.get('max_seconds'),
                step=s.get('step_id'), ref=s.get('ref_sha'), replaces=s.get('retry_of') or s.get('fix_for'),
                route='join' if len(deps)>1 else 'chain' if deps or order else
                'specialist' if role in CAP else 'single')


@contextlib.contextmanager
def db(root):
    with contextlib.closing(sqlite3.connect(root / 'swarm-v2.sqlite', timeout=1)) as c, c:
        c.execute('CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY, goal TEXT, updated REAL, body TEXT)')
        c.execute('CREATE INDEX IF NOT EXISTS by_goal ON cards(goal)')
        c.execute('CREATE INDEX IF NOT EXISTS by_updated ON cards(updated)')
        yield c


def assess(card, state, receipt, folder):
    if state in ('QUEUED','RUNNING'):
        return 'active' if state=='RUNNING' else 'waiting' if card['depends'] else 'ready'
    if state != 'SUCCEEDED':
        return 'stopped'
    if not receipt or receipt.get('job_id') != card['id'] or receipt.get('state')!='SUCCEEDED':
        return 'missing_receipt'
    if receipt.get('missing_outputs') or receipt.get('limit_hit'):
        return 'incomplete'
    if card['tests'] in ('FAIL','ERROR') or receipt.get('quality') in ('DEGRADED','NO_DELIVERABLE'):
        return 'rework'
    if card['role']=='code':
        return 'review' if card['tests']=='PASS' else 'verify_tests'
    if not (folder/'stdout.log').is_file() or not (folder/'stdout.log').stat().st_size:
        return 'verify_artifact'
    if card['role']=='research':
        hunt = json.loads((folder/'stdout.log').read_text(encoding='utf8'))
        n = hunt.get('counts') or {}
        card['read'] = n.get('read')
        if not (hunt.get('status')=='PASS' and n.get('waves_counted') and n.get('read')
                and hunt.get('models_used') and hunt.get('hunt_id')):
            return 'verify_sources'
    return 'review' if card['role']=='review' else 'delivered'


def sync(root, jid, hub):
    if not enabled(root):
        return
    folder = hub.job_dir(root,jid)
    spec = hub.json_read_safe(folder/'spec.json',{}) or {}
    if not spec or not hub.job_published(folder,spec):
        import swarm_native
        st=swarm_native.waiting_state(root,jid)
        if not st:
            return
        request=hub.json_read_safe(root/"swarm-live"/jid/"request.json",{}) or {}
        call=request.get("swarm_call",{})
        card=plan(dict(call.get("original",{}),agent=None,swarm_call={"phase":"published"}),jid)
        card.update(state=st["state"],column="waiting" if st["state"]=="QUEUED" else "stopped",
                    error=st.get("reason"),tokens=0,tests=None,head=None,base=None,history=[],
                    participation=swarm_native.summary(root,jid) or
                        dict(state="waiting" if call.get("wait_for") else "published",owner=None))
        with db(root) as c:
            c.execute("BEGIN IMMEDIATE")
            if not (folder/"published.json").exists():
                c.execute("INSERT OR REPLACE INTO cards VALUES(?,?,?,?)",
                          (jid,card["goal"],time.time(),json.dumps(card,ensure_ascii=False)))
        return card
    card = plan(spec,jid)
    if spec.get("swarm_call"):
        import swarm_native
        if (folder/"receipt.json").is_file():
            with contextlib.suppress(Exception):
                swarm_native.deliver(root,jid,hub)
        card["participation"]=swarm_native.summary(root,jid) or {"state":"published","owner":None}
    previous=card['replaces']
    if previous and isinstance(previous,str) and JID.fullmatch(previous) and not card['order']:
        card['goal']=previous
    with db(root) as c:
        c.execute('BEGIN IMMEDIATE')
        st = hub.json_read(folder/'status.json')
        r = hub.json_read_safe(folder/'receipt.json',{}) or {}
        if st['state'] != 'SUCCEEDED' and st['state'] in ('RUNNING','QUEUED'):
            r = {}
        old = c.execute('SELECT body FROM cards WHERE id=?',(jid,)).fetchone()
        prev = json.loads(old[0]) if old else {}
        for parent in (spec.get('retry_of'),spec.get('fix_for'),spec.get('parent'),spec.get('after')):
            if not (card['order'] or spec.get('plan_id')) and isinstance(parent,str):
                row=c.execute('SELECT goal FROM cards WHERE id=?',(parent,)).fetchone()
                if row:
                    card['goal']=row[0]
                    break
        usage=r.get('tokens') or {}
        card.update(state=st['state'], updated_at=st.get('updated_at'), tests=(r.get('tests') or {}).get('verdict'),
                    error=r.get('error_class') or st.get('error_class'), head=r.get('git_head'), base=r.get('base_sha'),
                    tokens=sum(int(usage.get(k) or 0) for k in ('input','output','cache')) if usage and usage.get('source')!='unknown' else None)
        try:
            card['column']=assess(card,st['state'],r,folder)
        except (ValueError,AttributeError,TypeError,OSError):
            card['column']='verify_artifact'
        hist=prev.get('history',[])
        mark=[card['state'],card['agent'],card['column']]
        if not hist or hist[-1][1:]!=mark:
            hist.append([st.get('updated_at'),*mark])
        card['history']=hist[-32:]
        if prev!=card:
            c.execute('INSERT OR REPLACE INTO cards VALUES(?,?,?,?)',(jid,card['goal'],time.time(),json.dumps(card,ensure_ascii=False)))
    return card


def observe(root,jid,hub):
    try:
        return sync(root,jid,hub)
    except Exception as exc:
        with contextlib.suppress(Exception):
            hub.event(root,'KANBAN_SYNC_FAILED',jid,error_type=type(exc).__name__)


_next_sync = {}


def reconcile(root, ids, hub):
    if not enabled(root) or time.monotonic() < _next_sync.get(root,0):
        return
    _next_sync[root]=time.monotonic()+15
    try:
        with db(root) as c:
            ids.update(x[0] for x in c.execute("SELECT id FROM cards WHERE json_extract(body,'$.state') IN ('QUEUED','RUNNING')"))
        for jid in sorted(ids):
            observe(root,jid,hub)
    except Exception as exc:
        with contextlib.suppress(Exception):
            hub.event(root,'KANBAN_RECONCILE_FAILED',error_type=type(exc).__name__)


def dispatch(root,queue,hub):
    # Same native leases, slot/funding and dependency checks. Prioritize ready
    # joins that release a review chain within an equal depth and urgency.
    if not enabled(root):
        return sorted(queue,key=lambda q:q[:4])
    def rank(q):
        s=q[4]
        return (*q[:2],int(q[2]//30),0 if s.get('also_after') or recipe(s)=='review' else 1,*q[2:4])
    return sorted(queue,key=rank)

def preference(root,task,usable):
    """Only break ties between equivalent candidates. Never add a provider."""
    if not enabled(root) or len(usable)<2 or not (root/'swarm-v2.sqlite').exists():
        return usable
    try:
        with db(root) as c:
            rows=[json.loads(x[0]) for x in c.execute('SELECT body FROM cards ORDER BY updated DESC LIMIT 100')]
        failed={}
        for r in rows:
            if r['role']==recipe(task) and r['state'] in ('SUCCEEDED','FAILED'):
                failed.setdefault(r['agent'],[]).append(r['state']=='FAILED')
        def down(x):
            return failed.get(x[1]['agent'],[])[:2]==[True,True]
        out=list(usable)
        for i in range(1,len(out)):
            a,b=out[i-1],out[i]
            if a[1].get('model') and a[1]['model']==b[1].get('model') and down(a) and not down(b):
                out[i-1],out[i]=b,a
        return out
    except (OSError,sqlite3.Error,ValueError,KeyError,TypeError):
        return usable


def swarm_view(root, target, hub):
    """Resolve only jobs actually recorded by the keeper. Never project capability tokens."""
    if not isinstance(target, str):
        return
    source = target
    if JID.fullmatch(target):
        spec = hub.json_read_safe(hub.job_dir(root, target)/'spec.json', {}) or {}
        if spec.get("external_transport") != "SWARM":
            return
        source = spec.get("purpose") or ""
    match = re.fullmatch(r"swarm:([\w-][\w.-]{0,79}):([\w-][\w.-]{0,79})(?::proposal)?", source)
    if not match:
        return
    goal, cid = match.groups()
    base = Path(__file__).resolve().parents[2]/"docs"/"swarm"
    board = hub.json_read_safe(base/goal/"board.json", {}) or {}
    c = board.get("cards", {}).get(cid, {})
    if not c.get("poll") or board.get("goal") != goal:
        return
    ids = {j for p in [*c.get("previous_polls", []), c] for j in p["poll"].values()}
    ids.update(x["job_id"] for x in c["progress_ledger"] if x.get("job_id"))
    if JID.fullmatch(target) and target not in ids:
        return
    cards, missing = [], []
    for jid in sorted(ids):
        row = observe(root, jid, hub) if JID.fullmatch(jid) else None
        (cards if row else missing).append(row or jid)
    result = "delivered" if c["state"] == "done" and not missing else (
        "running" if c["state"] == "running" else "needs_review")
    return dict(enabled=True, cards=cards, missing=missing, result=result,
                swarm=dict(goal=goal, card=cid, state=c["state"], revision=c["revision"], owner=c["owner"]),
                known_tokens=sum(x["tokens"] or 0 for x in cards),
                unknown_usage=len(missing)+sum(x["tokens"] is None for x in cards))


def report(root, target, hub, _via=()):
    if enabled(root) and target:
        view = swarm_view(root, target, hub)
        if view:
            return view
    if target in _via or len(_via)>8:
        return dict(enabled=enabled(root),cards=[],result='invalid_continuation')

    if target and re.fullmatch('pl-[a-f0-9]{12}',target):
        record=hub.json_read_safe(root/'plans'/(target+'.json'),{}) or {}
        for jid in [record.get('planner_job'),*record.get('jobs',{}).values()]:
            if isinstance(jid,str) and JID.fullmatch(jid):
                observe(root,jid,hub)
    if target and re.fullmatch('od-[a-f0-9]{12}',target):
        order=hub.json_read_safe(root/'orders'/(target+'.json'),{}) or {}
        linked=order.get('fallback_order_id') or order.get('diverted_to_plan') or order.get('plan_id')
        if isinstance(linked,str) and re.fullmatch('(?:od|pl)-[a-f0-9]{12}',linked):
            view=report(root,linked,hub,(*_via,target))
            view.setdefault('continuations',{})[target]=linked
            return view
        for jid in order.get('jobs',{}).values():
            if isinstance(jid,str) and JID.fullmatch(jid):
                observe(root,jid,hub)
    if target and JID.fullmatch(target):
        chain=[]
        cur=target
        while isinstance(cur,str) and JID.fullmatch(cur) and cur not in chain and len(chain)<32:
            chain.append(cur)
            spec=hub.json_read_safe(hub.job_dir(root,cur)/'spec.json',{}) or {}
            cur=spec.get('retry_of') or spec.get('fix_for')
        for jid in reversed(chain):
            observe(root,jid,hub)
    with db(root) as c:
        if target:
            row=c.execute('SELECT goal FROM cards WHERE id=?',(target,)).fetchone()
            goal=row[0] if row else target
            rows=c.execute("SELECT body FROM cards WHERE goal=? OR json_extract(body,'$.order')=? ORDER BY updated",(goal,goal)).fetchall()
        else:
            rows=c.execute('SELECT body FROM cards ORDER BY updated DESC LIMIT 60').fetchall()
    cards=[json.loads(x[0]) for x in rows]
    if target and enabled(root):
        cards=[observe(root,x['id'],hub) or x for x in cards]
    out=dict(enabled=enabled(root),cards=cards,known_tokens=sum(r['tokens'] or 0 for r in cards),
             unknown_usage=sum(r['tokens'] is None for r in cards))
    if target:
        seen={x['id'] for x in cards}
        for x in cards:
            prior=x.get('replaces')
            for dep in x['depends']+([prior] if isinstance(prior,str) and JID.fullmatch(prior) else []):
                if dep not in seen:
                    seen.add(dep)
                    other=observe(root,dep,hub)
                    if other:
                        cards.append(other)
                    else:
                        out.setdefault('missing',[]).append(dep)
        out.update(known_tokens=sum(r['tokens'] or 0 for r in cards),unknown_usage=sum(r['tokens'] is None for r in cards))
        out['result']='empty' if not cards else 'running' if any(x['state'] in ('RUNNING','QUEUED') for x in cards) else (
            'delivered' if all(x['column']=='delivered' for x in cards) else 'needs_review')
        if out.get('missing'):
            out['result']='needs_review'
        orders={x['order'] for x in cards if x['order']}
        if orders:
            import pipeline
            out['orders']={}
            for oid in sorted(orders):
                try:
                    if oid.startswith('pl-'):
                        import plan as plans
                        summary=plans.status(root,oid,hub.json_read_safe)
                        out['orders'][oid]=summary['verdict']
                        continue
                    view=pipeline.order_status(root,oid,hub.json_read_safe)
                    verdict=view['verdict']
                    steps=view['steps']
                    group={x['id']:x for x in cards if x['order']==oid}
                    if verdict=='READY_FOR_HUMAN_ACCEPTANCE' and any(x['role']=='code' for x in group.values()):
                        review=steps.get('review') or {}
                        fixes=[(int(name[4:]),step) for name,step in steps.items() if re.fullmatch('fix-[0-9]+',name)]
                        record=hub.json_read_safe(root/'orders'/(oid+'.json'),{}) or {}
                        last=steps.get(record.get("last_code_step"))
                        if last is None:
                            last=max(fixes)[1] if fixes else steps['author']
                        writer=group.get(last['job_id'],{})
                        reviewer=group.get(review.get('job_id'),{})
                        if (review.get('verdict')!='PASS' or not reviewer.get('agent')
                                or reviewer['agent']==writer.get('agent')):
                            verdict='INDEPENDENT_REVIEW_REQUIRED'
                        elif writer.get('tests')!='PASS':
                            verdict='TESTS_REQUIRED'
                        elif not writer.get('head') or writer.get('head')!=reviewer.get('base'):
                            verdict='REVIEW_REVISION_MISMATCH'
                    out['orders'][oid]=verdict
                except (OSError,KeyError,ValueError,TypeError):
                    out['orders'][oid]='missing_order'
            if out['result']!='running':
                out['result']='needs_review'
                if all(v=='READY_FOR_HUMAN_ACCEPTANCE' for v in out['orders'].values()) and not out.get('missing') and all(
                        x['order'] in orders and x['column'] in ('delivered','review') for x in cards):
                    out['result']='ready_for_owner'
        if target.startswith('pl-') and not cards and enabled(root):
            out['result']='missing_evidence'
    return out


def attach(root,target,hub,out):
    if enabled(root):
        try:
            view=report(root,target,hub)
            out['kanban']={k:v for k,v in view.items() if k!='cards'}
            out['kanban']['card_count']=len(view['cards'])
        except Exception as exc:
            out['kanban']={'result':'unavailable','reason':type(exc).__name__}
    return out


def main(argv,hub):
    p=argparse.ArgumentParser()
    p.add_argument('target',nargs='?')
    p.add_argument('--root',type=Path,default=hub.DEFAULT_ROOT)
    a=p.parse_args(argv)
    print(json.dumps(report(a.root,a.target,hub),ensure_ascii=False))
