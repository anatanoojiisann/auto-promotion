import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from auto_promotion.dispatcher import AccountBusy, AccountLanes
from auto_promotion.core import Engine
from auto_promotion.local_api import overview
from auto_promotion.store import Store


RESOURCE = 'desktop:tabbit:test'


class TabbitContentionTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.store = Store(Path(workspace.name) / 'test.db')
        self.lanes = AccountLanes(self.store)
        with self.store.connect(write=True) as db:
            db.executemany(
                'INSERT INTO accounts(id,platform,label,backend_label,mode,daily_limit,hourly_limit,min_interval) '
                'VALUES(?,?,?,?,?,?,?,?)',
                [(account, platform, account, account, 'simulation', 10, 1, 120) for account, platform in (
                    ('sample-facebook', 'facebook'), ('sample-x', 'x'), ('unrelated', 'x'),
                )],
            )

    def contention(self):
        row = self.store.one("SELECT details FROM audit WHERE kind='execution.read_contention'")
        return json.loads(row['details'])

    def test_read_waits_for_other_account_on_shared_tabbit(self):
        blocked = threading.Event()
        original_claim = self.lanes._claim

        def note_contention(*args, **kwargs):
            try:
                return original_claim(*args, **kwargs)
            except AccountBusy:
                blocked.set()
                raise

        def read_once():
            with self.lanes.acquire('sample-facebook', resource=RESOURCE, read_wait_seconds=2):
                return self.store.one('SELECT account_id FROM account_lanes')['account_id']

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.lanes, '_claim', note_contention):
            with self.lanes.acquire('sample-x', resource=RESOURCE):
                read = pool.submit(read_once)
                self.assertTrue(blocked.wait(timeout=1))
                self.assertFalse(read.done())
                with self.lanes.acquire('unrelated', resource='desktop:edge:test'):
                    pass
            self.assertEqual(read.result(timeout=2), 'sample-facebook')

        entry = self.contention()
        self.assertEqual((entry['scope'], entry['holder_account_id'], entry['outcome']),
                         ('browser_resource', 'sample-x', 'acquired'))

    def test_read_yields_to_already_leased_send_on_shared_tabbit(self):
        now = time.time()
        with self.store.connect(write=True) as db:
            db.execute(
                'INSERT INTO execution_jobs(id,kind,reference_id,task_id,account_id,pool,route,version,'
                'available_at,expires_at,state,owner,lease_until,created_at,updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                ('send-1', 'send', 'item-1', 'task-1', 'sample-x', 'x.tabbit',
                 json.dumps({'resource': RESOURCE}), 'v1', now, now + 60,
                 'leased', 'worker', now + 60, now, now),
            )
        with self.assertRaisesRegex(AccountBusy, '^AccountBusy$'):
            with self.lanes.acquire('sample-facebook', resource=RESOURCE, read_wait_seconds=0.05):
                self.fail('Browser read started before the leased send was released')

        entry = self.contention()
        self.assertEqual((entry['scope'], entry['holder_account_id'], entry['holder_task_id'], entry['outcome']),
                         ('leased_outbound_job', 'sample-x', 'task-1', 'timed_out'))
        self.assertIsNone(self.store.one('SELECT * FROM account_lanes'))
        engine = Engine(self.store, unittest.mock.Mock())
        diagnostic, = overview(engine)['read_contention']
        self.assertEqual(diagnostic['holder_task_id'], 'task-1')
        self.assertGreaterEqual(diagnostic['observed_at'], now)
