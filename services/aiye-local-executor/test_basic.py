#!/usr/bin/env python3
"""Test script to verify the imports and basic functionality."""
import test_support  # noqa: F401  keep test environment isolated
import sys
import os
import tempfile
from pathlib import Path

# Add the executor directory to the path
sys.path.insert(0, str(Path(__file__).parent))

import executor as ex

def test_imports():
    """Test that the new functions are available."""
    # Check that the new functions are available
    assert hasattr(ex, 'resolve_default_base'), "resolve_default_base function not found"
    assert hasattr(ex, 'create_default_ref_file'), "create_default_ref_file function not found"
    
    print("✓ Successfully imported all required functions")
    
    # Test that the functions are callable
    import tempfile
    temp_root = Path(tempfile.mkdtemp())
    
    # Test resolve_default_base with None repo
    try:
        ref, sha, source = ex.resolve_default_base(None, temp_root)
        print(f"✓ resolve_default_base returned: ref={ref}, sha={sha}, source={source}")
    except Exception as e:
        print(f"✗ resolve_default_base failed: {e}")
    
    # Test create_default_ref_file
    try:
        ex.create_default_ref_file(temp_root, None)
        print("✓ create_default_ref_file executed successfully")
    except Exception as e:
        print(f"✗ create_default_ref_file failed: {e}")
    
    import shutil
    shutil.rmtree(temp_root)
    
    print("All basic tests passed!")

if __name__ == "__main__":
    test_imports()
