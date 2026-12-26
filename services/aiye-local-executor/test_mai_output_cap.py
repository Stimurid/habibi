"""bug-01MAC0J09KGNBKX7GWQERHG13W: qwen3.8-27b spent a 16384 output cap on reasoning alone (finish=length, 0 visible chars)."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import unittest

import executor


class MaiOutputCap(unittest.TestCase):
    def test_reasoning_model_has_room_beyond_16k(self):
        self.assertGreaterEqual(executor.MAI_MODELS["qwen3.8-27b"]["limit"]["output"], 32768)


if __name__ == "__main__":
    unittest.main()
