import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from auto_promotion.account_blocks import observe
from auto_promotion.alert_relay import AlertSettings
from auto_promotion.alert_service import AlertService
from auto_promotion.models import canonical
from auto_promotion.store import Store


class XVerificationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.business = Store(Path(folder.name) / "publishing.db")
        self.now = time.time()
        self.relay = Mock()
        self.relay.send.return_value = {"state": "accepted", "http": 200}
        self.service = self.new_service()
        self.service.x_verification.simulated = True
        self.service.collect()

    def new_service(self):
        return AlertService(
            self.business.path,
            settings=AlertSettings(key="test-key", enabled=True),
            relay=self.relay,
            clock=lambda: self.now,
            x_verification=True,
        )

    def queue(self, item="post-1", *, action="post", mode="live", due_in=0):
        with self.business.connect(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO accounts(id,platform,label,backend_label,mode,daily_limit,"
                "hourly_limit,min_interval) VALUES('x-sample','x','@demo_x','example',?,5,3,480)",
                (mode,),
            )
            db.execute(
                "INSERT OR IGNORE INTO tasks(id,name,mode,account_ids,account_snapshot,policy,"
                "policy_hash,state,phase,manifest_hash,created_at,updated_at) "
                "VALUES('AP-DEMO-X','Simulated X publishing',?,'[\"x-sample\"]','[]','{}',"
                "'policy','active','ready','hash',?,?)",
                (mode, self.now, self.now),
            )
            position = db.execute("SELECT count(*) FROM items").fetchone()[0]
            db.execute(
                "INSERT INTO items(id,task_id,account_id,position,payload,payload_hash,due_at) "
                "VALUES(?,'AP-DEMO-X','x-sample',?,?,'hash',?)",
                (item, position, canonical({"action": action}), self.now + due_in),
            )
            db.execute(
                "INSERT INTO execution_jobs(id,kind,reference_id,task_id,account_id,pool,route,"
                "version,available_at,expires_at,created_at,updated_at) "
                "VALUES(?,'send',?,'AP-DEMO-X','x-sample','x.desktop','test','test',?,?,?,?)",
                (f"job-{item}", item, self.now + due_in, self.now + 3600, self.now, self.now),
            )

    def block(self, reason="x_challenge", *, observation=None):
        self.now += 1
        result = {"account_block_reason": reason}
        if observation:
            result["account_block_event_id"] = observation
        with self.business.connect(write=True) as db:
            return observe(
                db, "x-sample", result, now=self.now, operation="health", task_id="AP-DEMO-X"
            )

    def tick(self):
        self.assertTrue(self.service.collect())
        return self.service.drain()

    def test_one_message_across_items_fresh_evidence_and_restart(self):
        self.queue()
        self.queue("post-2")
        first = self.block()
        self.assertEqual(self.tick(), 1)
        again = self.block(observation="second-observation")
        self.assertEqual(first["since"], again["since"])
        self.assertGreater(again["generation"], first["generation"])
        self.assertEqual(self.tick(), 0)
        self.service = self.new_service()
        self.assertEqual(self.tick(), 0)
        self.relay.send.assert_called_once()
        message = self.relay.send.call_args.args[0]
        self.assertIn("受影响条目 2", message)
        self.assertIn("【测试 · 模拟事件】", message)
        self.assertEqual(self.service.store.status()["queue"], {})

    def test_a_new_episode_after_clear_can_alert_again(self):
        self.queue()
        self.block()
        self.assertEqual(self.tick(), 1)
        with self.business.connect(write=True) as db:
            db.execute("UPDATE account_blocks SET state='cleared' WHERE account_id='x-sample'")
        self.assertEqual(self.tick(), 0)
        self.block()
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.relay.send.call_count, 2)

    def test_login_required_yields_no_message(self):
        self.queue()
        self.block("x_login_required")
        self.assertEqual(self.tick(), 0)

    def test_reply_yields_no_message(self):
        self.queue(action="reply")
        self.block()
        self.assertEqual(self.tick(), 0)

    def test_phone_task_yields_no_message(self):
        self.queue()
        self.block()
        with self.business.connect(write=True) as db:
            db.execute("UPDATE tasks SET policy=?", (canonical({"execution_method": "phone"}),))
        self.assertEqual(self.tick(), 0)

    def test_block_from_before_enable_is_not_replayed(self):
        self.queue()
        self.block()
        self.now += 30
        service = AlertService(
            self.business.path,
            state_path=Path(self.business.path).with_name("fresh-alerts.db"),
            settings=AlertSettings(key="test-key", enabled=True),
            relay=self.relay,
            clock=lambda: self.now,
            x_verification=True,
        )
        self.assertTrue(service.collect())
        self.assertEqual(service.drain(), 0)

    def test_future_post_yields_no_message_until_due(self):
        self.queue(due_in=120)
        self.block()
        self.assertEqual(self.tick(), 0)
        self.now += 120
        self.assertEqual(self.tick(), 1)

    def test_unknown_submission_uses_attempt_and_alerts_once(self):
        self.queue()
        self.block()
        with self.business.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='completed'")
            db.execute("UPDATE items SET status='unknown' WHERE id='post-1'")
            db.execute("UPDATE execution_jobs SET state='done' WHERE reference_id='post-1'")
            db.execute(
                "INSERT INTO attempts(id,item_id,account_id,task_id,target_key,user_key,mode,"
                "started_at,finished_at,outcome) VALUES('try','post-1','x-sample','AP-DEMO-X',"
                "'target','user','live',?,?,'unknown')",
                (self.now - 1, self.now),
            )
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.business.one("SELECT status FROM items")["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
