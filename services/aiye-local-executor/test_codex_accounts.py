"""Codex and Codex 2 must never silently be the same ChatGPT account (2026-11-08)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_accounts


def put_auth(home: Path, account: str, plan: str, email: str) -> None:
    claims = {"email": email, "https://api.openai.com/auth": {"chatgpt_plan_type": plan, "chatgpt_account_id": account}}
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"h.{seg}.s", "account_id": account}}), encoding="utf-8")


class CodexAccountsTests(unittest.TestCase):
    def test_identity_has_no_token_and_a_stable_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            put_auth(Path(tmp) / "a", "acc-1", "plus", "x@gmail.com")
            ident = codex_accounts.identity(Path(tmp) / "a")
        self.assertEqual(ident["plan"], "plus")
        self.assertEqual(ident["domain"], "gmail.com")
        self.assertNotIn("acc-1", json.dumps(ident))
        self.assertEqual(len(ident["account"]), 8)

    def test_same_and_different_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            put_auth(t / "one", "acc-1", "plus", "x@gmail.com")
            put_auth(t / "two", "acc-1", "plus", "x@gmail.com")
            put_auth(t / "biz", "acc-2", "self_serve_business_prolite", "owner@example.com")
            with mock.patch.object(codex_accounts, "homes", return_value={"codex": t / "one", "codex2": t / "two"}):
                self.assertTrue(codex_accounts.status()["same_account"])
            with mock.patch.object(codex_accounts, "homes", return_value={"codex": t / "biz", "codex2": t / "two"}):
                self.assertFalse(codex_accounts.status()["same_account"])

    def test_missing_or_broken_auth_is_not_a_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "bad").mkdir()
            (t / "bad" / "auth.json").write_text("{not json", encoding="utf-8")
            with mock.patch.object(codex_accounts, "homes", return_value={"codex": t / "bad", "codex2": t / "none"}):
                st = codex_accounts.status()
        self.assertIsNone(st["codex"])
        self.assertFalse(st["same_account"])


if __name__ == "__main__":
    unittest.main()
