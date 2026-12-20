"""alarm._dir_size: the %TEMP% walk (~112k top-level entries on 2026-12-02) took minutes of a core per round. Directories whose mtime did
not change are not listed again; a full re-list still happens every TEMP_FULL_RESCAN_S so files grown in place are counted eventually."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import alarm


def plain_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            total += os.lstat(os.path.join(base, f)).st_size
    return total


class DirSizeCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.top = Path(self.tmp.name)
        for d in ("a", "a/b", "c"):
            (self.top / d).mkdir(parents=True)
        for i, rel in enumerate(("x.bin", "a/y.bin", "a/b/z.bin", "c/w.bin")):
            (self.top / rel).write_bytes(b"0" * (100 * (i + 1)))
        self.cache = {}

    def listed(self):
        real = os.scandir
        seen = []

        def spy(p):
            seen.append(os.path.normcase(str(p)))
            return real(p)
        return seen, mock.patch.object(alarm.os, "scandir", side_effect=spy)

    def test_same_total_as_a_plain_walk(self):
        self.assertEqual(alarm._dir_size(self.top, self.cache), plain_size(self.top))
        self.assertEqual(alarm._dir_size(self.top), plain_size(self.top))          # without a cache: the old behaviour

    def test_unchanged_directories_are_not_listed_again(self):
        alarm._dir_size(self.top, self.cache)
        expected = plain_size(self.top)                 # os.walk uses os.scandir too: compute it outside the spy
        seen, patch = self.listed()
        with patch:
            got = alarm._dir_size(self.top, self.cache)
        self.assertEqual(got, expected)
        self.assertEqual(seen, [])

    def test_added_and_removed_entries_are_seen_and_only_that_directory_is_listed(self):
        alarm._dir_size(self.top, self.cache)
        (self.top / "a" / "b" / "new.bin").write_bytes(b"1" * 777)
        (self.top / "c" / "w.bin").unlink()
        (self.top / "c").rmdir()
        seen, patch = self.listed()
        with patch:
            got = alarm._dir_size(self.top, self.cache)
        self.assertEqual(got, plain_size(self.top))
        self.assertEqual(sorted(seen), sorted(os.path.normcase(str(p)) for p in (self.top, self.top / "a" / "b")))
        self.assertNotIn(os.path.normcase(str(self.top / "c")), self.cache)

    def test_full_rescan_after_ttl_counts_files_grown_in_place(self):
        alarm._DIR_CACHE.clear()
        alarm._DIR_CACHE_RESET.clear()
        self.addCleanup(alarm._DIR_CACHE.clear)
        with mock.patch.object(alarm.time, "monotonic", return_value=1000.0):
            alarm._temp_size(self.top)
        with (self.top / "a" / "y.bin").open("ab") as f:   # grows in place: directory mtime may stay the same
            f.write(b"2" * 5000)
        with mock.patch.object(alarm.time, "monotonic", return_value=1000.0 + alarm.TEMP_FULL_RESCAN_S + 1):
            self.assertEqual(alarm._temp_size(self.top), plain_size(self.top))


if __name__ == "__main__":
    unittest.main()
