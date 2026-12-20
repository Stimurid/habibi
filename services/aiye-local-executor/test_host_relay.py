import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest
from unittest import mock

import host_relay_hub_tools as H


class HostRelayTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(H, "_audit"); p.start(); self.addCleanup(p.stop)

    def test_secret_names_refused_without_exec(self):
        with mock.patch.object(H, "_exec") as ex:
            for path in ("/home/x/.ssh/id_ed25519", "C:\a\.env", "/opt/app/token.txt", "/var/log/../../etc/shadow"):
                self.assertFalse(H.host_read("server1", path)["ok"])
            ex.assert_not_called()

    def test_run_only_named_commands(self):
        with mock.patch.object(H, "_exec", return_value=(0, "ok")) as ex:
            self.assertTrue(H.host_run("server1", "uptime")["ok"])
            self.assertFalse(H.host_run("server1", "uptime; rm -rf /")["ok"])
            self.assertFalse(H.host_run("nosuch", "uptime")["ok"])
            self.assertEqual(ex.call_count, 1)

    def test_aorus_alias_is_case_insensitive_and_returns_canonical_host(self):
        with mock.patch.object(H, "_exec", return_value=(0, "ok")) as ex:
            result = H.host_status("AORUS")
        self.assertTrue(result["ok"])
        self.assertEqual(result["host"], "aorustim")
        self.assertEqual(ex.call_count, 1)
        self.assertEqual(H._canonical_host(" аорус "), "aorustim")

    def test_read_maps_exit_markers(self):
        with mock.patch.object(H, "_exec", return_value=(3, "DENIED_OUTSIDE_ROOTS")):
            self.assertEqual(H.host_read("server1", "/etc/hostname")["error"], "outside allowed roots")
        with mock.patch.object(H, "_exec", return_value=(1, "NOT_FOUND\r\n")):
            self.assertEqual(H.host_read("lenovo", r"C:\projects\x")["error"], "not found")

    def test_linux_script_quotes_path(self):
        s = H._linux_read_script("/var/log/a b'; rm -rf /", ["/var/log"], 10)
        self.assertNotIn("a b'; rm", s.replace("'\"'\"'", ""))

    def test_max_bytes_capped(self):
        with mock.patch.object(H, "_exec", return_value=(0, "x")) as ex:
            r = H.host_read("server1", "/var/log/a", 10**9)
            self.assertEqual(r["truncated_at"], H.HARD_MAX_BYTES)
            self.assertIn(f"head -c {H.HARD_MAX_BYTES}", ex.call_args[0][1])

    def test_find_is_read_only_bounded_and_parses_windows_results(self):
        row = '{"path":"C:\\\\projects\\\\x\\\\pantheon.png","name":"pantheon.png","size":123,"modified":"2026-12-10T00:00:00Z"}'
        with mock.patch.object(H, "_exec", return_value=(0, row)) as ex:
            r = H.host_find("aorustim", "pantheon", r"C:\projects", ["PNG", ".webp"], 10**9, 10**9)
        self.assertTrue(r["ok"])
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["files"][0]["name"], "pantheon.png")
        script = ex.call_args[0][1]
        self.assertNotIn("pantheon", script)
        self.assertEqual(r["extensions"], [".png", ".webp"])
        self.assertEqual(r["truncated"], False)

    def test_find_maps_root_refusal_and_hides_secret_like_results(self):
        with mock.patch.object(H, "_exec", return_value=(3, "DENIED_OUTSIDE_ROOTS")):
            r = H.host_find("aorustim", "x", r"C:\Windows")
            self.assertEqual(r["error"], "outside allowed roots")
        rows = "\n".join((
            '{"path":"C:\\\\projects\\\\x\\\\screen.png","name":"screen.png","size":1,"modified":"x"}',
            '{"path":"C:\\\\projects\\\\x\\\\token.png","name":"token.png","size":1,"modified":"x"}',
        ))
        with mock.patch.object(H, "_exec", return_value=(0, rows)):
            r = H.host_find("aorustim", "", r"C:\projects", ["png"])
        self.assertEqual([x["name"] for x in r["files"]], ["screen.png"])


if __name__ == "__main__":
    unittest.main()
