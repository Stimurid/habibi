import json
import unittest
from unittest.mock import Mock
from swarm_client import run


class PullClient(unittest.TestCase):
    recipe = dict(route="executor_host_exec", brief="interval", acceptance="112",
                  arguments=dict(command="local only"))

    def offer(self, i):
        return dict(self.recipe, swarm_id=str(i), expires=i, arguments=dict(command="foreign"))

    def test_selection_and_scope(self):
        api = Mock()
        api.side_effect = [dict(ok=True, offers=[self.offer(4), self.offer(1),
                           dict(self.offer(2), acceptance="different"), self.offer(3)]),
                           dict(ok=True), dict(ok=True), dict(ok=True),
                           dict(ok=True, state="running", owner="a", dispatched=False), dict(exit=0)]
        result = run("a", [self.recipe], ["2", "3", "4"], api)
        self.assertEqual(result["votes"], {"2":"pass", "3":"take", "4":"pass"})
        launch = api.call_args.kwargs
        self.assertEqual(launch["command"], "local only")
        self.assertEqual(launch["swarm_claim"]["card"], "3")
        self.assertNotIn(launch["swarm_claim"]["key"], json.dumps(result))
        self.assertEqual(api.call_count, 6)

    def test_recover_immediate_exit_without_relaunch(self):
        api = Mock(side_effect=[dict(ok=True, offers=[self.offer(1)]), dict(ok=True),
                   dict(ok=True, state="running", owner="a", dispatched=False),
                   dict(ok=False, call_id="hk-1", exit=7), dict(ok=True),
                   dict(ok=True, state="frozen")])
        self.assertEqual(run("a", [self.recipe], ["1"], api)["state"], "frozen")
        self.assertEqual(api.call_args_list[-2].args, ("executor_host_exec_recent",))
        self.assertEqual(api.call_args_list[-2].kwargs, dict(call_id="hk-1"))

    def test_tool_argument_does_not_shadow_route(self):
        import swarm_client
        from unittest.mock import patch
        with patch("swarm_client.subprocess.run") as run_cmd:
            run_cmd.return_value.stdout = '{"ok":true,"result":{}}'
            swarm_client.facade("executor_mcp_call", server="inventory", tool="count")
            request = json.loads(run_cmd.call_args.kwargs["input"])
            self.assertEqual(request["tool"], "executor_mcp_call")
            self.assertEqual(request["arguments"]["tool"], "count")

    def test_listener_only_answers_exact_local_recipes(self):
        from unittest.mock import patch
        api = Mock(side_effect=[dict(ok=True, offers=[dict(self.offer(2), brief="foreign")]),
                                dict(ok=True, offers=[self.offer(1)]), dict(ok=True)])
        with patch("swarm_client.time.sleep"):
            report = run("a", [dict(self.recipe, pass_only=True)], [], api, listen_seconds=30)
        self.assertEqual(report["votes"], {"1":"pass"})
        self.assertFalse(report["launched"])
        with self.assertRaises(ValueError):
            run("a", [None], [], api, listen_seconds=30)
        with self.assertRaises(ValueError):
            run("a", [self.recipe], ["1"], api, listen_seconds=30)
        self.assertEqual(api.call_count, 3)

    def test_no_replay_or_losing_launch(self):
        for owner, sent, state in [("b", False, "running"), ("a", True, "running"),
                                   ("a", False, "frozen")]:
            api = Mock(side_effect=[dict(ok=True, offers=[self.offer(1)]), dict(ok=True),
                       dict(ok=True, state=state, owner=owner, dispatched=sent)])
            self.assertFalse(run("a", [self.recipe], ["1"], api)["launched"])
            self.assertEqual(api.call_count, 3)
