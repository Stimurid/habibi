import unittest
from population_generations import fitness
from population_pilot import F
from population_experts import gym_check
from pathlib import Path
import os

class TestSelection(unittest.TestCase):
    def test_no_win_by_cheap_failure(self):
        a={"pass":1,"tokens":1500,"forecast":.2}
        b={"pass":0,"tokens":1,"forecast":0}
        self.assertGreater(fitness([b],a),fitness([b],b))

    def test_calibration_then_cost(self):
        a={"pass":1,"tokens":3000,"forecast":.9}
        b=dict(a,tokens=30,forecast=.8)
        self.assertGreater(fitness([],a),fitness([],b))
        self.assertGreater(fitness([],dict(a,tokens=10)),fitness([],a))
        self.assertLess(F["prediction"]([(.7,.95,0)]),0)

    @unittest.skipUnless(os.environ.get("GYMNASIUM_ROOT"),"requires pinned Gymnasium checkout")
    def test_claims(self):
        g=Path(os.environ["GYMNASIUM_ROOT"])
        s="Достаточно длинная строка с проверяемым свидетельством."
        for xs in ([],[s,s],["Вымышленный фрагмент"]):
            self.assertFalse(gym_check(g,xs,s)["valid"])
        self.assertTrue(gym_check(g,[s],s)["valid"])
