import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import tempfile
import unittest
from pathlib import Path

import executor


class VerifyOnlyRetryGate(unittest.TestCase):
    def _folder(self, text):
        d = Path(tempfile.mkdtemp())
        (d / "stdout.log").write_text(text, encoding="utf-8")
        return d

    DIAG = {"class": "no_code_deliverable"}

    def test_run_ci_report_is_not_retried(self):
        f = self._folder("report line\n" * 200)
        spec = {"purpose": "Run the five-stage Hub CI from the pinned base; independently review that SHA."}
        self.assertTrue(executor.verify_only_report_delivered(spec, f, self.DIAG))

    def test_short_answer_still_retried(self):
        f = self._folder("ok")
        spec = {"purpose": "Run the CI"}
        self.assertFalse(executor.verify_only_report_delivered(spec, f, self.DIAG))

    def test_implement_purpose_still_retried(self):
        f = self._folder("x" * 5000)
        spec = {"purpose": "Implement the scratch-dir fix in pipeline.py"}
        self.assertFalse(executor.verify_only_report_delivered(spec, f, self.DIAG))

    def test_other_classes_untouched(self):
        f = self._folder("x" * 5000)
        spec = {"purpose": "Run the CI"}
        self.assertFalse(executor.verify_only_report_delivered(spec, f, {"class": "timeout"}))


if __name__ == "__main__":
    unittest.main()
