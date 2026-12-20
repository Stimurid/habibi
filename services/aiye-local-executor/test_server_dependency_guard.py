import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from unittest.mock import patch
import server_dependency_guard as g


class ServerGuard(unittest.TestCase):
    @patch.object(g, "forbidden", return_value={"test-laptop", "192.0.2.42"})
    def test_recheck(self, _):
        for name in ("test-laptop", "TEST-LAPTOP.", "ssh://user@test-laptop.domain:22",
                     "http://192.0.2.42:8080", "user@test-laptop"):
            for spec in ({"fallback_host": name}, {"operation": "deploy", "target": name},
                         {"params": {"relay_host": name}},
                         {"server_plan": {"primary": "server", "fallback": [name]}}):
                with self.assertRaisesRegex(ValueError, "BLOCKED"):
                    g.check(spec)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            g.check({}, "server_hosts: server, test-laptop")
        self.assertTrue(g.check({"operation": "deploy", "host": "server"}))
        self.assertEqual(g.check({}, "Audit test-laptop without deploying"), {})

    def test_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "REQUIRED"):
            g.check({"operation": "deploy"})
        with patch("pathlib.Path.read_text", return_value="{}"):
            with self.assertRaisesRegex(ValueError, "UNAVAILABLE"):
                g.check({"server_host": "server"})
