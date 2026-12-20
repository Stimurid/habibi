import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import agent_hub_server as S  # noqa: E402
import host_relay_hub_tools as H  # noqa: E402

HERE = Path(__file__).resolve().parent


class AgentTransportTests(unittest.TestCase):
    def setUp(self):
        # per-test fixture (not setUpClass): the hermetic wrapper only covers TestCase.run
        td = tempfile.TemporaryDirectory(prefix="agent-test-")
        self.addCleanup(td.cleanup)
        self.tmp = TMP = Path(td.name)
        for p in (mock.patch.object(S, "SPOOL", TMP / "spool"), mock.patch.object(S, "TOKENS", TMP / "tokens.json")):
            p.start()
            self.addCleanup(p.stop)
        self.data = TMP / "data"; self.data.mkdir()
        (self.data / "a.txt").write_text("hello agent", encoding="utf-8")
        (self.data / "token.txt").write_text("nope", encoding="utf-8")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        tokfile = S.make_token("agent-test")
        cfg = TMP / "agent.json"
        cfg.write_text(json.dumps({"roots": [str(self.data)], "run": {"echo": f'"{sys.executable}" -c "print(42)"'}}), encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, str(HERE / "host_agent.py"), "--hub", f"http://127.0.0.1:{self.srv.server_port}",
                                      "--name", "agent-test", "--token-file", str(tokfile), "--config", str(cfg)],
                                     stderr=subprocess.DEVNULL)
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.kill)
        for p in (mock.patch.object(H, "_config", return_value={"agent-test": {
                "transport": "agent", "os": "windows", "roots": [str(self.data)], "run": {"echo": "", "evil": ""}}}),
                  mock.patch.object(H, "_audit")):
            p.start()
            self.addCleanup(p.stop)

    def test_status_read_run(self):
        self.assertTrue(H.host_status("agent-test")["ok"])
        r = H.host_read("agent-test", str(self.data / "a.txt"))
        self.assertEqual(r["content"], "hello agent")
        self.assertTrue(H.host_run("agent-test", "echo")["output"].strip() == "42")

    def test_agent_enforces_its_own_allowlist(self):
        # hub allows "evil" but the agent config does not: the agent must refuse
        self.assertFalse(H.host_run("agent-test", "evil")["ok"])
        r = H.host_read("agent-test", str(self.tmp / "tokens.json"))
        self.assertFalse(r["ok"])

    def test_bad_token_rejected(self):
        import urllib.request, urllib.error
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}/poll", data=b"{}", method="POST",
                                     headers={"X-Agent-Host": "agent-test", "Authorization": "Bearer wrong"})
        with self.assertRaises(urllib.error.HTTPError) as c:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(c.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
