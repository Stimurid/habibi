"""Which ChatGPT account is behind each Codex home, so that two hub agents can never silently become one account.

2026-11-08: the owner's Codex app switched the account of the default folder ~/.codex to the Plus account at 15:20Z, and the hub agents Codex and
Codex 2 (own CODEX_HOME) were suddenly the same account: identical limits on the panel, one account drained twice, the Business weekly pool unused.
Only a hash of the account id, the plan and the e-mail domain are read from auth.json; no token leaves this module."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any


def identity(home: Path) -> dict[str, Any] | None:
    try:
        d = json.loads((Path(home) / "auth.json").read_text(encoding="utf-8"))
        t = d.get("tokens") or {}
        payload = str(t.get("id_token") or "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        auth = claims.get("https://api.openai.com/auth") or {}
        account = t.get("account_id") or auth.get("chatgpt_account_id")
        if not account:
            return None
        return {"account": hashlib.sha256(str(account).encode()).hexdigest()[:8], "plan": auth.get("chatgpt_plan_type"),
                "domain": str(claims.get("email") or "").split("@")[-1] or None}
    except (OSError, ValueError, IndexError, TypeError):
        return None


def homes() -> dict[str, Path]:
    import executor
    codex1 = executor.codex1_home() or (Path.home() / ".codex")
    return {"codex": codex1, "codex2": executor.CODEX2_HOME}


def status() -> dict[str, Any]:
    ids = {name: identity(home) for name, home in homes().items()}
    a, b = ids.get("codex"), ids.get("codex2")
    return {**{k: v for k, v in ids.items()}, "same_account": bool(a and b and a["account"] == b["account"])}
