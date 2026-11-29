import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from auto_promotion.api import create_app
from auto_promotion.core import Conflict, DesktopReplyStyleConflict
from auto_promotion.mcp_server import create_server
from auto_promotion.meta_browser import MetaBrowser
from auto_promotion.meta_migration import register
from auto_promotion.models import AccountInput, ItemInput, TaskInput


class TaskPauseAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {"AP_ACCOUNTS_DIR": str(Path(temp.name) / "accounts")}))
        self.app = create_app(db_path=Path(temp.name) / "test.db", token="fixture-token")
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.engine = self.app.state.engine
        account = self.engine.add_account(
            AccountInput(platform="telegram", label="Synthetic", backend_label="fixture", mode="simulation")
        )
        self.task = self.engine.create_task(
            TaskInput(
                name="Pause audit fixture",
                account_ids=[account["id"]],
                policy={"starts_at": "2030-01-01T00:00:00Z", "ends_at": "2030-01-02T00:00:00Z"},
            )
        )
        self.task_id = self.task["id"]
        self.state_url = f"/api/tasks/{self.task_id}/state"

    def latest_pause(self):
        row = self.engine.store.one(
            "SELECT details FROM audit WHERE task_id=? AND kind='task.paused' ORDER BY id DESC",
            (self.task_id,),
        )
        return json.loads(row["details"])

    def test_pause_records_verified_api_or_workbench_source_and_optional_reason(self):
        response = self.client.post(
            self.state_url,
            headers={"Authorization": "Bearer fixture-token"},
            json={"state": "paused", "reason": "content_review"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.latest_pause()["source"], "local_api")
        self.assertEqual(self.latest_pause()["reason"], "content_review")
        self.assertEqual(self.latest_pause()["previous_state"], "draft")
        self.assertNotIn("fixture-token", json.dumps(self.latest_pause()))

        self.assertEqual(self.client.post("/api/session", headers={"X-AP-Client": "local-ui"}).status_code, 200)
        response = self.client.post(
            self.state_url, headers={"X-AP-Client": "local-ui"}, json={"state": "paused"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.latest_pause()["source"], "workbench_session")
        self.assertEqual(self.latest_pause()["previous_state"], "paused")
        self.assertNotIn("reason", self.latest_pause())

    def test_mcp_pause_is_attributed(self):
        server = create_server(self.engine)
        asyncio.run(server.call_tool("pause_task", {"task_id": self.task_id, "reason": "maintenance"}))
        self.assertEqual(self.latest_pause()["source"], "mcp")
        self.assertEqual(self.latest_pause()["reason"], "maintenance")

    def test_resume_cannot_overwrite_a_pause_arriving_during_account_checks(self):
        self.engine.change_state(self.task_id, "paused")

        def pause_during_checks(_task):
            self.engine.change_state(self.task_id, "paused", source="mcp", reason="content_review")

        with patch.object(self.engine, "_check_start_accounts", side_effect=pause_during_checks):
            with self.assertRaisesRegex(Conflict, "新的暂停指令"):
                self.engine.change_state(self.task_id, "active", source="local_api")

        self.assertEqual(self.engine.task(self.task_id)["state"], "paused")
        self.assertEqual(self.latest_pause()["reason"], "content_review")

    def test_old_frozen_facebook_reply_stays_paused_after_style_check(self):
        account_id = register(
            MetaBrowser(self.engine),
            [{
                "platform": "facebook",
                "label": "Fixture",
                "account_id": "facebook:123456789",
                "details": {
                    "connector": "tabbit",
                    "profile_url": "https://www.facebook.com/profile.php?id=123456789",
                },
            }],
        )[0]
        task = self.engine.create_task(
            TaskInput(
                name="Existing Facebook draft",
                account_ids=[account_id],
                policy={
                    "starts_at": "2030-01-01T00:00:00Z",
                    "ends_at": "2030-01-02T00:00:00Z",
                    "execution_channel": "local",
                    "execution_method": "browser",
                },
            )
        )
        item = ItemInput(
            account_id=account_id,
            action="comment",
            target="https://www.facebook.com/groups/123/posts/456/",
            text="I help promote Aurax and would like to share our new feature.",
            scheduled_at="2030-01-01T01:00:00Z",
        )
        with self.assertRaises(DesktopReplyStyleConflict):
            self.engine.set_items(task["id"], [item])
        with patch("auto_promotion.core.validate_desktop_reply_style"):
            self.engine.set_items(task["id"], [item])
            self.engine.prepare(task["id"])
        before = self.engine.change_state(task["id"], "paused")

        with (
            patch.object(self.engine, "_check_start_accounts"),
            patch.object(self.engine, "_validate_start_accounts"),
            self.assertRaises(DesktopReplyStyleConflict),
        ):
            self.engine.change_state(task["id"], "active")

        after = self.engine.task(task["id"])
        self.assertEqual(after["state"], "paused")
        self.assertEqual(after["manifest_hash"], before["manifest_hash"])
        self.assertEqual(after["items"][0]["payload"]["text"], item.text)
        self.assertIsNone(after["items"][0]["attempt_id"])
