"""The README's module index must stay true (SW-HUB-008, continues SW-HUB-003).

`services/aiye-local-executor/README.md` carries a `## Module index` section: one entry per runtime module
the README describes. This test keeps that list honest in both directions:

* every listed module exists in this folder, is a runtime module (not a test file) and says what it does;
* every runtime module the README mentions anywhere else is listed there;
* the modules of SW-HUB-003 and of this item (SW-HUB-008) are listed by name, so neither item can silently
  regress.

Docs only: nothing here touches module behaviour, the test only reads the README and the file names.
"""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
from pathlib import Path
import re
import unittest

SERVICE_DIR = Path(__file__).resolve().parent
README = SERVICE_DIR / "README.md"
INDEX_HEADING = "## Module index"
# one index entry: "- `module.py` - what it does" (the dash may be a hyphen or an em dash)
ENTRY_RE = re.compile(r"^- `([A-Za-z_][A-Za-z0-9_]*\.py)`\s+[-\u2014\u2013]\s+(.+)$")
# a module file name written in the README text, e.g. `watch.py` or "...\watch.py"
MODULE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*\.py)")
# the modules SW-HUB-003 had to add to the index
REQUIRED_BY_SW_HUB_003 = ("sleepwalk.py", "loop_results.py", "loop_engine.py", "backlog_watcher.py")
# the modules SW-HUB-008 had to add to the index; the queue item wrote "bug_inbox.py", the module that carries
# the bug inbox today is `bugreports.py` (added 2026-12-18)
REQUIRED_BY_SW_HUB_008 = ("warm_dispatch.py", "host_exec_worker.py", "provider_cooldown.py",
                           "mai_endpoint.py", "server_dependency_guard.py", "bugreports.py")
MIN_DESCRIPTION = 40


def read_readme() -> str:
    return README.read_text(encoding="utf-8")


def index_section(text: str) -> str:
    """The module index section: its heading and everything up to the next `## ` heading."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith(INDEX_HEADING)]
    if not starts:
        return ""
    start = starts[0]
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            end = i
            break
    return "\n".join(lines[start:end])


def index_entries(text: str) -> dict:
    """module file name -> description, taken from the module index section."""
    entries = {}
    for line in index_section(text).splitlines():
        m = ENTRY_RE.match(line.strip())
        if m:
            entries[m.group(1)] = m.group(2).strip()
    return entries


def runtime_modules() -> set:
    """The non-test python modules that live in this folder."""
    return {p.name for p in SERVICE_DIR.glob("*.py") if not p.name.startswith("test_")}


class ReadmeModuleIndex(unittest.TestCase):
    def setUp(self):
        self.text = read_readme()
        self.entries = index_entries(self.text)

    def test_index_section_exists_and_lists_modules(self):
        self.assertIn(INDEX_HEADING, self.text, "the README has no module index section")
        self.assertTrue(self.entries, "the module index section lists no module")

    def test_every_listed_module_is_a_real_runtime_module(self):
        modules = runtime_modules()
        for name in self.entries:
            self.assertTrue((SERVICE_DIR / name).is_file(), name + " is listed in the README but does not exist")
            self.assertIn(name, modules, name + " is listed in the README but is not a runtime module")

    def test_every_entry_says_what_the_module_does(self):
        for name, desc in self.entries.items():
            self.assertGreaterEqual(len(desc), MIN_DESCRIPTION, name + " has no usable description in the index")

    def test_the_index_lists_no_module_twice(self):
        listed = [line.strip() for line in index_section(self.text).splitlines() if ENTRY_RE.match(line.strip())]
        self.assertEqual(len(listed), len(self.entries), "the module index lists the same module twice")

    def test_every_module_the_readme_mentions_is_listed(self):
        modules = runtime_modules()
        mentioned = {m for m in MODULE_TOKEN_RE.findall(self.text) if m in modules}
        missing = sorted(mentioned - set(self.entries))
        self.assertEqual(missing, [], "these modules are mentioned in the README but are not in the module index")

    def test_the_modules_of_sw_hub_003_are_listed(self):
        for name in REQUIRED_BY_SW_HUB_003:
            self.assertIn(name, self.entries, name + " is missing from the README module index")

    def test_the_modules_of_sw_hub_008_are_listed(self):
        for name in REQUIRED_BY_SW_HUB_008:
            self.assertIn(name, self.entries, name + " is missing from the README module index")

    def test_the_index_is_written_for_the_current_folder(self):
        """The index must not drift: every entry names a module of this folder (no renamed module stays)."""
        listed = set(self.entries)
        gone = sorted(name for name in listed if name not in runtime_modules())
        self.assertEqual(gone, [], "these indexed modules no longer exist in this folder")


if __name__ == "__main__":
    unittest.main()
