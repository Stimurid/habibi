"""Time zones without depending on the tz database being importable.

Windows has no system tz database; Python reads the `tzdata` package, and a hub process started with -I (isolated: no user site)
cannot import it, so ZoneInfo("Europe/Moscow") raised ZoneInfoNotFoundError inside token-cap and project-ledger code (2026-12-21: five
test_project_* failures, and the same class of failure would hit a production hub process). Moscow has had no DST since 2014 and is
UTC+3, so a fixed offset is exact for it; every other zone still needs the database and fails as before.
"""
from __future__ import annotations

from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_FIXED = {"Europe/Moscow": timezone(timedelta(hours=3), "MSK"), "UTC": timezone.utc, "Etc/UTC": timezone.utc}


def zone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name in _FIXED:
            return _FIXED[name]
        raise
