"""Isolated local-primary original-post contracts. No live platform calls."""

import hashlib
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from auto_promotion.adapters import AdapterRegistry, SimulationAdapter
from auto_promotion.backends.common import (
    BackendError,
    automatic_action_allowed,
    save_profile,
    verify_claim,
)
from auto_promotion.cloud_control import CloudControl, CloudUnavailable
from auto_promotion.core import Conflict, Engine
from auto_promotion.execution_channels import binding
from auto_promotion.models import AccountInput, ItemInput, Media, Policy, TaskInput, canonical
from auto_promotion.queue_store import JobQueue, job_scope
from auto_promotion.store import Store
from auto_promotion.task_channels import TaskChannelRouter, guard_context


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


class LocalOwnedPostsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {
            'AP_ACCOUNTS_DIR': str(Path(self.temp.name) / 'accounts'),
            'AP_NODE_ID': 'test-node',
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        save_profile('x', 'brand', {
            'identity':'brand', 'browser_channel':'msedge', 'automatic_actions':['reply']
        })
        self.now = 1800000000.0
        self.store = Store(Path(self.temp.name) / 'local.db')
        registry = AdapterRegistry(Path(self.temp.name), overrides={'x':SimulationAdapter()})
        self.engine = Engine(self.store, registry, live_enabled=True, clock=lambda:self.now)
        self.account = self.engine.add_account(AccountInput(
            platform='x', label='brand', backend_label='brand', mode='live',
            min_interval=120, daily_limit=5, hourly_limit=3,
        ))
        with self.store.connect(write=True) as db:
            db.execute("UPDATE accounts SET identity_hash=?,status='healthy' WHERE id=?",
                       ('a'*64,self.account['id']))
            db.execute("UPDATE meta SET value='0' WHERE key='global_stop'")
        self.account = self.engine.account(self.account['id'])

    def local_policy(self, **changes):
        return {
            'starts_at':iso(self.now-60), 'ends_at':iso(self.now+3600),
            'execution_channel':'local', 'execution_channel_source':'explicit user instruction',
            'allow_owned_x_posts':True, 'allow_local_owned_x_posts':True,
            'daily_limit':1, 'min_interval':120, **changes,
        }

    def grant(self):
        store_id = binding(self.engine)
        with self.store.connect(write=True) as db:
            mode = {'enabled':True,'node_id':'test-node','store_id':store_id,'generation':'mode'}
            db.execute("INSERT INTO meta VALUES('execution_local_primary',?)", (canonical(mode),))
            row = dict(db.execute('SELECT id,platform,mode,backend_label,identity_hash FROM accounts WHERE id=?',
                                  (self.account['id'],)).fetchone())
            row.update(node_id='test-node',store_id=store_id,generation='grant',mode_generation='mode')
            db.execute('INSERT INTO meta VALUES(?,?)',
                       ('local_primary_account:'+self.account['id'], canonical(row)))

    def task(self, **changes):
        return self.engine.create_task(TaskInput(name='explicit local original',
            account_ids=[self.account['id']],policy=self.local_policy(**changes)))

    def payload(self, **changes):
        return ItemInput(account_id=self.account['id'],action='post',target='https://x.com/brand',
                         target_owned=True,text='An original synthetic post',
                         scheduled_at=iso(self.now),**changes)

    def test_local_route_requires_explicit_task_opt_in_and_valid_ownership(self):
        with self.assertRaises(Conflict):
            self.task()
        self.grant()
        task = self.task()
        result = self.engine.set_items(task['id'],[self.payload()])
        self.assertEqual(result['items'][0]['status'],'not_attempted')
        self.assertEqual(self.engine.account(self.account['id'])['automatic_actions'],['reply'])
        self.assertEqual(len(self.store.rows('SELECT * FROM attempts')),0)

    def test_local_flag_requires_local_channel_source_and_owned_opt_in(self):
        for changes in (
            {'execution_channel':'cloud'}, {'execution_channel':'inherit','execution_channel_source':''},
            {'execution_channel_source':''}, {'allow_owned_x_posts':False},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                Policy(**self.local_policy(**changes))

    def test_local_action_permission_does_not_expand_default_or_other_accounts(self):
        account = {'platform':'x','automatic_actions':['reply']}
        self.assertFalse(automatic_action_allowed(account,'post',{'allow_owned_x_posts':True,'execution_channel':'local'}))
        self.assertTrue(automatic_action_allowed(account,'post',self.local_policy()))
        self.assertFalse(automatic_action_allowed({'platform':'x','automatic_actions':[]},'post',self.local_policy()))

    def test_local_manifest_can_only_contain_one_owned_post(self):
        self.grant()
        task=self.task()
        other=ItemInput(account_id=self.account['id'],action='post',target='https://x.com/brand',
                        target_owned=True,text='different',scheduled_at=iso(self.now+120))
        with self.assertRaises(Conflict):
            self.engine.set_items(task['id'],[self.payload(),other])
        with self.assertRaises(Conflict):
            self.engine.set_items(task['id'],[ItemInput(account_id=self.account['id'],action='post',
                target='https://x.com/other',target_owned=True,text='synthetic',scheduled_at=iso(self.now))])

    def test_changed_attachment_cannot_start_an_owned_local_post(self):
        self.grant()
        task = self.task()
        image = self.engine.media_root / 'synthetic.png'
        image.write_bytes(b'approved image bytes')
        media = Media(filename=image.name,path=str(image),mime_type='image/png',
                      sha256=hashlib.sha256(image.read_bytes()).hexdigest())
        self.engine.set_items(task['id'],[self.payload(media=[media])])
        self.engine.prepare(task['id'])
        image.write_bytes(b'changed image bytes')
        with self.assertRaises(Conflict):
            self.engine.start_task(task['id'],source='test_explicit_start')
        self.assertEqual(len(self.store.rows('SELECT * FROM attempts')),0)

    def test_local_queue_rechecks_grant_after_claim_without_contacting_cloud(self):
        self.grant()
        task=self.task()
        self.engine.set_items(task['id'],[self.payload()])
        with patch.object(self.engine,'_check_start_accounts'), patch.object(self.engine,'_validate_start_accounts'):
            self.engine.start_task(task['id'],source='test_explicit_start')
        queue=JobQueue(self.engine)
        queue.sync()
        job=queue.claim('x.edge','test-worker')
        self.assertIsNotNone(job)
        with patch.object(CloudControl,'configured',side_effect=AssertionError('cloud must not be used')):
            context,cloud=TaskChannelRouter(self.engine).prepare(job)
            self.assertIsNone(cloud)
            guard_context(self.engine,context)
            with self.store.connect(write=True) as db:
                db.execute('DELETE FROM meta WHERE key=?',('local_primary_account:'+self.account['id'],))
            with self.assertRaises(CloudUnavailable):
                guard_context(self.engine,context)
        self.assertEqual(self.engine.task(task['id'])['items'][0]['status'],'not_attempted')

    def test_native_submission_guard_checks_local_owner_and_stop(self):
        self.grant()
        task=self.task()
        item=self.engine.set_items(task['id'],[self.payload()])['items'][0]
        with patch.object(self.engine,'_check_start_accounts'), patch.object(self.engine,'_validate_start_accounts'):
            self.engine.start_task(task['id'],source='test_explicit_start')
        queue=JobQueue(self.engine)
        queue.sync()
        job=queue.claim('x.edge','test-worker')
        self.assertIsNotNone(job)
        with patch.object(CloudControl,'configured',side_effect=AssertionError('cloud must not be used')):
            context,cloud=TaskChannelRouter(self.engine).prepare(job)
            self.assertIsNone(cloud)
            with patch.dict(os.environ,{'AUTO_PROMOTION_LIVE_WRITES':'1','AP_X_OWNER':'auto-promotion'}):
                with job_scope(job):
                    claimed=self.engine._claim(item['id'],{'allowed':True})
                self.assertIsNotNone(claimed)
                request={'platform':'x','account':'brand','account_id':self.account['id'],
                         'database':self.store.path,'operation':'execute','payload':claimed,
                         'execution_job':context}
                with patch('auto_promotion.backends.common.time.time',return_value=self.now):
                    verify_claim(request)
                    self.engine.set_stop(True)
                    with self.assertRaisesRegex(BackendError,'ExecutionStopped'):
                        verify_claim(request)
                    self.engine.set_stop(False)
                    with self.store.connect(write=True) as db:
                        db.execute('DELETE FROM meta WHERE key=?',('local_primary_account:'+self.account['id'],))
                    with self.assertRaises(BackendError):
                        verify_claim(request)


if __name__ == '__main__':
    unittest.main()
