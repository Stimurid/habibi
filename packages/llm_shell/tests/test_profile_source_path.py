"""Prevent source checkout tests from reading another revision's profiles."""
from pathlib import Path

import pytest

from aorus_llm import profiles


def test_imported_source_uses_its_own_tree():
    expected = Path(__file__).resolve().parents[3] / "profiles.json"
    assert profiles.PROFILES_JSON == expected
    assert profiles.load_profiles() == profiles.json.loads(expected.read_text(encoding="utf-8"))


def test_relocated_source_layout_reads_its_own_config(tmp_path, monkeypatch):
    package = tmp_path / "tree" / "packages" / "llm_shell" / "src" / "aorus_llm"
    package.mkdir(parents=True)
    module = package / "profiles.py"
    module.touch()
    expected = tmp_path / "tree" / "profiles.json"
    expected.write_text('{"profiles":{"fixture":{"local":{"model":"tree-only"}}}}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(profiles, "PROFILES_JSON", profiles._profiles_path(module))
    assert profiles.PROFILES_JSON == expected
    assert profiles.load_profiles()["profiles"]["fixture"]["local"]["model"] == "tree-only"


def test_missing_source_config_never_falls_back(tmp_path, monkeypatch):
    module = tmp_path / "tree" / "packages" / "llm_shell" / "src" / "aorus_llm" / "profiles.py"
    module.parent.mkdir(parents=True)
    module.touch()
    canonical = tmp_path / "installed-profiles.json"
    canonical.write_text('{"profiles":{}}', encoding="utf-8")
    monkeypatch.setattr(profiles, "_INSTALLED_PROFILES_JSON", canonical)
    path = profiles._profiles_path(module)
    assert path == tmp_path / "tree" / "profiles.json"
    monkeypatch.setattr(profiles, "PROFILES_JSON", path)
    with pytest.raises(profiles.ProfileResolutionError, match="profiles.json not found"):
        profiles.load_profiles()


def test_installed_layout_preserves_canonical_path(tmp_path, monkeypatch):
    module = tmp_path / "site-packages" / "aorus_llm" / "profiles.py"
    module.parent.mkdir(parents=True)
    module.touch()
    canonical = tmp_path / "canonical.json"
    monkeypatch.setattr(profiles, "_INSTALLED_PROFILES_JSON", canonical)
    assert profiles._profiles_path(module) == canonical
