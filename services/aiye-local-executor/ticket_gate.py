"""Mandatory work-line ticket (owner 2026-10-13): every job, order and plan from an outside caller must say WHICH line of work it belongs to,
otherwise the dashboard fills with a «без тикета» bucket and statistics, forecasts and reviews cannot be tied to a project.

A ticket is taken from, in this order: the explicit `ticket`, the parent job (`after`), a key found in purpose / prompt text. Hub-made jobs (internal
submit, fixes, retries, nested spawns, steps of an order/plan that already carries one) are exempt. Kill switch for emergencies: AIYE_TICKET_REQUIRED=0.
"""
from __future__ import annotations

import os
import re

TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z][A-Z0-9]*)*-\d{2,4}\b")

HELP = ("pass ticket=<KEY>: the key of the work line this belongs to, e.g. HUB-ROUTING-001 (capital-letter words joined by '-', ending in 2-4 digits). "
        "Reuse the key of the project's existing line (it is in the dashboard and in `aiye-exec list`); for a new line invent <PROJECT>-<TOPIC>-001. "
        "Nothing was queued: repeat the call with the ticket.")


def required() -> bool:
    return os.environ.get("AIYE_TICKET_REQUIRED", "1") != "0"


def find(explicit: object, *texts: object) -> str | None:
    """The ticket if one is stated or recognisable in the texts, else None."""
    t = str(explicit or "").strip()[:80]
    if t:
        return t
    m = TICKET_RE.search("\n".join(str(x or "")[:4000] for x in texts))
    return m.group(0) if m else None


def check(explicit: object, *texts: object) -> None:
    if required() and not find(explicit, *texts):
        raise ValueError("TICKET_REQUIRED: " + HELP)
