import tempfile,unittest,json
from pathlib import Path
from population_exchange import Peer
from population_pilot import suite,oracle

class Federation(unittest.TestCase):
    def test_offline_transfer(self):
        root=Path(__file__).resolve().parents[2]
        r=json.loads((root/"docs/swarm/pilot26.jsonl").read_text(encoding="utf8").splitlines()[-1])
        with tempfile.TemporaryDirectory() as td:
            a=Peer(Path(td)/"a","one")
            b=Peer(Path(td)/"b","two")
            cases=list(suite(274,True))
            first=a.publish(r["new"],r["probe"])
            second=a.publish(r["old"],r["probe"][:1])
            with self.assertRaisesRegex(ValueError,"gap"): b.import_one("one",second,cases)
            a=Peer(Path(td)/"a","one")
            self.assertEqual(b.sync(a,cases),["adopted","rejected"])
            b=Peer(Path(td)/"b","two")
            for rows in suite(275,True):
                self.assertEqual(b.apply("one",rows),oracle(rows))
            with self.assertRaisesRegex(ValueError,"conflicting"):
                b.import_one("one",dict(first,method=None),cases)
            a.publish()
            self.assertEqual(b.sync(a,cases),["duplicate","duplicate","revoked"])
            self.assertEqual(b.sync(a,cases),["duplicate"]*3)
            with self.assertRaisesRegex(ValueError,"no active"):
                b.apply("one",cases[0])
