"""Server definitions (servers.json) and state directory."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    pass


def state_dir() -> Path:
    p = os.environ.get("MCP_HUB_HOME")
    base = Path(p) if p else Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "mcp-hub"
    base.mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class ServerSpec:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    mode: str = "per-session"      # "shared" only together with stateless=true
    stateless: bool = False
    idle_ttl: float = 300.0

    def resolve_env(self) -> dict[str, str]:
        return {**os.environ, **self.env}

    def resolve_command(self) -> str:
        return shutil.which(self.command, path=self.resolve_env().get("PATH")) or self.command

    def fingerprint(self) -> str:
        """Hash of everything that can change what the server exposes: command line, env, exe/script identity."""
        parts: dict = {"command": self.command, "args": self.args, "env": self.env, "cwd": self.cwd}
        ids = []
        for path in [self.resolve_command()] + [a for a in self.args if not a.startswith("-")]:
            try:
                st = os.stat(path)
                ids.append([path, st.st_mtime_ns, st.st_size])
            except OSError:
                pass
        parts["files"] = ids
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def parse_servers(data: dict) -> dict[str, ServerSpec]:
    out = {}
    for name, d in (data.get("servers") or {}).items():
        if "command" not in d:
            raise ConfigError(f"{name}: command is required")
        spec = ServerSpec(name=name, command=d["command"], args=list(d.get("args", [])),
                          env=dict(d.get("env", {})), cwd=d.get("cwd"), mode=d.get("mode", "per-session"),
                          stateless=bool(d.get("stateless", False)), idle_ttl=float(d.get("idle_ttl", 300)))
        if spec.mode not in ("shared", "per-session"):
            raise ConfigError(f"{name}: mode must be shared|per-session")
        if spec.mode == "shared" and not spec.stateless:
            raise ConfigError(f"{name}: mode=shared is only allowed for servers marked stateless=true")
        out[name] = spec
    return out


def load_servers(path: str | Path | None = None) -> dict[str, ServerSpec]:
    p = Path(path) if path else state_dir() / "servers.json"
    return parse_servers(json.loads(p.read_text(encoding="utf-8")))
