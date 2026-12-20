"""The Cursor usage probe reads the IDE token IN PLACE; it never copies the multi-GB state DB into Temp (owner 2026-12-03: the 'disk_write' alarm).

Until then `_token()` did shutil.copy(state.vscdb) (5.8 GB) on every call; with the cursor-agent login gone every limits / token-totals call took
that path: 5-14 GB written per collection."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "limits-reader"))
import cursor_usage_probe as cp  # noqa: E402


def make_db(path: Path, token: str | None = "tok-123") -> None:
    con = sqlite3.connect(path)
    con.execute("create table ItemTable (key text primary key, value text)")
    if token is not None:
        con.execute("insert into ItemTable values ('cursorAuth/accessToken', ?)", (f'"{token}"',))
    con.commit()
    con.close()


class InPlaceTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "state.vscdb"
        make_db(self.db)
        for p in (mock.patch.object(cp, "DB", str(self.db)), mock.patch.object(cp, "_token_cache", (0.0, ""))):
            p.start()
            self.addCleanup(p.stop)

    def test_the_token_is_read_in_place_and_nothing_is_copied(self):
        with mock.patch.object(cp.shutil, "copy", side_effect=AssertionError("the state DB must not be copied")):
            self.assertEqual(cp._token(), "tok-123")

    def test_a_second_call_does_not_touch_the_database_again(self):
        self.assertEqual(cp._token(), "tok-123")
        with mock.patch.object(cp, "_query_token", side_effect=AssertionError("cached")):
            self.assertEqual(cp._token(), "tok-123")

    def test_a_huge_database_that_cannot_be_read_in_place_is_never_copied(self):
        with mock.patch.object(cp, "_query_token", side_effect=sqlite3.OperationalError("locked")), \
                mock.patch.object(cp, "COPY_MAX_BYTES", 10), \
                mock.patch.object(cp.shutil, "copy", side_effect=AssertionError("a big DB must not be copied")):
            with self.assertRaisesRegex(RuntimeError, "no Cursor access token"):
                cp._token()

    def test_a_small_locked_database_may_still_be_copied_and_the_copy_is_removed(self):
        calls = []
        real = cp._query_token

        def flaky(path):
            calls.append(path)
            if len(calls) == 1:
                raise sqlite3.OperationalError("locked")
            return real(path)
        with mock.patch.object(cp, "_query_token", side_effect=flaky):
            self.assertEqual(cp._token(), "tok-123")
        self.assertEqual(len(calls), 2)
        self.assertFalse(os.path.exists(calls[1]))

    def test_no_token_row_is_an_error(self):
        make_db(Path(self.tmp.name) / "empty.vscdb", token=None)
        with mock.patch.object(cp, "DB", str(Path(self.tmp.name) / "empty.vscdb")):
            with self.assertRaises(RuntimeError):
                cp._token()


if __name__ == "__main__":
    unittest.main()
