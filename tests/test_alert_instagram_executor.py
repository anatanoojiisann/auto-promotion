import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from auto_promotion.alert_relay import AlertSettings
from auto_promotion.alert_service import AlertService
from auto_promotion.store import Store

TASK = "AP-IG1"
ACCOUNT = "acc-ig1"


class InstagramExecutorAlertTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.business = Store(root / "promotion.db")
        self.worker_dir = root / "residents" / TASK
        self.worker_dir.mkdir(parents=True)
        self.now = 1795679000
        self.relay = Mock()
        self.relay.send.return_value = {"state": "accepted", "http": 200}
        self.service = self.new_service()
        with self.business.connect(write=True) as db:
            db.execute("UPDATE meta SET value='0' WHERE key='global_stop'")
            db.execute(
                "INSERT INTO accounts(id,platform,label,backend_label,mode,daily_limit,hourly_limit,min_interval)"
                " VALUES(?,'instagram','@demo_ig','example','live',30,2,1800)", (ACCOUNT,)
            )
            db.execute(
                "INSERT INTO tasks(id,name,mode,account_ids,account_snapshot,policy,policy_hash,"
                "state,phase,manifest_hash,created_at,updated_at)"
                " VALUES(?,'Fixture','live','[]','[]',?,'hash','active','ready','frozen',?,?)",
                (TASK, '{"execution_channel":"local"}', self.now, self.now),
            )
            db.execute(
                "INSERT INTO items(id,task_id,account_id,position,payload,payload_hash,due_at)"
                " VALUES('item-1',?,?,0,?,'hash',?)",
                (TASK, ACCOUNT, '{"text":"PRIVATE_FIXTURE_TEXT"}', self.now - 600),
            )
            db.execute(
                "INSERT INTO execution_jobs(id,kind,reference_id,task_id,account_id,pool,route,version,"
                "available_at,expires_at,created_at,updated_at)"
                " VALUES('job-1','send','item-1',?,?,'instagram.desktop','test','test',?,?,?,?)",
                (TASK, ACCOUNT, self.now - 600, self.now + 3600, self.now, self.now),
            )

    def new_service(self):
        return AlertService(
            self.business.path, settings=AlertSettings(enabled=True, key="fixture"),
            clock=lambda: self.now, relay=self.relay, instagram_status_dir=self.worker_dir.parent,
        )

    def worker(self, status, *, age=0, detail=None):
        data = {
            "task_id": TASK,
            "account_id": ACCOUNT,
            "state": status,
            "detail": detail,
            "heartbeat_at": self.now - age,
        }
        (self.worker_dir / "status.json").write_text(json.dumps(data), encoding="utf-8")

    def collect(self):
        self.service.instagram_executor.collect()

    def test_database_exit_uses_existing_relay_once_across_restarts_and_rearms_after_recovery(self):
        self.worker("error", detail="OperationalError")
        self.collect()
        self.assertEqual(self.service.drain(), 1)
        self.service = self.new_service()
        self.collect()
        self.assertEqual(self.service.drain(), 0)
        first = self.relay.send.call_args.args[0]
        self.assertIn("数据库错误", first)
        self.assertIn(TASK, first)
        self.assertNotIn("PRIVATE_FIXTURE_TEXT", first)
        self.now += 30
        self.worker("checking")
        self.collect()
        self.now += 30
        self.worker("error", detail="untrusted diagnostic from browser")
        self.collect()
        self.assertEqual(self.service.drain(), 1)
        self.assertNotIn("untrusted diagnostic", self.relay.send.call_args.args[0])

    def test_stale_heartbeat_only_alerts_after_eligible_grace_and_closes_pending_on_pause(self):
        self.worker("waiting", age=420, detail="schedule_or_account_pacing")
        with self.business.connect(write=True) as db:
            db.execute("UPDATE accounts SET cooldown_until=?", (self.now + 180,))
        self.collect()
        self.now += 479
        self.collect()
        self.assertEqual(self.service.drain(), 0)
        self.now += 1
        self.collect()
        self.assertEqual(self.service.status()["instagram_executor"]["queue"], {"pending": 1})
        with self.business.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='paused'")
        self.collect()
        self.assertEqual(self.service.drain(), 0)
        self.assertEqual(self.service.status()["instagram_executor"]["queue"], {"expired": 1})

    def test_fresh_heartbeat_and_explicit_worker_stop_are_silent(self):
        self.worker("waiting", detail="schedule_or_account_pacing")
        self.collect()
        self.worker("error", detail="OperationalError")
        (self.worker_dir / "stop").touch()
        self.collect()
        self.assertEqual(self.service.drain(), 0)


if __name__ == "__main__":
    unittest.main()
