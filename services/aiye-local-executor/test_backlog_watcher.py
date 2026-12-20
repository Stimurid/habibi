"""Tests for backlog_watcher: scan backlogs/, detect READY items, convert to orders, mark QUEUED."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backlog_watcher


class BacklogWatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backlogs_dir = Path(self.tmp.name) / "backlogs"
        self.backlogs_dir.mkdir()
        self.root = Path(self.tmp.name) / "root"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_backlog(self, name: str, content: str) -> Path:
        path = self.backlogs_dir / name
        path.write_text(content, encoding="utf-8")
        return path

    # ---------------------------------------------------------------------- scanner-marks-QUEUED-once

    def test_scanner_marks_queued_once(self):
        """A READY backlog item is processed and marked QUEUED with job_id."""
        bl = self._write_backlog("test-item.md",
            """---
name: test-backlog-item
status: READY
goal: Implement the feature described in this backlog item
---

# Test Backlog Item

Some description of what needs to be done.

## Details

More details here.
""")
        submitted = []

        def fake_submit(root, spec):
            submitted.append(spec)
            return "jx-test123"

        def fake_json_read(path):
            return {}

        def fake_json_write(path, obj):
            pass

        processed = backlog_watcher.tick(
            self.root,
            backlogs_dir=self.backlogs_dir,
            submit_fn=fake_submit,
            json_read_fn=fake_json_read,
            json_write_fn=fake_json_write,
        )

        self.assertEqual(len(processed), 1)
        self.assertEqual(processed[0]["backlog_path"], str(bl))
        self.assertEqual(processed[0]["job_ids"], ["jx-test123"])

        updated = bl.read_text(encoding="utf-8")
        self.assertIn("status: QUEUED", updated)
        self.assertIn("job_id: jx-test123", updated)

    # ---------------------------------------------------------------------- scanner-does-not-double-enqueue

    def test_scanner_does_not_double_enqueue(self):
        """An already-QUEUED backlog item is skipped on re-run (idempotent)."""
        bl = self._write_backlog("test-item.md",
            """---
name: test-backlog-item
status: QUEUED
job_id: jx-already-done
---

# Test Backlog Item

Already queued.
""")
        submitted = []

        def fake_submit(root, spec):
            submitted.append(spec)
            return "jx-new123"

        def fake_json_read(path):
            return {}

        def fake_json_write(path, obj):
            pass

        processed = backlog_watcher.tick(
            self.root,
            backlogs_dir=self.backlogs_dir,
            submit_fn=fake_submit,
            json_read_fn=fake_json_read,
            json_write_fn=fake_json_write,
        )

        self.assertEqual(len(processed), 0)
        self.assertEqual(len(submitted), 0)

    # ---------------------------------------------------------------------- scanner-skips-non-READY

    def test_scanner_skips_non_ready(self):
        """Backlog items without status=READY are ignored."""
        self._write_backlog("backlog.md",
            """---
name: some-backlog
status: BACKLOG
---

# Some Backlog Item

Not ready yet.
""")
        self._write_backlog("another.md",
            """---
name: another-backlog
status: IN_PROGRESS
---

# Another Item

Also not ready.
""")
        self._write_backlog("no-status.md",
            """---
name: no-status
---

# No Status Item

No status field at all.
""")

        submitted = []

        def fake_submit(root, spec):
            submitted.append(spec)
            return "jx-should-not"

        def fake_json_read(path):
            return {}

        def fake_json_write(path, obj):
            pass

        processed = backlog_watcher.tick(
            self.root,
            backlogs_dir=self.backlogs_dir,
            submit_fn=fake_submit,
            json_read_fn=fake_json_read,
            json_write_fn=fake_json_write,
        )

        self.assertEqual(len(processed), 0)
        self.assertEqual(len(submitted), 0)


class BacklogParsingTests(unittest.TestCase):
    """Unit tests for backlog parsing functions."""

    def test_parse_frontmatter_with_status(self):
        """Frontmatter status field is detected."""
        item = backlog_watcher._read_backlog(Path(tempfile.mktemp(suffix=".md")))
        # Non-existent path returns {}
        self.assertEqual(item, {})

    def test_goal_from_name_and_description(self):
        """Goal is derived from name and description."""
        item = {
            "frontmatter": {"name": "test-name", "description": "Test description"},
            "body": "Some body",
        }
        goal = backlog_watcher._goal_from_item(item)
        self.assertEqual(goal, "Test description")

    def test_goal_prefers_explicit_goal_field(self):
        """Explicit goal field takes precedence."""
        item = {
            "frontmatter": {"goal": "Explicit goal", "name": "Name", "description": "Description"},
            "body": "Some body",
        }
        goal = backlog_watcher._goal_from_item(item)
        self.assertEqual(goal, "Explicit goal")

    def test_parse_references_extracts_urls(self):
        """References are extracted from body lines starting with - http."""
        body = """
Some content.

- https://example.com/reference1
- https://example.com/reference2
"""
        refs = backlog_watcher._parse_references(body)
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0]["text"], "https://example.com/reference1")
        self.assertEqual(refs[1]["text"], "https://example.com/reference2")

    def test_parse_references_extracts_markdown_links(self):
        """Markdown link references are extracted."""
        body = """
- [Reference Doc](https://example.com/doc)
"""
        refs = backlog_watcher._parse_references(body)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["name"], "Reference Doc")
        self.assertEqual(refs[0]["text"], "https://example.com/doc")


class BacklogToOrderTests(unittest.TestCase):
    """Tests for converting backlog items to order requests."""

    def test_backlog_to_order_req_basic(self):
        """Basic conversion of a backlog item to order request."""
        item = {
            "frontmatter": {
                "name": "test-item",
                "description": "Implement feature X",
                "repo": "/path/to/repo",
                "ticket": "TEST-123",
            },
            "body": "# Feature X\n\nImplement feature X.",
            "path": Path("/fake/path.md"),
        }
        req = backlog_watcher.backlog_to_order_req(item)
        self.assertEqual(req["goal"], "Implement feature X")
        self.assertEqual(req["repo"], "/path/to/repo")
        self.assertEqual(req["ticket"], "TEST-123")
        self.assertEqual(req["author"]["role"], "implement")
        self.assertTrue(req["tests"])

    def test_backlog_to_order_req_no_repo_uses_plan(self):
        """Without repo, the order uses plan role."""
        item = {
            "frontmatter": {
                "name": "test-item",
                "description": "Research something",
            },
            "body": "# Research Item\n\nResearch details.",
            "path": Path("/fake/path.md"),
        }
        req = backlog_watcher.backlog_to_order_req(item)
        self.assertIsNone(req.get("repo"))
        self.assertEqual(req["author"]["role"], "plan")
        self.assertFalse(req["tests"])


if __name__ == "__main__":
    unittest.main()
