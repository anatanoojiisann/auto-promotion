"""Transient queue locks must not revive or abandon a valid send lease."""
import sqlite3
import threading
import time
import unittest
from types import SimpleNamespace

import test_persistent_pools as fixtures

from auto_promotion.queue_store import JobQueue
from auto_promotion.store import Store


class LeaseHeartbeatTests(unittest.TestCase):
    def queue_with_renew(self, renew):
        queue = JobQueue.__new__(JobQueue)
        queue.store = SimpleNamespace(locked=Store.locked)
        queue.renew = renew
        return queue

    def test_transient_database_lock_does_not_stop_renewal(self):
        renewed = threading.Event()
        calls = []
        def renew(job):
            calls.append(job)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            renewed.set()
            return True
        queue = self.queue_with_renew(renew)
        with queue.heartbeat({"id": "fixture"}, interval=0.01):
            self.assertTrue(renewed.wait(1))
        self.assertGreaterEqual(len(calls), 2)

    def test_non_lock_error_still_stops_renewal(self):
        called = threading.Event()
        calls = []
        def renew(job):
            calls.append(job)
            called.set()
            raise sqlite3.OperationalError("unrelated database error")
        queue = self.queue_with_renew(renew)
        with queue.heartbeat({"id": "fixture"}, interval=0.01):
            self.assertTrue(called.wait(1))
            time.sleep(0.05)
        self.assertEqual(len(calls), 1)

    def test_expired_lease_is_not_revived(self):
        fixture = fixtures.PersistentPoolTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        task, _ = fixture.ready()
        queue = JobQueue(fixture.engine)
        queue.sync(task["id"])
        job = queue.claim("simulation.x", "fixture-owner")
        self.assertIsNotNone(job)
        with fixture.store.connect(write=True) as db:
            db.execute("UPDATE execution_jobs SET lease_until=? WHERE id=?", (fixture.engine.clock() - 1, job["id"]))
        self.assertFalse(queue.renew(job))
        saved = fixture.store.one("SELECT lease_until FROM execution_jobs WHERE id=?", (job["id"],))
        self.assertLess(saved["lease_until"], fixture.engine.clock())


if __name__ == "__main__":
    unittest.main()
