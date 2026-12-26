"""bug-01MAAK1P0GDRGT0R18QJPN1D1F: an answer cut at the output cap (finish_reason=length) must not end as exit 0 / SUCCEEDED."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import direct_run


def _reply(finish, text='{"a":1}\n{"b":"cut'):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}], "usage": {"prompt_tokens": 10, "completion_tokens": 4096}}


class TruncatedAnswer(unittest.TestCase):
    def _run(self, finish):
        out, err = io.BytesIO(), io.StringIO()
        class _Out:  # sys.stdout with a .buffer
            buffer = out
        with patch.object(direct_run, "post", return_value=_reply(finish)), \
             patch.object(direct_run, "ROOT", Path(test_support.__file__).parent / "_nonexistent_root"), \
             patch.object(sys, "argv", ["direct_run", "--agent", "openrouter", "--model", "openrouter/x"]), \
             patch.object(sys, "stdin", type("S", (), {"buffer": io.BytesIO(b"hi")})()), \
             patch.object(sys, "stdout", _Out), patch.object(sys, "stderr", err), \
             patch.dict("os.environ", {"OPENROUTER_API_KEY": "k"}):
            rc = direct_run.main()
        return rc, out.getvalue().decode(), err.getvalue()

    def test_length_is_failure_with_partial_kept(self):
        rc, out, err = self._run("length")
        self.assertEqual(rc, 3)
        self.assertIn('"b":"cut', out)
        self.assertIn("OUTPUT_TRUNCATED", err)

    def test_stop_is_success(self):
        rc, _, err = self._run("stop")
        self.assertEqual(rc, 0)
        self.assertNotIn("OUTPUT_TRUNCATED", err)


if __name__ == "__main__":
    unittest.main()
