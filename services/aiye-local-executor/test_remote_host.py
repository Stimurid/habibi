import test_support  # noqa: F401  (must be the first statement: hermetic AIYE_* test environment)

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import remote_host as rh


class FakeSsh(rh.Ssh):
    def __init__(self, names): self.names = names
    def run(self, cfg, ip, command, timeout=5):
        return subprocess.CompletedProcess([], 0, self.names.get(ip, "") + "\n", "")


class RemoteHostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        rh._cache.clear(); rh.load_hosts(self.root)
    def tearDown(self): self.tmp.cleanup()
    def resolve(self, names, neighbors=(), sweep=()):
        with mock.patch.object(rh, "tcp_open", return_value=True):
            return rh.resolve(self.root, "lenovo", ssh=FakeSsh(names), neighbor_fn=lambda mac: list(neighbors),
                              subnet_fn=lambda: [], sweep_fn=lambda nets, timeout: list(sweep))
    def test_default_written_and_last_ip(self):
        result = self.resolve({"192.0.2.10": "laptop2"})
        self.assertTrue(result["ready"]); self.assertEqual("last_ip", result["found_by"])
    def test_neighbor_updates_last_ip(self):
        result = self.resolve({"192.0.2.10": "stranger", "192.168.1.8": "laptop2"}, ["192.168.1.8"])
        self.assertEqual("neighbor", result["found_by"])
        self.assertEqual("192.168.1.8", json.loads((self.root / "hosts.json").read_text())["lenovo"]["last_ip"])
    def test_sweep(self):
        self.assertEqual("sweep", self.resolve({"192.0.2.10": "x", "192.168.2.9": "laptop2"}, sweep=["192.168.2.9"])["found_by"])
    def test_tailnet_address_is_used_before_the_slow_sweep_and_last_ip_stays_the_lan_one(self):
        swept = []
        with mock.patch.object(rh, "tcp_open", return_value=True):
            result = rh.resolve(self.root, "lenovo", ssh=FakeSsh({"192.0.2.10": "stranger", "100.64.0.1": "laptop2", "192.168.2.9": "laptop2"}),
                                neighbor_fn=lambda mac: [], subnet_fn=lambda: [], sweep_fn=lambda nets, timeout: swept.append(1) or ["192.168.2.9"])
        self.assertEqual(("tailnet", "100.64.0.1"), (result["found_by"], result["ip"]))
        self.assertEqual([], swept)                                                       # the sweep never ran
        self.assertEqual("192.0.2.10", json.loads((self.root / "hosts.json").read_text())["lenovo"]["last_ip"])

    def test_without_a_tailnet_address_the_sweep_still_finds_it(self):
        hosts = json.loads((self.root / "hosts.json").read_text())
        hosts["lenovo"].pop("tailnet_ip", None)
        (self.root / "hosts.json").write_text(json.dumps(hosts))
        rh._cache.clear()
        self.assertEqual("sweep", self.resolve({"192.0.2.10": "x", "192.168.2.9": "laptop2"}, sweep=["192.168.2.9"])["found_by"])

    def test_wrong_hostname_rejected(self):
        self.assertFalse(self.resolve({"192.0.2.10": "not-the-worker"})["ready"])


if __name__ == "__main__": unittest.main()
