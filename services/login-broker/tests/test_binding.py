"""An entry must only ever be offered to the host it was stored for. Uses a fake store."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from login_broker import credentials as c  # noqa: E402

STORE = [
    "Proteus/secret/UNBOUND/router.home.root",
    "Proteus/secret/web/192.168.1.14.admin",
    "Proteus/secret/web/bank.co.uk.ivan",
    "git:https://github.com",
    "gh:github.com:someone",
]


def offered(host, user=None):
    with mock.patch.object(c, "enumerate_targets", lambda: STORE):
        return [t for t in c.candidate_targets(host, user) if t in STORE]


class Binding(unittest.TestCase):
    def test_same_user_name_is_not_a_match(self):
        self.assertEqual(offered("evil.example", "root"), [])

    def test_host_must_be_whole(self):
        for host in ("hub.com", "192.168.1.1", "evil.co.uk", "github.com.evil.example"):
            self.assertEqual(offered(host), [], host)

    def test_own_entries_are_found(self):
        self.assertEqual(offered("192.168.1.14"), ["Proteus/secret/web/192.168.1.14.admin"])
        self.assertEqual(offered("bank.co.uk"), ["Proteus/secret/web/bank.co.uk.ivan"])
        self.assertEqual(set(offered("api.github.com")), {"git:https://github.com", "gh:github.com:someone"})

    @unittest.expectedFailure
    def test_dot_naming_is_ambiguous(self):
        """Known issue 1 in README.md: bank.co reads bank.co.uk.ivan as its user 'uk.ivan'."""
        self.assertEqual(offered("bank.co"), [])


if __name__ == "__main__":
    unittest.main()
