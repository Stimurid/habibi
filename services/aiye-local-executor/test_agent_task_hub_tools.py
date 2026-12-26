"""Unit tests for agent_task_hub_tools."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_task_hub_tools as ata


class SlugTopic(TestCase):
    def test_slug_ascii(self) -> None:
        self.assertEqual(ata._slug("  Hello,  World!  "), "hello-world")

    def test_slug_cyrillic_falls_back(self) -> None:
        # Cyrillic letters get stripped by [a-z0-9]+; fallback is 'task'.
        self.assertEqual(ata._slug("Привет"), "task")

    def test_slug_length_cap(self) -> None:
        self.assertEqual(len(ata._slug("a" * 200)), 40)

    def test_topic_shape(self) -> None:
        import datetime
        t = ata._topic("Fix the login", datetime.date(2026, 12, 25))
        self.assertEqual(t, "proposed-task-fix-the-login-20261225")


class Validation(TestCase):
    def test_bad_agent(self) -> None:
        r = ata.task_to_agent("", "t", "b")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "BAD_AGENT")

    def test_unknown_agent(self) -> None:
        r = ata.task_to_agent("nope", "t", "b")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "UNKNOWN_AGENT")

    def test_bad_title(self) -> None:
        r = ata.task_to_agent("agentum", "", "b")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "BAD_TITLE")

    def test_bad_body(self) -> None:
        r = ata.task_to_agent("agentum", "t", "")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "BAD_BODY")

    def test_bad_repo_override(self) -> None:
        r = ata.task_to_agent("agentum", "t", "b", repo="not-a-repo")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "BAD_REPO")


class Happy(TestCase):
    def test_agentum_gh_and_claim(self) -> None:
        gh = {"ok": True, "url": "https://github.com/OWNER/Agentum/issues/123", "number": 123}
        claim = {"ok": True, "claim_id": "claim.abc", "status": "current", "conflicts_with": []}
        with patch.object(ata, "_gh_issue_create", return_value=gh), \
             patch.object(ata, "_claim_write", return_value=claim):
            r = ata.task_to_agent("agentum", "T", "B", labels=["x"])
        self.assertTrue(r["ok"])
        self.assertEqual(r["repo"], "OWNER/Agentum")
        self.assertEqual(r["issue_url"], gh["url"])
        self.assertEqual(r["issue_number"], 123)
        self.assertEqual(r["entity_id"], "entity.agentum")
        self.assertEqual(r["claim_id"], "claim.abc")
        self.assertTrue(r["topic"].startswith("proposed-task-t-"))

    def test_hestia_claim_only(self) -> None:
        claim = {"ok": True, "claim_id": "claim.h", "status": "current", "conflicts_with": []}
        with patch.object(ata, "_gh_issue_create") as g, \
             patch.object(ata, "_claim_write", return_value=claim):
            r = ata.task_to_agent("hestia", "Do X", "Body")
        g.assert_not_called()
        self.assertTrue(r["ok"])
        self.assertEqual(r["repo"], "")
        self.assertEqual(r["entity_id"], "entity.body.aiye.hestia")
        self.assertIn("note", r)

    def test_gh_failure_short_circuits_claim(self) -> None:
        with patch.object(ata, "_gh_issue_create",
                          return_value={"ok": False, "error_code": "GH_ISSUE_FAILED", "detail": "x"}), \
             patch.object(ata, "_claim_write") as c:
            r = ata.task_to_agent("agentum", "T", "B")
        c.assert_not_called()
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "GH_ISSUE_FAILED")

    def test_claim_failure_surfaces_warning(self) -> None:
        gh = {"ok": True, "url": "https://github.com/OWNER/Agentum/issues/9", "number": 9}
        with patch.object(ata, "_gh_issue_create", return_value=gh), \
             patch.object(ata, "_claim_write",
                          return_value={"ok": False, "error_code": "CLAIM_FAILED", "detail": "d"}):
            r = ata.task_to_agent("agentum", "T", "B")
        self.assertFalse(r["ok"])
        self.assertEqual(r["issue_url"], gh["url"])
        self.assertIn("warning", r)


if __name__ == "__main__":
    main()
