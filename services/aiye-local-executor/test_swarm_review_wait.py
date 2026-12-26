import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import swarm_native


class SwarmReviewWaitTest(unittest.TestCase):
    def test_gate_holds_for_queued_predecessor_then_fails_when_cancelled(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "swarm-live" / "jx-222222222222"
            parent = folder.parent / "jx-111111111111"
            folder.mkdir(parents=True)
            parent.mkdir()
            (parent / "request.json").write_text("{}", encoding="utf8")
            (folder / "prompt.txt").write_text("review", encoding="utf8")
            spec = {"swarm_call": {
                "wait_for": [parent.name],
                "created": time.time(),
                "original": {"role": "review"},
            }}
            hub = Mock()
            hub.kanban.enabled.return_value = True

            self.assertIsNone(swarm_native.gate(root, folder, spec, hub))
            (parent / "decision.json").write_text('{"state":"CANCELLED"}', encoding="utf8")
            with self.assertRaises(ValueError) as ctx:
                swarm_native.gate(root, folder, spec, hub)
            self.assertIn("predecessor admission failed", str(ctx.exception))
            hub.submit.assert_not_called()


    def test_join_waits_for_both_authors_and_excludes_each_before_inviting(self):
        import json
        from unittest.mock import patch
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            deps=["jx-111111111111","jx-333333333333"]
            folder=root/"swarm-live"/"jx-222222222222"
            folder.mkdir(parents=True)
            (folder/"prompt.txt").write_text("review",encoding="utf8")
            hub=Mock()
            hub.kanban.enabled.return_value=True
            hub.job_dir.side_effect=lambda r,j:r/"jobs"/j
            hub.json_read.side_effect=lambda p:json.loads(p.read_text(encoding="utf8"))
            hub.validate.side_effect=lambda raw,r:dict(raw,max_seconds=300,kind="code-review",mode="audit")
            def request(agent):
                return dict(swarm_call=dict(wait_for=deps,created=time.time(),original=dict(
                    role="review",agent=agent,avoid=["prior"],after=deps[0],also_after=deps[1:])))
            for jid,author in zip(deps,["mai","tyumgu"]):
                parent=root/"swarm-live"/jid
                parent.mkdir()
                (parent/"request.json").write_text("{}",encoding="utf8")
                job=root/"jobs"/jid
                job.mkdir(parents=True)
                (job/"spec.json").write_text(json.dumps(dict(agent=author)),encoding="utf8")
            (root/"jobs"/deps[0]/"published.json").touch()
            self.assertIsNone(swarm_native.gate(root,folder,request("auto"),hub))
            hub.validate.assert_not_called()
            hub.submit.assert_not_called()
            (root/"jobs"/deps[1]/"published.json").touch()
            for author in ("mai","tyumgu"):
                with self.assertRaisesRegex(ValueError,"reviewer must differ"):
                    swarm_native.gate(root,folder,request(author),hub)
            hub.submit.assert_not_called()
            with patch.object(swarm_native,"prepare",return_value=None):
                swarm_native.gate(root,folder,request("auto"),hub)
            hub.submit.assert_called_once()
            raw=hub.submit.call_args.args[1]
            self.assertEqual(set(raw["avoid"]),{"prior","mai","tyumgu"})
            self.assertEqual(raw["after"],deps[0])
            self.assertEqual(raw["also_after"],deps[1:])


    def test_single_independent_volunteer_only_after_exclusion(self):
        from unittest.mock import patch
        from swarm_board import Board
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            hub=Mock(PROVIDERS=["mai","tyumgu"], FREE_ANSWER_AGENTS=["mai","tyumgu"])
            hub.validate.side_effect=lambda raw,r:raw
            hub.is_model_blocked.return_value=False
            hub.budget.assess.return_value.state="green"
            hub.budget.EXHAUSTED="exhausted"
            raw=dict(agent="auto",order_id="pl-test",mode="audit",role="review",kind="code-review",
                     swarm_pool=["mai","tyumgu"],avoid=["tyumgu"],prompt="review",max_seconds=180)
            with patch.object(swarm_native,"available",return_value=["mai","tyumgu"]):
                self.assertIsNone(swarm_native.prepare(root,raw,raw,hub))
                raw["after"]="jx-111111111111"
                self.assertEqual(swarm_native.prepare(root,raw,raw,hub)["pool"],["mai"])
                raw["avoid"].append("mai")
                self.assertIsNone(swarm_native.prepare(root,raw,raw,hub))
            b=Board(root/"swarm-live"/"jx-222222222222")
            budget=dict(max_tokens=16000,max_seconds=300,max_rounds=1)
            b.init("verify","verify",budget)
            c=b.add(dict(id="work",title="check",scope=["a"],size="S",sprint="native",
                         acceptance="verify",recipe="independent-review",budget=budget))
            c=b.publish("work",c["revision"],{"mai":"job"})
            c=b.respond("work",c["revision"],"mai","job",dict(kind="take",text="verify"),1,1)
            self.assertEqual(b.volunteer(c),"mai")


if __name__ == "__main__":
    unittest.main()
