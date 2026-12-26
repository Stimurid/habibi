"""Opt-in swarm CLI. No hook on normal jobs. Durable job binding precedes submit."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import time

from swarm_board import Board, ident, require, atomic, dump, validate_sprint


def dispatch(board, cid, revision, agent, task, hub, root, ticket="SWARM-KANBAN-V1-001"):
    require(agent in vars(hub).get('PROVIDERS',('local','mai','tyumgu')), 'unknown provider')
    ctx = board.context(cid)
    c = ctx['card']
    require(isinstance(task,str) and 0 < len(task.strip()) <= 24000, 'invalid task')
    plan = board.snapshot()
    remaining = min(c['budget']['max_seconds'] - c['seconds'],
                    plan['budget']['max_seconds'] - plan['seconds'])
    require(remaining >= 60, 'insufficient remaining time')
    seconds = min(int(remaining), 3600)
    prompt = (ctx['anchor'] + '\n' + c['title'] + '\n' + c['acceptance'] + '\n'
              + dump(ctx['notes'][-4:]) + '\n' + task
              + f'\nEnd with SWARM_MSG v1 | card={cid} | kind=done | short summary'
              + ' (or kind=ask with a single question).')
    c = board.claim(cid,revision,agent,seconds+600)
    token = c['fencing_token']
    jid = 'jx-' + hashlib.sha256(token.encode()).hexdigest()[:12]
    req = dict(prompt=prompt, agent=agent, direct=agent in vars(hub).get('FREE_ANSWER_AGENTS',('mai','tyumgu')), mode='audit', kind='reasoning',
               ticket=ticket, max_seconds=seconds, max_turns=1, purpose='swarm:'+board.root.name+':'+cid)
    digest = hashlib.sha256(dump(req).encode()).hexdigest()
    # An ambiguous submit stays bound. Never redeliver without a terminal receipt.
    c = board.bind(cid,c['revision'],token,jid)
    try:
        actual = hub.submit(root,req,external_job_id=jid,external_request_sha256=digest,
                            external_transport='SWARM')
    except ValueError as err:
        if not hub.job_dir(root,jid).exists():
            board.receipt(cid,c['revision'],token,dict(id=jid,job_id=jid,status='FAILED',
                          tokens=0,seconds=0,failure_signature='INTAKE:'+str(err).split(':')[0][:80]))
        raise
    require(actual == jid,'unexpected job id')
    return jid


def sync(board, cid, hub, root):
    c = board.snapshot()['cards'][cid]
    if c['state'] != 'running':
        return c['state']
    jid = c['job_id']
    require(jid,'unbound claim: inspect lease')
    folder = hub.job_dir(root,jid)
    if not (folder/'receipt.json').is_file():
        return 'pending' if (folder/'published.json').is_file() else 'verify dispatch'
    r = hub.json_read(folder/'receipt.json')
    require(r['job_id']==jid and r['agent']==c['owner'],'wrong receipt')
    state = r['state']
    require(state in ('SUCCEEDED','FAILED','CANCELLED','TIMED_OUT','NEEDS_INPUT','TIMEOUT','INTERRUPTED'), 'unknown state')
    output = folder/'stdout.log'
    body = output.read_text(encoding='utf8',errors='replace').strip() if output.exists() else ''
    usage = r.get('tokens') or {}
    measured = sum(int(usage.get(k) or 0) for k in ('input','output','cache'))
    elapsed = (datetime.fromisoformat(r['ended_at'])-datetime.fromisoformat(r['started_at'])).total_seconds()
    artifact = ''
    if body and any(x.strip() and not x.startswith('SWARM_MSG') for x in body.splitlines()):
        artifact = 'hub:'+jid+'/stdout.log#sha256='+hashlib.sha256(output.read_bytes()).hexdigest()
    data = dict(id=jid,job_id=jid,status=state if state in ('SUCCEEDED','NEEDS_INPUT') else 'FAILED',
                artifact=artifact, output=body, ref='hub:'+jid+'/receipt.json',
                tokens=measured or c['budget']['max_tokens'],usage_estimated=not measured,
                seconds=elapsed, model=r.get('model'),branch=r.get('git_branch'),
                truncated=bool(r.get('limit_hit') or r.get('missing_outputs')),
                failure_signature=r.get('error_class') or state)
    if board.clock() >= c['lease_until']:
        out = board.reconcile(cid,c['revision'],data)
    else:
        out = board.receipt(cid,c['revision'],c['fencing_token'],data)
    return out['state']


def backoff(unchanged,active):
    return 60 if unchanged==0 else min(1200,300*2**min(2,unchanged-1)) if active else 1200


def main(argv=None,hub=None):
    p=argparse.ArgumentParser(prog='aiye-exec swarm')
    p.add_argument('action',choices='board watch init add offer collect dispatch sync answer freeze thaw review result'.split())
    p.add_argument('goal')
    p.add_argument('card',nargs='?')
    p.add_argument('--revision',type=int)
    p.add_argument('--ticket',default='SWARM-KANBAN-V1-001')
    p.add_argument('--agent',default='local')
    p.add_argument('--file',type=Path)
    p.add_argument('--text')
    p.add_argument('--cycles',type=int,default=1)
    a=p.parse_args(argv)
    b=Board(Path(__file__).resolve().parents[2]/'docs'/'swarm'/ident(a.goal))
    op=a.action
    value=a.file.read_text(encoding='utf-8-sig') if a.file else a.text
    if op in ('dispatch','sync','offer','collect') and hub is None:
        import executor as hub
    if op in ('board','watch'):
        prev=None
        waits=0
        for i in range(a.cycles if op=='watch' else 1):
            d=b.snapshot()
            if d['revision']!=prev:
                print((b.root/'board.md').read_text(encoding='utf8'),end='',flush=True)
                waits=0
            else:
                waits+=1
            prev=d['revision']
            if i+1<a.cycles and op=='watch':
                time.sleep(backoff(waits,any(x['state']=='running' for x in d['cards'].values())))
        return
    if op=='init':
        spec=json.loads(value)
        problem=validate_sprint(spec.pop('problem'))
        sprint=ident(spec.pop('sprint'))
        require(problem['budget']==spec['budget'],'budget mismatch')
        b.init(**spec)
        atomic(b.root/'sprints'/sprint/'PROBLEM.md', '# '+sprint+'\n\n'+dump(problem)+'\n')
    elif op=='add':
        b.add(json.loads(value))
    elif op=='result':
        doc=validate_sprint(json.loads(value),'RESULT')
        sprint=ident(a.card)
        cards=[c for c in b.snapshot()['cards'].values() if c['sprint']==sprint]
        require(cards and all(c['state']=='done' for c in cards),'open cards')
        atomic(b.root/'sprints'/sprint/'RESULT.md','\n\n'.join('## '+k+'\n\n'+doc[k] for k in
              ('problem','result','gaps','decisions','cost'))+'\n')
    elif op in ('offer','collect'):
        import swarm_pull
        require(1 <= a.cycles <= 360, 'cycles must be 1..360')
        for i in range(a.cycles):
            result = swarm_pull.advance(b,a.card,hub,hub.DEFAULT_ROOT,i==0 and op=='offer')
            print(result,flush=True)
            if not ((isinstance(result,dict) and 'waiting' in result) or
                    isinstance(result,str) and (result.startswith('jx-') or result=='pending')):
                break
            if i+1 < a.cycles:
                time.sleep(5)
    elif op=='sync':
        for cid in ([a.card] if a.card else list(b.snapshot()['cards'])):
            print(cid,sync(b,cid,hub,hub.DEFAULT_ROOT))
    elif op=='dispatch':
        print(dispatch(b,a.card,a.revision,a.agent,value,hub,hub.DEFAULT_ROOT,a.ticket))
    elif op=='review':
        b.review(a.card,a.revision,**json.loads(value))
    elif op=='thaw':
        b.thaw(a.card,a.revision)
    else:
        getattr(b,op)(a.card,a.revision,value)


if __name__=='__main__':
    main()
