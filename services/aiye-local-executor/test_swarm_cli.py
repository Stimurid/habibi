from pathlib import Path
import tempfile, unittest, json
from unittest.mock import Mock
from swarm_cli import Board,dispatch,sync,backoff

class TestBridge(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root=Path(td.name)
        self.b=Board(self.root/'pilot')
        self.h=Mock()
        self.h.submit.side_effect=lambda root,req,**kw:kw['external_job_id']
        self.h.job_dir.side_effect=lambda root,jid:root/jid
        self.h.json_read.side_effect=lambda path:json.loads(path.read_text())
        budget=dict(max_tokens=4000,max_seconds=600,max_rounds=2)
        self.b.init('test','pilot',budget)
        c=self.b.add(dict(id='R1',title='read',scope=['a'],recipe='research',sprint='S1',
            acceptance='citation',budget=budget,size='S'))
        self.rev=c['revision']

    def start(self):
        return dispatch(self.b,'R1',self.rev,'local','task',self.h,self.root)

    def test_restart(self):
        jid=self.start()
        d=self.root/jid
        d.mkdir()
        (d/'published.json').write_text('{}')
        b=Board(self.b.root)
        self.assertEqual(sync(b,'R1',self.h,self.root),'pending')
        (d/'stdout.log').write_text('result\nSWARM_MSG v1 | card=R1 | kind=done | ok')
        r=dict(job_id=jid,agent='local',state='SUCCEEDED',tokens={'input':3,'output':2},
               started_at='2026-12-24T18:00:00Z',ended_at='2026-12-24T18:00:04Z')
        (d/'receipt.json').write_text(json.dumps(r))
        for i in range(2):
            self.assertEqual(sync(b,'R1',self.h,self.root),'review')
        self.assertEqual(b.snapshot()['tokens'],5)
        self.assertEqual(self.h.submit.call_count,1)
        self.assertEqual(b.snapshot()['notes'][-1]['text'],'ok')

    def test_lost_ack(self):
        self.h.submit.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.start()
        self.assertEqual(sync(self.b,'R1',self.h,self.root),'verify dispatch')
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.h.submit.call_count,1)

    def test_budget(self):
        self.assertEqual([backoff(i,True) for i in range(5)],[60,300,600,1200,1200])
        with self.assertRaises(ValueError):
            dispatch(self.b,'R1',self.rev,'auto','task',self.h,self.root)
        self.h.submit.assert_not_called()

    def test_rejected_intake(self):
        self.h.submit.side_effect=ValueError('TICKET_REQUIRED: rejected')
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.h.submit.call_args.args[1]['ticket'],'SWARM-KANBAN-V1-001')
        self.assertEqual(self.b.snapshot()['cards']['R1']['state'],'rework')
        self.assertEqual(self.b.snapshot()['tokens'],0)

    def test_corpus_only(self):
        dispatch(self.b,'R1',self.rev,'tyumgu','fixed evidence',self.h,self.root)
        self.assertTrue(self.h.submit.call_args.args[1]['direct'])

    def test_qwen_is_opt_in(self):
        import direct
        spec=dict(kind='reasoning',model='local/qwen4-35b-a3b')
        self.assertFalse(direct.eligible('local','audit',spec))
        spec['external_transport']='SWARM'
        self.assertTrue(direct.eligible('local','audit',spec))
        self.assertFalse(direct.eligible('local','code',spec))
        self.assertFalse(direct.eligible('local','audit',dict(spec,tools=['drive'])))
        self.assertFalse(direct.eligible('local','audit',dict(spec,repo='repo')))

    def test_no_unbound_swarm_retry(self):
        import executor
        from unittest.mock import patch
        for spec in [dict(external_transport='SWARM'),dict(kind='indago-hunt',ticket='INDAGO-SWARM-HUNT-001')]:
            with patch.object(executor,'event') as emit, patch.object(executor,'submit') as submit:
                self.assertIsNone(executor.autorepair(self.root,'jx-012345678901',self.root,spec,{'class':'agent_error'}))
                self.assertEqual(emit.call_args.kwargs['reason_code'],'swarm_keeper_owns_retry')
                submit.assert_not_called()
