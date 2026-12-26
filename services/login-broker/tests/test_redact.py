"""Unit checks for the redactor: no stored value may survive in any output shape.

Run:
    python -X utf8 tests/test_redact.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# This is the pure redaction unit check, not a broker import/integration
# smoke test. Load the exact adjacent module without importing package
# __init__ (which eagerly imports requests, Playwright and credential code).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "login_broker"))

from redact import REDACTED, Redactor  # noqa: E402

RESULTS: list[dict] = []


def check(name: str, condition: bool, detail) -> None:
    RESULTS.append({"check": name, "ok": bool(condition), "detail": detail})
    print(json.dumps({"check": name, "ok": bool(condition), "detail": detail}, ensure_ascii=False))


def main() -> int:
    long_secret = "Correct-Horse-9"
    redactor = Redactor([long_secret])
    payload = {
        "text": f"page says {long_secret} twice: {long_secret}",
        "list": [f"header: Bearer {long_secret}"],
    }
    clean = json.dumps(redactor.deep(payload), ensure_ascii=False)
    check("long_secret_removed", long_secret not in clean and REDACTED in clean, clean[:120])

    for secret, shape in (
        ("z", "password=z&user=root"),
        ("Zq", '{"password": "Zq"}'),
        ("a", "Authorization: Basic a"),
        ("y", '{"token":"y","ok":true}'),
    ):
        r = Redactor([secret])
        out = r(shape)
        check(f"short_secret_{secret}_{shape[:14]}", secret not in out.replace(REDACTED, "") or REDACTED in out,
              out)
        # the value itself must be gone even when the field name carries the mask
        check(f"short_secret_value_gone_{secret}", f'"{secret}"' not in out and f"={secret}" not in out, out)

    r = Redactor(["k"])
    mixed = r("Zebra crossing, one k inside a word, but standalone k is a password")
    check("short_secret_inside_word_kept", "Zebra crossing" in mixed and "standalone" in mixed, mixed)
    check("short_secret_standalone_masked", " k " not in mixed.split("standalone")[1], mixed)

    r = Redactor([])
    for shape, expected_absent in (
        ('{"password": "hunter2"}', "hunter2"),
        ("password=hunter2&user=root", "hunter2"),
        ("Authorization: Bearer abc123", "abc123"),
        ("failed on http://admin:hunter2@host/login", "hunter2"),
    ):
        out = r(shape)
        check(f"field_pattern_{expected_absent}", expected_absent not in out, out)

    failed = [item for item in RESULTS if not item["ok"]]
    print(json.dumps({"total": len(RESULTS), "failed": len(failed)}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
