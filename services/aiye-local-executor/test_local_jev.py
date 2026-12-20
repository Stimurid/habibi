import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from unittest.mock import patch

import job_tools
import local_jev as lj


class RequestTests(unittest.TestCase):
    def _args(self, **kw):
        import argparse
        base = dict(request=None, state="text", question=None, choice=None, noul=None, model="ettin-1b-int8", list=False)
        return argparse.Namespace(**{**base, **kw})

    def test_choice_and_noul_build_a_wire_request(self):
        r = lj.build_request(self._args(question="Which team?", choice=["billing=payments", "sales"], noul="Is data lost?"))
        self.assertEqual(r["questions"]["choice"]["criteria"], {"billing": "payments", "sales": None})
        self.assertEqual(r["questions"]["noul"], {"type": "noul", "instructions": "Is data lost?"})

    def test_no_question_is_refused(self):
        with self.assertRaises(SystemExit):
            lj.build_request(self._args())

    def test_a_missing_install_fails_with_a_clear_code_not_a_crash(self):
        with patch.object(lj, "installed", return_value=False):
            with self.assertRaisesRegex(SystemExit, "LOCAL_JEV_UNAVAILABLE"):
                lj.decide("ettin-1b-int8", {"state": "x", "questions": {}})

    def test_unknown_model_is_refused(self):
        with self.assertRaisesRegex(SystemExit, "unknown model"):
            lj.decide("nope", {})

    def test_the_hub_registers_it_as_a_flag_attached_cli_tool(self):
        e = job_tools.registry()["local-jev"]
        self.assertEqual((e["type"], e["attach"]), ("cli", "flag"))


if __name__ == "__main__":
    unittest.main()
