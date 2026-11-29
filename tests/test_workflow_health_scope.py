import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from auto_promotion import workflow_health
from auto_promotion.runtime_identity import capture_runtime


class WorkflowHealthScopeTests(unittest.TestCase):
    def test_release_runtime_identity_matches_the_updated_build(self):
        with patch.dict("os.environ", {"AP_MANAGED_RELEASE": "test-release"}):
            runtime = capture_runtime("mcp")
        self.assertEqual(runtime["release_id"], "test-release")
        self.assertEqual(len(runtime["source_fingerprint"]), 64)

    def test_migrated_phone_coordinator_is_not_reported_as_failed_or_running(self):
        engine = SimpleNamespace(store=SimpleNamespace(one=Mock()), clock=lambda: 100)
        result = workflow_health.status(engine)
        self.assertEqual(result["scope"], "phone_promotion")
        self.assertEqual(result["state"], "migrated")
        self.assertEqual(result["owner"], "phone-agent-platform")
        self.assertIsNone(result["coordinator_loop_alive"])
        self.assertEqual(result["reason"], "PhonePromotionMigrated")
        self.assertIs(result["publication_permission"], False)
        engine.store.one.assert_not_called()

    def test_configured_coordinator_still_reports_missing_and_stale_heartbeat(self):
        engine = SimpleNamespace(store=SimpleNamespace(one=Mock(return_value=None)), clock=lambda: 100)
        with patch.object(workflow_health, "_phone_workflow_migrated", return_value=False):
            missing = workflow_health.status(engine)
            self.assertIs(missing["coordinator_loop_alive"], False)
            self.assertEqual(missing["reason"], "WorkflowWorkerHeartbeatMissing")
            engine.store.one.return_value = {"value": json.dumps({"observed_at": 50})}
            self.assertIs(workflow_health.status(engine)["coordinator_loop_alive"], False)
            engine.store.one.return_value = {"value": json.dumps({"observed_at": 90})}
            fresh = workflow_health.status(engine)
            self.assertIs(fresh["coordinator_loop_alive"], True)
            self.assertIs(fresh["publication_permission"], False)


if __name__ == "__main__":
    unittest.main()
