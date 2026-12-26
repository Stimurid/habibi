"""Repository-less default-base smoke contract, no external state."""
import test_support  # noqa: F401  keep test environment isolated
import tempfile
from pathlib import Path

import executor as ex


def test_imports():
    with test_support.hermetic_env(), tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        assert ex.resolve_default_base(None, root) == ("HEAD", "", "no_repo")
        ex.create_default_ref_file(root, None)
        assert not (root / "default_ref.json").exists()


if __name__ == "__main__":
    test_imports()
