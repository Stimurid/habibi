"""GPU line of the hub status: parsed from nvidia-smi, display only."""
import test_support  # noqa: F401  (hermetic env first, see test_support.py)
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402,F401  (puts aorus_llm on the path before executor imports)
import executor as ex  # noqa: E402


class GpuStatusTests(unittest.TestCase):
    def test_parses_the_first_gpu_line_into_gb(self):
        g = ex.parse_gpu("NVIDIA GeForce RTX 4080 Laptop GPU, 12282, 10918, 4, 50\n")
        self.assertEqual(g, {"name": "NVIDIA GeForce RTX 4080 Laptop GPU", "total_gb": 12.0, "free_gb": 10.7, "util_pct": 4, "temp_c": 50})

    def test_garbage_or_missing_values_give_none_not_a_crash(self):
        for text in ("", "No devices were found", "n, [N/A], [N/A], 1, 2", "a, b, c"):
            self.assertIsNone(ex.parse_gpu(text))

    def test_live_status_is_none_or_a_complete_record(self):
        g = ex.gpu_status()
        self.assertTrue(g is None or {"name", "total_gb", "free_gb", "util_pct", "temp_c"} <= set(g))


if __name__ == "__main__":
    unittest.main()
