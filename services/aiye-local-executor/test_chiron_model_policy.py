import test_support
import unittest

from chiron_model_policy import ALLOWLIST, Decision, check, is_active


def active_spec():
    return {"project_target": "Chiron-Didakt"}


class ChironModelPolicyTests(unittest.TestCase):
    def test_scope_is_trimmed_and_case_insensitive(self):
        self.assertTrue(is_active({"project_target": "  cHiRoN-DiDaKt  "}))
        self.assertTrue(is_active({"policy_key": " CHIRON-DIDAKT "}))

    def test_unrelated_project_is_inactive(self):
        spec = {"project_target": "Other", "policy_key": "other"}
        self.assertFalse(is_active(spec))
        self.assertEqual(check(spec, "auto", "auto").action, "inactive")

    def test_every_exact_allowed_model_passes(self):
        for model_id in ALLOWLIST:
            with self.subTest(model_id=model_id):
                decision = check(active_spec(), model_id, model_id)
                self.assertEqual(decision, Decision(
                    "allow", "EXACT_MODEL_ALLOWED", model_id, model_id
                ))

    def test_missing_requested_or_effective_blocks(self):
        for requested, effective in [
            (None, "mai/qwen3.8-27b"),
            ("", "mai/qwen3.8-27b"),
            ("mai/qwen3.8-27b", None),
            ("mai/qwen3.8-27b", " "),
        ]:
            with self.subTest(requested=requested, effective=effective):
                self.assertEqual(
                    check(active_spec(), requested, effective).action, "block"
                )

    def test_disallowed_identifiers_block(self):
        blocked = [
            "unknown",
            "auto",
            "cheap",
            "default",
            "mai/qwen3.8-flash-next",
            "gemini-3.5-flash-lite",
            "microsoft/Phi-4",
            "qwen/Qwen3-VL-2B-Instruct",
        ]
        for model_id in blocked:
            with self.subTest(model_id=model_id):
                self.assertEqual(
                    check(active_spec(), model_id, model_id).action, "block"
                )

    def test_allowed_requested_with_different_effective_blocks(self):
        self.assertEqual(
            check(
                active_spec(),
                "mai/qwen3.8-27b",
                "mai/qwen3.8-flash-next",
            ).reason,
            "EFFECTIVE_MODEL_MISMATCH",
        )

    def test_substrings_and_case_variants_do_not_pass(self):
        for model_id in ALLOWLIST:
            for changed in (model_id[:-1], model_id[1:], model_id.upper(),
                            " " + model_id, model_id + " "):
                with self.subTest(model_id=model_id, changed=changed):
                    self.assertEqual(
                        check(active_spec(), changed, changed).action, "block"
                    )


if __name__ == "__main__":
    unittest.main()
