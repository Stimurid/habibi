"""Retired local models must not come back into live code or instructions (owner 2026-12-26).

Agents kept calling models that were no longer installed because instructions still named them. The one source of
"which local model for which job" is local_backends.py (--list); instructions link to it instead of listing models.
"""
import json
import re
import subprocess
import unittest
from pathlib import Path

import local_backends

ROOT = Path(__file__).resolve().parents[2]
RETIRED = re.compile(r"qwen3\.5[:_-]?9b|qwen2\.5-coder[:_-](7b|14b)", re.I)
# Installed but not for work: instructions must not offer it (the guards that refuse it may name it).
NOT_FOR_WORK = re.compile(r"phi-?4[-_ ]mini", re.I)
HISTORIC = "ИСТОРИЧЕСКИЙ ДОКУМЕНТ"
TEXT = {".md", ".json", ".yaml", ".yml", ".py", ".ps1", ".cmd", ".toml", ".txt", ".mdc"}
GLOBAL_INSTRUCTIONS = Path.home() / ".claude" / "CLAUDE.md"
INSTRUCTIONS = ["AGENTS.md", "CLAUDE.md", "profiles.json", "packages/llm_shell/src/aorus_llm/routing_tiers.yaml",
                "skills/local-llm-evaluation/SKILL.md", "docs/OPENCLAW_USAGE.md", "scripts/ask.ps1", "scripts/router-shadow.ps1"]


def live_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    for name in filter(None, out.split("\0")):
        path = ROOT / name
        if path.suffix.lower() in TEXT and not path.name.startswith("test_") and "/tests/" not in f"/{name}" and path.is_file():
            yield path


def hits(paths, pattern):
    found = []
    for path in paths:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if HISTORIC in text[:400]:
            continue
        found += [f"{path}:{n}: {line.strip()[:120]}" for n, line in enumerate(text.splitlines(), 1) if pattern.search(line)]
    return found


class RetiredLocalModels(unittest.TestCase):
    def test_no_retired_model_in_live_files(self):
        paths = list(live_files())
        if GLOBAL_INSTRUCTIONS.is_file():
            paths.append(GLOBAL_INSTRUCTIONS)
        self.assertEqual(hits(paths, RETIRED), [], "retired local model named; see local_backends.py --list")

    def test_instructions_do_not_offer_phi4(self):
        paths = [ROOT / p for p in INSTRUCTIONS if (ROOT / p).is_file()]
        if GLOBAL_INSTRUCTIONS.is_file():
            paths.append(GLOBAL_INSTRUCTIONS)
        self.assertEqual(hits(paths, NOT_FOR_WORK), [])

    def test_profiles_match_the_passport(self):
        profiles = json.loads((ROOT / "profiles.json").read_text(encoding="utf-8"))["profiles"]
        for name, profile in profiles.items():
            local = profile["local"]
            with self.subTest(profile=name):
                if name == "embedding":
                    self.assertIn(local["model"], local_backends.OLLAMA_MODELS)
                else:
                    self.assertTrue(local_backends.passport(local["model"])["dialog"], f"{local['model']} cannot hold a dialog")


if __name__ == "__main__":
    unittest.main()
