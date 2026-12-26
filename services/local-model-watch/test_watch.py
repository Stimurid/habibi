import unittest
from datetime import datetime, timezone
import watch as w

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
def m(i, day, **kw): return {"id": i, "createdAt": f"2026-12-{day:02d}T00:00:00.000Z", "downloads": kw.get("d", 5), "likes": 1}

class WatchTests(unittest.TestCase):
    def test_new_models_only_and_dedup(self):
        found = [m("a/Qwen5-40B-A4B-Uncensored-GGUF", 10), m("a/Qwen5-40B-A4B-Uncensored-GGUF", 10), m("b/Old-30B-Uncensored", 1), m("c/Seen-30B-Uncensored", 11)]
        got = w.pick_new(found, {"c/Seen-30B-Uncensored"}, datetime(2026, 12, 5, tzinfo=timezone.utc))
        self.assertEqual([c["id"] for c in got], ["a/Qwen5-40B-A4B-Uncensored-GGUF"])
        self.assertTrue(got[0]["moe"])

    def test_small_and_format_noise_is_skipped(self):
        found = [m("a/Tiny-3B-Uncensored", 10), m("a/Big-35B-Uncensored-NVFP4", 10), m("a/Big-35B-Uncensored-LoRA", 10), m("a/Good-27B-Uncensored", 10)]
        got = w.pick_new(found, set(), datetime(2026, 12, 5, tzinfo=timezone.utc))
        self.assertEqual([c["id"] for c in got], ["a/Good-27B-Uncensored"])

    def test_params_and_moe_from_name(self):
        self.assertEqual(w.params_b("x/Qwen4-35B-A3B-U"), 35.0)
        self.assertEqual(w.params_b("x/Llama-3.2-1B"), 1.0)
        self.assertIsNone(w.params_b("x/Mystery-Model"))
        self.assertTrue(w.is_moe("x/Gemma4-26B-A4B"))
        self.assertFalse(w.is_moe("x/Qwen3.8-27B"))

    def test_verdict(self):
        self.assertIn("не влезет", w.verdict({"moe": True, "files": [("a.gguf", 40.0), ("b.gguf", 50.0)]}))
        self.assertIn("легче текущей", w.verdict({"moe": True, "files": [("a.gguf", 20.0), ("b.gguf", 30.0)]}))
        self.assertIn("плотная", w.verdict({"moe": False, "files": [("a.gguf", 20.0)]}))

    def test_shards_are_summed_and_helpers_dropped(self):
        got = w.group_quants([("M-Q4_K_M-00001-of-00002.gguf", 20_000_000_000), ("M-Q4_K_M-00002-of-00002.gguf", 10_000_000_000),
                              ("M-IQ3_XXS.gguf", 12_000_000_000), ("mmproj-M-f16.gguf", 900_000_000), ("sub/M-Q8_0.gguf", 40_000_000_000)])
        self.assertEqual(got, [("IQ3_XXS", 12.0), ("Q4_K_M", 30.0), ("Q8_0", 40.0)])

    def test_render_empty_and_full(self):
        self.assertIn("Новых подходящих нет", w.render([], NOW, "2026-12-12"))
        c = {"id": "a/X-30B", "created": "2026-12-10", "downloads": 3, "likes": 1, "moe": True, "params_b": 30.0, "files": [("X-Q4.gguf", 18.0)]}
        self.assertIn("a/X-30B", w.render([c], NOW, "2026-12-12"))

if __name__ == "__main__":
    unittest.main()
