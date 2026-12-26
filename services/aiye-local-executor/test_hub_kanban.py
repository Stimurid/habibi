import json

import executor as hub
import hub_kanban as k


def put(folder,name,obj):
    folder.mkdir(parents=True,exist_ok=True)
    (folder/(name+'.json')).write_text(json.dumps(obj),encoding='utf8')


def test_adopt_join_retry_and_rollback(tmp_path,monkeypatch):
    root=tmp_path
    monkeypatch.setattr(k,'REGISTRY',root/'missing')
    a,b,c,d=['jx-'+str(n)*12 for n in range(4)]
    for jid,spec in [(a,{'mode':'code'}),(b,{'agent':'two'}),(c,{'after':a,'also_after':[b]}),(d,{'retry_of':a})]:
        folder=root/'jobs'/jid
        put(folder,'spec',dict(spec,kind='reasoning'))
        put(folder,'status',dict(state='RUNNING'))
    k.reconcile(root,{a,b,c,d},hub)
    assert len(k.report(root,c,hub)['cards'])==4
    assert k.sync(root,c,hub)['route']=='join'
    assert k.sync(root,d,hub)['goal']==a
    assert k.sync(root,a,hub)['registry']=='unavailable'
    (root/'swarm-v2.off').touch()
    assert k.observe(root,a,hub) is None
    q=[(0,0,3,a,{}),(0,0,5,b,{'role':'review'})]
    assert k.dispatch(root,q,hub)==q
    (root/'swarm-v2.off').unlink()
    assert k.dispatch(root,q,hub)[0][3]==b
    assert len(k.sync(root,a,hub)['history'])==1


def test_receipts_and_feedback(tmp_path,monkeypatch):
    monkeypatch.setattr(k,'REGISTRY',tmp_path/'missing')
    for n in range(2):
        jid='jx-'+str(n)*12
        folder=tmp_path/'jobs'/jid
        put(folder,'spec',dict(agent='one'))
        put(folder,'status',dict(state='FAILED'))
        k.sync(tmp_path,jid,hub)
    candidates=[(0,dict(agent=x,model='m')) for x in ('one','two')]
    assert k.preference(tmp_path,{},candidates)==candidates[::-1]
    put(folder,'status',dict(state='SUCCEEDED'))
    assert k.sync(tmp_path,jid,hub)['column']=='missing_receipt'
    put(folder,'receipt',dict(state='SUCCEEDED',job_id=jid))
    assert k.sync(tmp_path,jid,hub)['column']=='verify_artifact'
    (folder/'stdout.log').write_text('{}')
    put(folder,'spec',dict(agent='one',kind='indago-hunt'))
    assert k.sync(tmp_path,jid,hub)['column']=='verify_sources'
    assert k.preference(tmp_path,{'kind':'reasoning'},candidates)==candidates


def test_order_gate(tmp_path,monkeypatch):
    import pipeline
    monkeypatch.setattr(k,'REGISTRY',tmp_path/'missing')
    oid='od-123456789abc'
    jobs=dict(author='jx-111111111111',review='jx-222222222222')
    put(tmp_path/'orders',oid,dict(jobs=jobs))
    steps={}
    for role,jid in jobs.items():
        folder=tmp_path/'jobs'/jid
        put(folder,'spec',dict(order_id=oid,role=role,agent=role,mode='code' if role=='author' else 'audit'))
        put(folder,'status',dict(state='SUCCEEDED'))
        put(folder,'receipt',dict(state='SUCCEEDED',job_id=jid,tests=dict(verdict='PASS'),git_head='v2',base_sha='v2'))
        (folder/'stdout.log').write_text('answer')
        steps[role]=dict(job_id=jid)
    monkeypatch.setattr(pipeline,'order_status',lambda *a:dict(verdict='READY_FOR_HUMAN_ACCEPTANCE',steps=steps))
    assert k.report(tmp_path,oid,hub)['result']=='needs_review'
    steps['review']['verdict']='PASS'
    assert k.report(tmp_path,oid,hub)['result']=='ready_for_owner'
    put(folder,'receipt',dict(state='SUCCEEDED',job_id=jid,base_sha='v1'))
    assert k.report(tmp_path,oid,hub)['orders'][oid]=='REVIEW_REVISION_MISMATCH'
    put(folder,'receipt',dict(state='SUCCEEDED',job_id=jid,tests=dict(verdict='FAIL')))
    assert k.report(tmp_path,oid,hub)['result']=='needs_review'


def test_plan_redirect_and_cycle(tmp_path,monkeypatch):
    import plan
    monkeypatch.setattr(k,'REGISTRY',tmp_path/'missing')
    oid='od-123456789abc'
    pid='pl-123456789abc'
    jid='jx-123456789abc'
    put(tmp_path/'orders',oid,dict(diverted_to_plan=pid))
    put(tmp_path/'plans',pid,dict(planner_job=jid))
    put(tmp_path/'jobs'/jid,'spec',dict(order_id=pid,step_id='planner'))
    put(tmp_path/'jobs'/jid,'status',dict(state='FAILED'))
    monkeypatch.setattr(plan,'status',lambda *a:dict(verdict='PLAN_INVALID'))
    out=k.report(tmp_path,oid,hub)
    assert out['orders'][pid]=='PLAN_INVALID' and out['result']=='needs_review'
    put(tmp_path/'orders',oid,dict(fallback_order_id=oid))
    assert k.report(tmp_path,oid,hub)['result']=='invalid_continuation'
