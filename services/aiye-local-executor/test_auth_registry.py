import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import auth_registry as ar

T0 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def probe(pid, result, period=3600, calls=None):
    def fn():
        if calls is not None:
            calls.append(pid)
        if isinstance(result, Exception):
            raise result
        return result
    return {"id": pid, "name": pid, "period_s": period, "fn": fn, "restore": "r"}


class AuthRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_probe_runs_when_due_and_not_before(self):
        calls = []
        ps = [probe("a", ("ok", "жив"), calls=calls)]
        ar.run_due(self.root, ps, T0)
        ar.run_due(self.root, ps, T0 + timedelta(minutes=30))
        self.assertEqual(calls, ["a"])
        ar.run_due(self.root, ps, T0 + timedelta(minutes=61))
        self.assertEqual(calls, ["a", "a"])

    def test_broken_keeps_first_moment_and_recovery_clears_it(self):
        ps = [probe("a", ("broken", "слетел"))]
        ar.run_due(self.root, ps, T0)
        ar.run_due(self.root, ps, T0 + timedelta(hours=2))
        item = ar.view(self.root, ps, T0 + timedelta(hours=2))["items"][0]
        self.assertEqual(item["status"], "broken")
        self.assertEqual(item["broken_since"], T0.isoformat(timespec="seconds"))
        ps2 = [probe("a", ("ok", "жив"))]
        ar.run_due(self.root, ps2, T0 + timedelta(hours=4))
        item = ar.view(self.root, ps2, T0 + timedelta(hours=4))["items"][0]
        self.assertEqual((item["status"], item["broken_since"]), ("ok", ""))

    def test_crashing_probe_is_unknown_never_broken(self):
        ps = [probe("a", RuntimeError("boom"))]
        ar.run_due(self.root, ps, T0)
        v = ar.view(self.root, ps, T0)
        self.assertEqual(v["items"][0]["status"], "unknown")
        self.assertEqual(v["broken"], [])

    def test_silent_checker_turns_green_into_unknown(self):
        ps = [probe("a", ("ok", "жив"), period=3600)]
        ar.run_due(self.root, ps, T0)
        v = ar.view(self.root, ps, T0 + timedelta(hours=4))
        self.assertEqual(v["items"][0]["status"], "unknown")
        self.assertTrue(v["items"][0]["stale"])

    def test_login_without_probe_is_listed_openly(self):
        ps = [{"id": "x", "name": "X", "period_s": 3600, "fn": None, "restore": "r"}]
        v = ar.view(self.root, ps, T0)
        self.assertEqual(v["no_probe"], ["x"])
        self.assertIn("не написана", v["items"][0]["detail"])

    def test_academia_probe_reads_indago_log(self):
        log = self.root / "k.log"
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        log.write_text(f"{now} provider=academia status=AUTH_REQUIRED exit=3\n", encoding="utf-8")
        self.assertEqual(ar.probe_academia(log)[0], "broken")
        log.write_text(f"{now} provider=academia status=PROVIDER_UNAVAILABLE exit=0\n", encoding="utf-8")
        self.assertEqual(ar.probe_academia(log)[0], "unknown")
        log.write_text(f"{now} provider=academia status=AUTH_OK exit=0\n", encoding="utf-8")
        self.assertEqual(ar.probe_academia(log)[0], "ok")
        old = (datetime.now(timezone.utc) - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        log.write_text(f"{old} provider=academia status=AUTH_OK exit=0\n", encoding="utf-8")
        self.assertEqual(ar.probe_academia(log)[0], "unknown")

    def test_lane_ok_if_any_mirror_answers_even_with_captcha(self):
        codes = {"https://sci-hub.st": 403, "https://sci-hub.ru": None, "https://sci-hub.se": None}
        self.assertEqual(ar.probe_lane("scihub", codes.get)[0], "ok")

    def test_lane_broken_only_when_nothing_answers(self):
        self.assertEqual(ar.probe_lane("libgen", lambda u: None)[0], "broken")
        self.assertEqual(ar.probe_lane("libgen", lambda u: 502)[0], "broken")

    def test_no_secret_fields_in_view(self):
        ps = [probe("a", ("ok", "жив"))]
        ar.run_due(self.root, ps, T0)
        keys = set(ar.view(self.root, ps, T0)["items"][0])
        self.assertFalse(keys & {"token", "password", "secret", "cookie", "api_hash"})


if __name__ == "__main__":
    unittest.main()
