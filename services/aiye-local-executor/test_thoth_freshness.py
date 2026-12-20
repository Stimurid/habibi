"""Panel feed for the Thoth-catalog freshness indicator (synthetic files only)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import tempfile
import unittest
from pathlib import Path

import thoth_freshness as tf

NOW = 1_796_657_600.0  # 2026-12-07T15:33:20Z


def _doc(checked, accounts):
    return {"schema": "thoth.chatgpt_freshness.v1", "checked_utc": checked, "accounts": accounts}


def _write(lib, doc):
    p = Path(lib) / tf.FILE
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(doc), encoding="utf-8")


class ThothFreshnessTests(unittest.TestCase):
    def test_missing_file_is_never_ran(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(tf.status(Path(d), NOW)["state"], "NEVER_RAN")

    def test_garbled_file_is_unreadable_not_an_exception(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / tf.FILE
            p.parent.mkdir(parents=True)
            p.write_text("{not json", encoding="utf-8")
            self.assertEqual(tf.status(Path(d), NOW)["state"], "UNREADABLE")

    def test_current_behind_and_account_mapping(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, _doc("2026-12-07T15:33:00Z", [
                {"account_id": "gpt-primary", "lag_conversations": 0, "archive_present": True,
                 "catalog_synced_utc": "2026-12-07T15:30:00Z"},
                {"account_id": "gpt-second", "lag_conversations": 3, "archive_present": True}]))
            out = tf.status(Path(d), NOW)
            self.assertEqual(out["accounts"]["primary"]["state"], "CURRENT")
            self.assertEqual(out["accounts"]["secondary"]["state"], "BEHIND")
            self.assertEqual(out["accounts"]["secondary"]["lag_conversations"], 3)
            self.assertEqual(out["state"], "BEHIND")

    def test_silent_follower_is_stale(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, _doc("2026-12-07T14:00:00Z", [
                {"account_id": "gpt-primary", "lag_conversations": 0, "archive_present": True}]))
            out = tf.status(Path(d), NOW)
            self.assertEqual(out["accounts"]["primary"]["state"], "STALE")
            self.assertEqual(out["state"], "STALE")

    def test_missing_archive_is_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            _write(d, _doc("2026-12-07T15:33:00Z", [
                {"account_id": "gpt-primary", "lag_conversations": 0, "archive_present": False}]))
            self.assertEqual(tf.status(Path(d), NOW)["accounts"]["primary"]["state"], "NO_ARCHIVE")


if __name__ == "__main__":
    unittest.main()
