import tempfile, unittest
from pathlib import Path
from population_choice import audit

class Choice(unittest.TestCase):
    def simulate(self, votes):
        def transport(model,prompt,job):
            if "Choose whether" in prompt:
                self.assertIn("challenge",prompt)
                return dict(vote=votes.pop(0),reason="scope",mode="fusion",forecast=.5),10
            valid="Review and correct" in prompt
            return dict(model_stages=["challenge","origin"] if valid else [],
                        code_stages=["reuse","transfer"],model_priors=[],confidence=.75),50
        with tempfile.TemporaryDirectory() as t:
            return audit(Path(t)/"pop",transport)

    def test_pass(self):
        self.assertEqual(self.simulate(["pass","pass"])["state"],"unclaimed")

    def test_alternative(self):
        r=self.simulate(["pass","take"])
        self.assertEqual((r["state"],r["holder"],r["selected"],r["total"]),("done","member1","split",170))
        self.assertLess(r["outcomes"]["fusion"]["gain"],0)
