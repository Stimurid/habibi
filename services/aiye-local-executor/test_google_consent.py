"""Owner widget Google write-consent: card states, atomic token replacement, no card when the token is fine."""
import test_support  # noqa: F401
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import google_consent as gc


class ConsentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        gc._proc["p"] = None
        gc._check.update(at=0.0, status="unknown", busy=False)
        self._probe = gc.probe_token
        gc.probe_token = lambda *a, **k: self.status
        self.status = "invalid"

    def tearDown(self):
        if gc._proc["p"] is not None:
            gc._proc["p"].kill()
            gc._proc["p"].wait()
        gc.probe_token = self._probe

    def settle(self, cmd):
        gc.start(self.root, cmd=cmd)
        gc._proc["p"].wait(30)
        return gc.state(self.root, verify=lambda: self.status)

    def test_no_card_when_token_ok(self):
        self.status = "ok"
        gc.token_status(force=True)
        self.assertIsNone(gc.card(self.root))

    def test_unknown_network_error_makes_no_card(self):
        self.status = "unknown"
        gc.token_status(force=True)
        self.assertIsNone(gc.card(self.root))

    def test_invalid_token_gives_need_card_with_hint(self):
        gc.token_status(force=True)
        c = gc.card(self.root)
        self.assertEqual((c["id"], c["consent"], c["severity"]), (gc.CARD_ID, "need", "blocks_work"))
        self.assertIn("7 дней", c["why"])
        self.assertIn("In production", c["why"])

    def test_waiting_then_refused_on_close(self):
        gc.token_status(force=True)
        gc.start(self.root, cmd=[sys.executable, "-c", "import time; time.sleep(30)"])
        self.assertEqual(gc.card(self.root)["consent"], "waiting")
        gc.cancel(self.root)
        c = gc.card(self.root)
        self.assertEqual(c["consent"], "refused")
        self.assertIn("не тронут", c["why"])

    def test_nonzero_exit_is_refused_and_card_offers_retry(self):
        gc.token_status(force=True)
        rec = self.settle([sys.executable, "-c", "raise SystemExit(1)"])
        self.assertEqual(rec["state"], "refused")
        self.assertEqual(gc.card(self.root)["consent"], "refused")

    def test_success_verified_gives_done_card(self):
        self.status = "invalid"
        gc.token_status(force=True)
        self.status = "ok"
        rec = self.settle([sys.executable, "-c", "pass"])
        self.assertEqual(rec["state"], "done")
        self.assertEqual(gc.card(self.root)["consent"], "done")

    def test_success_but_refresh_fails_is_refused(self):
        rec = self.settle([sys.executable, "-c", "pass"])
        self.assertEqual(rec["state"], "refused")

    def test_timeout_terminates_and_keeps_old_token(self):
        gc.start(self.root, cmd=[sys.executable, "-c", "import time; time.sleep(30)"])
        rec = json.loads(gc._file(self.root).read_text(encoding="utf-8"))
        rec["started"] = gc._iso(gc._now() - gc.CONSENT_TIMEOUT_S - 5)
        gc._write(self.root, rec)
        self.assertEqual(gc.state(self.root)["state"], "refused")

    def test_lost_handle_after_hub_restart_is_refused(self):
        gc._write(self.root, {"state": "waiting", "started": gc._iso(gc._now() + 3600), "finished": "", "note": ""})   # token file older than the start
        self.assertEqual(gc.state(self.root)["state"], "refused")

    def test_lost_handle_but_token_replaced_and_ok_is_done(self):
        gc._write(self.root, {"state": "waiting", "started": gc._iso(gc._now() - 86400), "finished": "", "note": ""})
        self.status = "ok"
        claimed = []
        orig = gc._claim
        gc._claim = claimed.append
        try:
            rec = gc.state(self.root, verify=lambda: "ok")
        finally:
            gc._claim = orig
        self.assertEqual(rec["state"], "done")
        self.assertEqual(len(claimed), 1)

    def test_consent_write_replaces_token_atomically(self):
        src = (Path(__file__).resolve().parent.parent / "drive-fetch" / "drive_mcp.py").read_text(encoding="utf-8")
        self.assertIn("os.replace(tmp, WRITE_TOKEN_FILE)", src)
        self.assertLess(src.index("flow.run_local_server"), src.index("os.replace(tmp, WRITE_TOKEN_FILE)"))


if __name__ == "__main__":
    unittest.main()
