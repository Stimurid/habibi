"""Top lines by tokens for the dashboard: measured counters, Codex's printed figure, window split, top-k cut."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import line_tokens

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)


def put(root: Path, jid: str, ended: datetime, ticket=None, client="C", tokens=None, usage=None):
    d = root / "jobs" / jid
    d.mkdir(parents=True)
    r = {"ticket": ticket, "client": client, "ended_at": ended.isoformat(), "usage_tokens": usage}
    if tokens is not None:
        r["tokens"] = {"input": tokens[0], "output": tokens[1], "cache": 999, "source": "measured"}
    (d / "receipt.json").write_text(json.dumps(r), encoding="utf-8")


class LineTokensTests(unittest.TestCase):
    def test_sums_per_line_and_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "jx-a", NOW - timedelta(hours=2), "T-1", tokens=(100, 50))
            put(root, "jx-b", NOW - timedelta(hours=3), "T-1", usage=1000)
            put(root, "jx-c", NOW - timedelta(days=3), "T-1", tokens=(10, 5))
            put(root, "jx-d", NOW - timedelta(days=3), None, client="CHATGPT", usage=7)
            put(root, "jx-old", NOW - timedelta(days=9), "T-1", usage=10**6)
            put(root, "jx-none", NOW - timedelta(hours=1), "T-2")           # no tokens at all: not counted
            top = line_tokens.top_lines(root, NOW)
        self.assertEqual(top["day"], [{"line": "T-1", "tokens": 1150, "jobs": 2, "ticket": True}])
        self.assertEqual([(r["line"], r["tokens"], r["ticket"]) for r in top["week"]],
                         [("T-1", 1165, True), ("· CHATGPT", 7, False)])

    def test_hub_repair_cases_are_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            put(root, "jx-1", NOW - timedelta(hours=1), "HUB-EVO-9a3f58e8e48077d2d343", usage=5)
            put(root, "jx-2", NOW - timedelta(hours=1), "HUB-EVO-ec1d0c1854b5afede1c9", usage=7)
            put(root, "jx-3", NOW - timedelta(hours=1), "HUB-EVOLUTION-1", usage=1)
            top = line_tokens.top_lines(root, NOW)
        self.assertEqual([(r["line"], r["tokens"], r["jobs"]) for r in top["day"]],
                         [("HUB-EVO (самолечение хаба)", 12, 2), ("HUB-EVOLUTION-1", 1, 1)])

    def test_cut_to_k_largest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(8):
                put(root, f"jx-{i}", NOW - timedelta(hours=1), f"T-{i}", usage=(i + 1) * 10)
            top = line_tokens.top_lines(root, NOW, k=5)
        self.assertEqual([r["line"] for r in top["day"]], ["T-7", "T-6", "T-5", "T-4", "T-3"])


if __name__ == "__main__":
    unittest.main()
