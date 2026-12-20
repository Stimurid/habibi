"""The chat that sent a job is recorded on the job: allow-listed env only, inherited by sub-tasks and retries, never guessed."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import callerinfo as ci  # noqa: E402
import executor as ex  # noqa: E402


class CaptureTests(unittest.TestCase):
    def test_reads_only_the_allow_listed_variables_and_never_the_token(self):
        env = {"CLAUDE_CODE_SESSION_ID": "ba911a52-cd89-4f09", "CLAUDE_CODE_HOST_SESSION_ID": "local_84daa340", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
               "CLAUDE_CODE_MESSAGING_TOKEN": "SECRET-TOKEN", "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\x", "PATH": "x"}
        c = ci.capture(env, cwd="C:/work")
        self.assertEqual((c["kind"], c["session_id"], c["host_session"], c["entrypoint"], c["cwd"]),
                         ("claude_code", "ba911a52-cd89-4f09", "local_84daa340", "claude-desktop", "C:/work"))
        self.assertNotIn("SECRET-TOKEN", repr(c))

    def test_no_known_variable_means_unknown_not_a_guess(self):
        self.assertIsNone(ci.capture({"PATH": "x", "USERNAME": "u"}))

    def test_odd_values_are_dropped_and_a_label_is_kept(self):
        c = ci.capture({"CLAUDE_CODE_SESSION_ID": "bad value; rm -rf", "AIYE_CALLER_LABEL": "chat\x00 Гестия"}, cwd="C:/w")
        self.assertNotIn("session_id", c)
        self.assertEqual(c["label"], "chat  Гестия")

    def test_clean_keeps_known_keys_only(self):
        self.assertEqual(ci.clean({"kind": "claude_code", "session_id": "abc-1", "token": "x", "kind2": "y"}), {"kind": "claude_code", "session_id": "abc-1"})
        self.assertIsNone(ci.clean({"kind": "weird"}))
        self.assertIsNone(ci.clean("text"))


class SubmitRecordsCallerTests(ExecBase):
    def spec_of(self, jid):
        return ex.json_read(ex.job_dir(self.root, jid) / "spec.json")

    def test_submit_stores_the_calling_chat_and_the_chat_flag_names_it(self):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sess-123"}, clear=False):
            os.environ.pop("AIYE_EXEC_JOB_ID", None)
            jid = ex.submit(self.root, self.spec(chat="Хаб-чат"))
        c = self.spec_of(jid)["caller"]
        self.assertEqual((c["kind"], c["session_id"], c["label"]), ("claude_code", "sess-123", "Хаб-чат"))

    def test_hub_made_job_without_a_caller_is_marked_internal(self):
        jid = ex.submit(self.root, self.spec(), internal=True)
        self.assertEqual(self.spec_of(jid)["caller"], {"kind": "hub_internal"})

    def test_internal_job_keeps_the_caller_it_was_given(self):
        jid = ex.submit(self.root, self.spec(caller={"kind": "claude_code", "session_id": "keep-me"}), internal=True)
        self.assertEqual(self.spec_of(jid)["caller"]["session_id"], "keep-me")


if __name__ == "__main__":
    unittest.main()
