"""No transport theatre: tests for the stage-1 RDC handoff contract."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import handoff_policy


class HandoffTests(unittest.TestCase):
    def test_accepted_rdc_handoff_blocks_status_and_log_polling(self):
        result = handoff_policy.handoff("jx-000000000001", job_path=r"C:\AI\llm\aiye-executor\jobs\jx-000000000001")
        self.assertEqual(result["execution_owner"], "LOCAL_HUB_SUPERVISOR")
        self.assertEqual(result["rdc"]["status_polling"], "FORBIDDEN")
        self.assertEqual(result["rdc"]["log_polling"], "FORBIDDEN")
        self.assertEqual(result["rdc"]["process_polling"], "FORBIDDEN")
        self.assertIn("STOP_RDC", result["next_for_remote_chat"])
        self.assertEqual(result["result"]["cloud_return_status"], "NOT_CONFIGURED")
        self.assertEqual(result["result"]["autonomous_chat_wake"], "NOT_ESTABLISHED")

    def test_cloud_route_requires_explicit_verified_https_url(self):
        with self.assertRaises(ValueError):
            handoff_policy.handoff("jx-000000000001", result_url="C:\\some\\path")
        routed = handoff_policy.handoff(
            "jx-000000000001", transport="GITHUB_ISSUE",
            result_url="https://github.com/OWNER/aorus-ecosystem/issues/101")
        self.assertEqual(routed["result"]["cloud_return_status"], "AVAILABLE")
        self.assertEqual(routed["next_for_remote_chat"], "READ_CLOUD_RECEIPT_WITHOUT_RDC_OR_WAIT")

    def test_cannot_mint_unknown_transport(self):
        with self.assertRaises(ValueError):
            handoff_policy.handoff("jx-000000000001", transport="AUTONOMOUS_WAKE")


if __name__ == "__main__":
    unittest.main()
