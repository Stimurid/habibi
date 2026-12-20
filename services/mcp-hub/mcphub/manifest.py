"""Manifest cache: what a server answers to initialize / tools/list / ..., keyed by the command fingerprint."""
from __future__ import annotations

import json
import os
from pathlib import Path


class ManifestStore:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def load(self, name: str, key: str) -> dict | None:
        try:
            data = json.loads(self._path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if data.get("key") == key else None  # key mismatch = command/version changed

    def save(self, name: str, key: str, manifest: dict) -> None:
        tmp = self._path(name).with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({**manifest, "key": key}), encoding="utf-8")
        os.replace(tmp, self._path(name))

    def drop(self, name: str) -> None:
        try:
            self._path(name).unlink()
        except OSError:
            pass
