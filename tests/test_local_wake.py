import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from auto_promotion import x_discovery_batches as discovery
from auto_promotion.adapters import AdapterRegistry
from auto_promotion.api import create_app
from auto_promotion.core import Engine
from auto_promotion.local_release_control import save
from auto_promotion.local_wake import LocalWake, WakeInput, WakeUpdate
from auto_promotion.models import AccountInput, TaskInput
from auto_promotion.store import Store


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


class LocalWakeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "wake-test.db"
        self.now = 1795788000.0
        self.engine = Engine(Store(self.db), AdapterRegistry(self.root), clock=lambda: self.now)
        self.wake = LocalWake(self.engine)
        self.reader = self.engine.add_account(AccountInput(
            platform="x", label="Reader", backend_label="reader", mode="simulation",
        ))["id"]
        self.task = self.engine.create_task(TaskInput(
            name="Scheduled review", account_ids=[self.reader],
            policy={"starts_at": iso(self.now), "ends_at": iso(self.now + 3600)},
        ))

    def review(self, after=60):
        return WakeInput(action="review_task", target_id=self.task["id"], due_at=iso(self.now + after))

    def test_persistent_pause_resume_and_acknowledge(self):
        payload = self.review()
        job = self.wake.schedule(payload)
        self.assertEqual(self.wake.schedule(payload)["id"], job["id"])
        LocalWake(self.engine).tick()
        self.assertEqual(self.wake.list()[0]["state"], "scheduled")
        self.wake.update(job["id"], WakeUpdate(action="pause"))
        self.now += 70
        LocalWake(self.engine).tick()
        self.assertEqual(self.wake.list()[0]["state"], "paused")
        self.wake.update(job["id"], WakeUpdate(action="resume"))
        restarted = Engine(Store(self.db), AdapterRegistry(self.root), clock=lambda: self.now)
        LocalWake(restarted).tick()
        self.assertEqual(self.wake.list()[0]["state"], "ready")
        self.assertEqual(self.wake.list()[0]["result"]["reason"], "task_due_for_review")
        self.assertEqual(self.engine.task(self.task["id"])["state"], "draft")
        self.assertEqual(self.engine.store.one("SELECT count(*) n FROM attempts")["n"], 0)
        self.assertEqual(self.wake.update(job["id"], WakeUpdate(action="acknowledge"))["state"], "completed")

    def test_interrupted_wake_requires_review_and_draining_defers_claim(self):
        job = self.wake.schedule(self.review())
        self.now += 90
        with self.engine.store.connect(write=True) as db:
            save(db, {"phase": "draining", "active": "active", "target": "candidate"})
        self.wake.tick()
        self.assertEqual(self.wake.list()[0]["state"], "scheduled")
        with self.engine.store.connect(write=True) as db:
            db.execute("DELETE FROM meta WHERE key='local_release_control_v1'")
            db.execute("UPDATE local_wake_jobs SET state='running',lease_token='old',lease_until=? WHERE id=?",
                       (self.now - 1, job["id"]))
        self.wake.tick()
        self.assertEqual(self.wake.list()[0]["result"], {"reason": "wake_interrupted"})

    def test_x_step_respects_backoff_and_keeps_the_same_query(self):
        snapshot = {"batch": {"name": "Saved X batch", "closed_at": None}, "queries": [{"id": "q1"}]}
        with patch.object(discovery, "get", return_value=snapshot):
            job = self.wake.schedule(WakeInput(action="step_x_discovery", target_id="batch", due_at=iso(self.now + 15)))
        self.now += 15
        step = Mock(side_effect=[
            {"state": "retry", "reason": "AccountBusy", "query_id": "q1", "retry_at": self.now + 90},
            {"state": "finished", "query_id": "q1", "observed_count": 3},
        ])
        with patch.object(discovery, "step", step):
            self.wake.tick()
            self.now += 89
            self.wake.tick()
            step.assert_called_once_with(self.engine, "batch", query_id=None)
            self.now += 1
            self.wake.tick()
            self.wake.tick()
            step.assert_called_with(self.engine, "batch", query_id="q1")
            self.assertEqual(step.call_count, 2)
        ready = self.wake.list()[0]
        self.assertEqual((ready["id"], ready["state"], ready["result"]["observed_count"]), (job["id"], "ready", 3))

    def test_workbench_endpoint_and_real_local_worker_without_a_chat(self):
        with patch.dict(os.environ, {"AUTO_PROMOTION_LIVE_WRITES": "0"}), patch(
            "auto_promotion.api.WORKER_INTERVAL_SECONDS", 0.04,
        ), patch.multiple(
            Engine, run_cycle=Mock(return_value={}), collect_statistics=Mock(return_value={}),
        ), patch("auto_promotion.task_progress.monitor"), patch("auto_promotion.discovery_service.tick"):
            app = create_app(db_path=self.db, registry=AdapterRegistry(self.root), clock=lambda: self.now,
                             worker=True, report_worker=False, token="test-token", pooled_worker=False)
            with TestClient(app) as client:
                self.assertEqual(client.get("/api/local/wakes").status_code, 401)
                self.assertEqual(client.post("/api/session", headers={"X-AP-Client": "local-ui"}).status_code, 200)
                headers = {"X-AP-Client": "local-ui"}
                request = {"action": "review_task", "target_id": self.task["id"], "due_at": iso(self.now + 2)}
                self.assertEqual(client.post("/api/local/wakes", json={**request, "due_at": "2026-12-01T16:20"},
                                             headers=headers).status_code, 422)
                created = client.post("/api/local/wakes", json=request, headers=headers)
                self.assertEqual(created.status_code, 201, created.text)
                self.now += 3
                for _ in range(50):
                    jobs = client.get("/api/local/wakes").json()["jobs"]
                    if jobs[0]["state"] == "ready":
                        break
                    time.sleep(0.02)
                self.assertEqual(jobs[0]["state"], "ready")
                self.assertEqual(app.state.engine.task(self.task["id"])["state"], "draft")
                self.assertIn("任务唤醒", client.get("/assets/local-operations.js").text)
