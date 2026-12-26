import json, unittest
from pathlib import Path
import population_pilot as p

class Replay(unittest.TestCase):
    def test_sealed_waves(self):
        path=Path(__file__).resolve().parents[2]/"docs/swarm/pilot26.jsonl"
        prev="0"
        seeds={}
        born=set()
        reviewed=[]
        rules={}
        tokens=0
        for line in path.read_text(encoding="utf8").splitlines():
            e=json.loads(line)
            self.assertEqual(e["prev"],prev)
            prev=p.digest(e)
            k=e["kind"]
            s=e.get("stage")
            if k=="birth":
                self.assertNotIn(e["agent"],born)
                self.assertTrue(set(e["parents"])<=born)
                born.add(e["agent"])
            if k=="response": tokens+=e["tokens"]
            if k=="forecast": seeds[s]=e["seed_commit"]
            if k=="revision": rules[s]=e["method"]
            if k=="audit":
                self.assertEqual(seeds[s],p.digest(e["seed"]))
                cases=list(p.suite(e["seed"],s in ("challenge","reuse")))
                self.assertEqual(p.score(rules[s],cases),1)
                if s=="reuse": self.assertEqual(p.score(rules["origin"],cases),0)
            if k=="review":
                self.assertEqual(e["state"],"done")
                reviewed.append(s)
        self.assertEqual(reviewed,["origin","transfer","challenge","reuse"])
        self.assertEqual((e["kind"],e["agents"],e["tokens"]),("result",len(born),tokens))
        self.assertEqual(rules["origin"],rules["transfer"])
        self.assertEqual(rules["challenge"],rules["reuse"])
        for choices in ([e["old"],e["new"]],[e["new"],e["old"]]):
            self.assertEqual(p.receive(dict(choices=choices,probe=e["probe"],expected=2)),e["new"])

    def test_fail_closed(self):
        m=dict(keys=["job"],filter="done")
        with self.assertRaises(ValueError):
            p.receive(dict(choices=[m,m],probe=[[0,0,0,"done"]],expected=1))
        with self.assertRaises(ValueError):
            p.count([],dict(keys=["not-a-field"],filter="all"))
        with self.assertRaises(ValueError):
            p.infer("other","", "invalid")
