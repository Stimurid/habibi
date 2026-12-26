"""all_cases() must not re-read and re-parse every case file on every call (2026-12-02: ~1700 cases, the
supervisor's evolution thread burned ~1.2 CPU cores re-reading them up to 60 times per tick)."""
from __future__ import annotations
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import evolution_cycle as ev


def old_all_cases(root):
    """The implementation before the cache, kept here as the reference behaviour."""
    folder = Path(root) / "evolution" / "cases"
    result = []
    for path in sorted(folder.glob("ev-*.json")) if folder.exists() else []:
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
            if case.get("schema") == ev.SCHEMA:
                result.append(case)
        except (OSError, ValueError):
            pass
    return result


class CaseCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "jobs").mkdir()
        ev._CASE_CACHE.clear()
        self.addCleanup(ev._CASE_CACHE.clear)

    def make(self, n, phase="OBSERVED"):
        cid = "ev-" + f"{n:020x}"
        case = {"schema": ev.SCHEMA, "case_id": cid, "phase": phase, "updated_at": f"2026-12-02T00:00:{n:02d}+00:00",
                "history": [{"phase": phase}], "observations": [{"job_id": f"jx-{n}"}]}
        ev.write(ev.case_path(self.root, cid), case)
        return cid

    def count_reads(self):
        real = ev.read
        calls = []

        def spy(path):
            calls.append(Path(path).name)
            return real(path)
        return calls, mock.patch.object(ev, "read", side_effect=spy)

    def test_unchanged_folder_is_not_listed_again_and_a_write_is_seen(self):
        # owner 2026-12-26: while the cases folder's mtime stays put there is no scandir + stat of every file
        for i in range(5):
            self.make(i)
        ev._DIR_SIG.clear()
        old = os.stat(self.root / "evolution" / "cases").st_mtime_ns
        os.utime(self.root / "evolution" / "cases", ns=(old - 10**9, old - 10**9))   # not "racy": settled for a second
        ev._DIR_SIG.clear()
        self.assertEqual(len(ev.all_cases(self.root)), 5)
        with mock.patch.object(ev.os, "scandir", side_effect=AssertionError("listed again")):
            self.assertEqual(len(ev.all_cases(self.root)), 5)
            ev.DIR_TRUST_SECONDS, saved = 0.0, ev.DIR_TRUST_SECONDS
            try:
                with self.assertRaises(AssertionError):                   # a full look is still made after the trust time
                    ev.all_cases(self.root)
            finally:
                ev.DIR_TRUST_SECONDS = saved
        self.make(9)                                                       # a new case changes the folder: seen at once
        self.assertEqual(len(ev.all_cases(self.root)), 6)
        cid = "ev-" + f"{3:020x}"
        changed = ev.read(ev.case_path(self.root, cid))
        changed["phase"] = "TRIAGED"
        ev.write(ev.case_path(self.root, cid), changed)                     # a rewrite (os.replace) is seen too
        self.assertIn("TRIAGED", [c["phase"] for c in ev.all_cases(self.root)])

    def test_unchanged_files_are_not_read_again(self):
        for i in range(5):
            self.make(i)
        first = ev.all_cases(self.root)
        calls, patch = self.count_reads()
        with patch:
            second = ev.all_cases(self.root)
        self.assertEqual(calls, [])
        self.assertEqual(first, second)

    def test_changed_added_removed_case_is_picked_up_and_only_it_is_read(self):
        ids = [self.make(i) for i in range(4)]
        ev.all_cases(self.root)
        case = ev.read(ev.case_path(self.root, ids[1]))
        ev.transition(self.root, case, "TRIAGED")                  # changed via write()
        added = self.make(9)                                       # added
        os.remove(ev.case_path(self.root, ids[2]))                 # removed
        calls, patch = self.count_reads()
        with patch:
            got = ev.all_cases(self.root)
        self.assertEqual(sorted(calls), sorted([ids[1] + ".json", added + ".json"]))
        self.assertEqual(got, old_all_cases(self.root))
        self.assertEqual({c["case_id"]: c["phase"] for c in got}[ids[1]], "TRIAGED")
        self.assertNotIn(ids[2], [c["case_id"] for c in got])

    def test_change_written_by_another_writer_same_size_is_seen(self):
        cid = self.make(1)
        ev.all_cases(self.root)
        path = ev.case_path(self.root, cid)
        body = path.read_text(encoding="utf-8").replace('"OBSERVED"', '"TRIAGED_"')   # same length, external writer
        st = path.stat()
        path.write_text(body, encoding="utf-8")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        self.assertEqual(ev.all_cases(self.root)[0]["phase"], "TRIAGED_")

    def test_result_equals_old_implementation_with_foreign_and_broken_files(self):
        for i in range(6):
            self.make(i, phase=["OBSERVED", "TRIAGED", "LEARNED_RECORDED"][i % 3])
        folder = self.root / "evolution" / "cases"
        (folder / "ev-broken.json").write_text("{not json", encoding="utf-8")
        (folder / "ev-otherschema.json").write_text(json.dumps({"schema": "X", "case_id": "x"}), encoding="utf-8")
        (folder / "ev-00000000000000000001.json.ab12cd34.tmp").write_text("{}", encoding="utf-8")
        (folder / "notes.json").write_text(json.dumps({"schema": ev.SCHEMA}), encoding="utf-8")
        self.assertEqual(ev.all_cases(self.root), old_all_cases(self.root))
        self.assertEqual(ev.all_cases(self.root), old_all_cases(self.root))      # and again from the cache

    def test_missing_folder_is_empty(self):
        self.assertEqual(ev.all_cases(self.root), [])

    def test_callers_mutating_the_result_do_not_poison_the_cache(self):
        cid = self.make(1)
        got = ev.all_cases(self.root)
        got[0]["phase"] = "MUTATED"
        got[0]["history"].append({"phase": "MUTATED"})
        again = ev.all_cases(self.root)
        self.assertEqual(again[0]["phase"], "OBSERVED")
        self.assertEqual(len(again[0]["history"]), 1)
        self.assertEqual(again, [ev.read(ev.case_path(self.root, cid))])

    def test_two_roots_do_not_share_entries(self):
        self.make(1)
        other = Path(tempfile.mkdtemp(dir=self.tmp.name))
        self.assertEqual(ev.all_cases(other), [])
        self.assertEqual(len(ev.all_cases(self.root)), 1)

    def test_concurrent_readers_and_writers(self):
        ids = [self.make(i) for i in range(20)]
        errors = []

        def reader():
            try:
                for _ in range(30):
                    rows = ev.all_cases(self.root)
                    self.assertEqual(len(rows), 20)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def writer():
            try:
                for i in range(30):
                    with ev.LOCK:
                        case = ev.read(ev.case_path(self.root, ids[i % 20]))
                        case["n"] = i
                        ev.write(ev.case_path(self.root, ids[i % 20]), case)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(3)] + [threading.Thread(target=writer)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(ev.all_cases(self.root), old_all_cases(self.root))

    def test_advance_busy_check_sees_a_case_that_just_started_investigating(self):
        # tick advances cases one after another; the second TRIAGED case must see the first one's new phase.
        a, b, c = self.make(1, "TRIAGED"), self.make(2, "TRIAGED"), self.make(3, "TRIAGED")
        ev.all_cases(self.root)
        jobs = iter(["jx-inv1", "jx-inv2", "jx-inv3"])
        with mock.patch.object(ev, "gate", return_value=(True, "", False)), \
                mock.patch.object(ev, "token_budget_exhausted", return_value=False), \
                mock.patch.object(ev, "governed_avoid", return_value=[]), \
                mock.patch.object(ev, "investigate_prompt", return_value="p"), \
                mock.patch.object(ev, "submit", side_effect=lambda root, spec: next(jobs)):
            phases = [ev.advance(self.root, cid)["phase"] for cid in (a, b, c)]
        self.assertEqual(phases, ["INVESTIGATING", "INVESTIGATING", "TRIAGED"])       # MAX_INVESTIGATIONS = 2


if __name__ == "__main__":
    unittest.main()
