"""DBOS integration on disposable SQLite. The simulated MCP never opens a browser."""

import asyncio
import copy
import os
import unittest
from unittest.mock import patch

import test_local_delivery as fixtures
from continuation import put, value
from delivery_state import advance
from delivery_time import eligible, iso, timestamp
from delivery_worker import finish, resume, step
from durable_delivery import drive, location, notify_change
from local_delivery import Stopped, authorize, load_run, mark, preview, retime, status, stop
from site_config import FB_PRIMARY, NS_CAP, POOL, X_SECONDARY
from statemachine.exceptions import TransitionNotAllowed

X_PRIMARY = fixtures.X_PRIMARY


class Durable(unittest.TestCase):
    def setUp(self):
        self.t = t = fixtures.Delivery()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.q = t.q

    def eight(self, depth=1):
        t = self.t
        self.enterContext(patch.dict(NS_CAP, {X_SECONDARY: 0}))
        self.enterContext(patch.dict(POOL, {"x": POOL["x"] | {X_SECONDARY}}))
        for owner in NS_CAP:
            if owner not in t.accounts:
                model = X_PRIMARY if owner in POOL["x"] else FB_PRIMARY
                t.accounts[owner] = dict(
                    t.accounts[model], id=owner, identity_hash="identity-" + owner
                )
        with self.q.db:
            put(
                self.q,
                "plan",
                dict(value(self.q, "plan"), accounts=list(t.accounts), brand="aurax"),
            )
        self.assertEqual(len(t.accounts), 8)
        for _ in range(depth):
            for owner in t.accounts:
                t.seed(owner)

    def grant(self, **window):
        t = self.t
        p = asyncio.run(preview(self.q, None, list(t.tasks), t.invoke, **window))
        t.digest, t.packet_used = p["digest"], p
        t.token = authorize(self.q, p, t.digest)
        return p

    async def work(self, owner):
        t = self.t
        return await step(self.q, None, t.token, account=owner, reader=t.reader, invoke=t.invoke)

    def test_eight_by_eight_durable_accounts(self):
        t = self.t
        t.now = timestamp("2026-12-20T01:59:00+08:00")
        self.eight(8)
        self.grant(starts_at=iso(t.now + 60), until=iso(t.now + 12 * 3600))
        self.assertEqual(t.tick()["counts"], {"waiting": 64})
        self.assertFalse(t.started)
        t.now += 60
        # Keep all mock clocks in sync without replacing the DBOS scheduler or sleeping for hours.
        events = [asyncio.Event() for _ in range(8)]
        counts = dict.fromkeys(t.accounts, 0)
        intervals = []

        async def work(owner):
            index = counts[owner]
            if index:
                intervals.append(t.now - t.accounts[owner]["next_at"])
            await self.work(owner)
            counts[owner] += 1
            if min(counts.values()) == index + 1:
                t.now += 1750
                events[index].set()
            await events[index].wait()

        asyncio.run(asyncio.wait_for(drive(t.q, t.token, work), 60))
        result = finish(t.q, t.token)
        self.assertEqual(result["counts"], {"confirmed": 64})
        self.assertEqual(set(counts.values()), {8})
        self.assertEqual(intervals, [0] * 56)
        self.assertCountEqual(t.tasks.keys(), t.started)
        self.assertTrue(location(t.q, value(t.q, "delivery")).is_file())
        self.assertEqual(t.q.db.execute("SELECT count(*) FROM authorizations").fetchone()[0], 64)

    def test_late_entry_all_eight_and_exclusive_cutoff(self):
        t = self.t
        t.now = timestamp("2026-12-20T01:59:00+08:00")
        self.eight(2)
        start = t.now + 60
        self.grant(starts_at=iso(start), until=iso(start + 301))
        t.now = start + 300
        self.assertEqual(t.tick()["counts"]["confirmed"], 8)
        t.now += 1
        self.assertEqual(t.tick()["counts"], {"confirmed": 8, "held": 8})
        self.assertEqual(len(set(t.started)), 8)
        self.assertEqual(len(t.started), 8)

    def test_control_message_interrupts_real_dbos_timer(self):
        t = self.t
        t.seed()
        self.grant(starts_at=iso(t.now + 120))
        with t.q.db:
            put(t.q, "delivery", dict(value(t.q, "delivery"), connected=True))

        async def exercise():
            job = asyncio.create_task(drive(t.q, t.token, self.work))
            try:
                # Wait for DBOS to save the first timer decision.
                from dbos import DBOS
                from durable_delivery import lanes

                wid = lanes(value(t.q, "delivery"))[X_PRIMARY]
                for _ in range(100):
                    await asyncio.sleep(0.05)
                    if job.done():
                        await job
                        self.fail("Timer exited before the authorized start")
                    if await DBOS.list_workflow_steps_async(wid):
                        break
                else:
                    self.fail("Missing durable wait")
                self.assertFalse(t.started)
                changed = retime(t.q, t.digest, starts_at=iso(t.now))
                self.assertNotEqual(t.digest, changed["digest"])
                self.assertEqual(notify_change(t.q), "notified")
                await asyncio.wait_for(job, 8)
            finally:
                if not job.done():
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)

        asyncio.run(exercise())
        self.assertEqual(finish(t.q, t.token)["counts"], {"confirmed": 1})
        self.assertEqual(len(t.started), 1)

    def test_retime_preserves_native_interval_and_quiet_bound(self):
        t = self.t
        t.seed()
        t.accounts[X_PRIMARY]["next_at"] = t.now + 1800
        self.grant(until=iso(t.now + 3600))
        t.tick()
        old = copy.deepcopy(value(t.q, "delivery"))
        result = retime(t.q, t.digest, until="2026-12-20T16:00:00+08:00")
        self.assertEqual(result["timing"]["open_until_exclusive"], "2026-12-20T14:00:00+08:00")
        self.assertEqual(result["accounts"][X_PRIMARY]["next_eligible"], iso(t.now + 1800))
        self.assertEqual(old["packet"]["entries"], value(t.q, "delivery")["packet"]["entries"])
        self.assertRaises(Stopped, retime, t.q, t.digest, until=iso(t.now + 3900))
        retime(t.q, result["digest"], until=iso(t.now + 600))
        self.assertEqual(t.tick()["counts"], {"held": 1})
        self.assertFalse(t.started)

    def test_native_end_rejects_extension_atomically(self):
        t = self.t
        end = iso(t.now + 1800)
        with t.q.db:
            put(t.q, "plan", dict(value(t.q, "plan"), preparation_window={"until": end}))
        tid = t.seed()
        task = t.tasks[tid]
        task["items"][0].update(due_at=t.now)
        task["progress"].update(deadline=t.now + 1800, earliest_execution_at=t.now)
        self.grant(until=iso(t.now + 600))
        before = value(t.q, "delivery")
        self.assertRaises(ValueError, retime, t.q, t.digest, until=iso(t.now + 1801))
        self.assertEqual(before, value(t.q, "delivery"))
        self.assertFalse(t.started)

    def test_pause_while_checking_rechecks_and_fences_old_worker(self):
        t = self.t
        tid = t.seed()
        p = self.grant()
        mark(t.q, t.token, p["entries"][0], "checking")
        self.assertRaises(Stopped, retime, t.q, t.digest, until=iso(t.now + 600))
        self.assertEqual(stop(t.q, t.digest, state="paused")["tasks"][tid]["state"], "waiting")
        changed = retime(t.q, t.digest, until=iso(t.now + 600))
        self.assertRaises(Stopped, resume, t.q, t.digest)
        old = t.token
        t.token = resume(t.q, changed["digest"])
        self.assertRaises(Stopped, load_run, t.q, old)
        self.assertEqual(t.tick()["counts"], {"confirmed": 1})
        self.assertEqual(t.started, [tid])

    def test_pause_after_intent_only_verifies_original_task(self):
        t = self.t
        tid = t.seed()
        self.grant()
        invoke = t.invoke

        async def interrupted(client, method, **kw):
            result = await invoke(client, method, **kw)
            if method == "start_task":
                stop(t.q, t.digest, state="paused")
            return result

        t.invoke = interrupted
        self.assertRaises(Stopped, t.tick)
        self.assertEqual(status(t.q)["receipt_only"], [tid])
        t.token = resume(t.q, t.digest)
        self.assertEqual(t.tick()["counts"], {"confirmed": 1})
        self.assertEqual(t.started, [tid])
        self.assertRaises(Stopped, resume, t.q, t.digest)

    def test_expired_during_preflight_cannot_commit_intent(self):
        t = self.t
        t.seed()
        self.grant(until=iso(t.now + 60))
        t.on_prepare = lambda task: setattr(t, "now", t.now + 60)
        self.assertEqual(t.tick()["counts"], {"held": 1})
        self.assertEqual(t.q.db.execute("SELECT count(*) FROM authorizations").fetchone()[0], 0)
        self.assertFalse(t.started)

    def test_unregistered_account_isolated_and_shared_browser_serial(self):
        t = self.t
        for owner in t.accounts:
            t.seed(owner)
        self.grant()
        t.accounts[X_PRIMARY]["local_dispatch"] = dict(required=True, registered=False)
        overlap = []

        async def work(owner):
            if overlap:
                raise RuntimeError("Concurrent use of shared browser")
            overlap.append(owner)
            try:
                await asyncio.sleep(0)
                await self.work(owner)
            finally:
                overlap.remove(owner)

        asyncio.run(drive(t.q, t.token, work, dict.fromkeys(t.accounts, "shared")))
        self.assertEqual(finish(t.q, t.token)["counts"], {"confirmed": 2, "blocked": 1})
        self.assertEqual(len(t.started), 2)

    def test_integrity_failure_cannot_leave_orphan_running(self):
        t = self.t
        t.seed()
        self.grant()
        t.accounts[X_PRIMARY]["identity_hash"] = "changed"
        asyncio.run(drive(t.q, t.token, self.work))
        self.assertEqual(status(t.q)["state"], "suspended")
        self.assertRaises(Stopped, resume, t.q, t.digest)
        self.assertFalse(t.started)

    def test_changed_manifest_after_transport_failure_never_retries(self):
        t = self.t
        tid = t.seed()
        self.grant()
        t.outcome = "timeout"
        self.assertEqual(t.tick()["counts"], {"receipt_only": 1})
        t.tasks[tid]["manifest_hash"] = None
        self.assertEqual(t.tick()["counts"], {"unknown": 1})
        self.assertEqual(t.started, [tid])
        self.assertRaises(Stopped, resume, t.q, t.digest)

    def test_legacy_binding_has_no_automatic_migration(self):
        t = self.t
        t.seed()
        with t.q.db:
            t.q.db.execute(
                "UPDATE settings SET v=json_remove(v,'$.engine') WHERE k LIKE 'staged:%'"
            )
        self.assertRaisesRegex(ValueError, "Legacy", self.grant)
        self.assertFalse(t.started)

    def test_preview_reports_native_waits_and_holds_without_start(self):
        t = self.t
        t.seed()
        t.seed(FB_PRIMARY)
        t.accounts[X_PRIMARY]["next_at"] = t.now + 1800
        t.accounts[FB_PRIMARY]["local_dispatch"] = dict(required=True, registered=False)
        packet = t.packet()
        lanes = packet["timing"]["accounts"]
        self.assertEqual(lanes[X_PRIMARY]["next_eligible"], iso(t.now + 1800))
        self.assertEqual(lanes[FB_PRIMARY]["issue"], "LocalPrimaryAccountNotAuthorized")
        self.assertIsNone(lanes[FB_PRIMARY]["next_eligible"])
        self.assertEqual(status(t.q)["state"], "idle")
        self.assertFalse(t.started)

    def test_dead_worker_is_visible_without_reviving_it(self):
        t = self.t
        t.seed()
        self.grant()
        with t.q.db:
            put(t.q, "delivery", dict(value(t.q, "delivery"), pid=42))
        with patch("psutil.pid_exists", return_value=False):
            result = status(t.q)
        self.assertEqual(result["state"], "interrupted")
        self.assertTrue(result["recovery_required"])
        self.assertIsNone(result["accounts"][X_PRIMARY]["next_eligible"])
        self.assertFalse(t.started)

    def test_no_cloud_or_implicit_resume(self):
        t = self.t
        t.seed()
        self.grant()
        with patch.dict(os.environ, DBOS__CLOUD="true"):
            self.assertRaises(Stopped, asyncio.run, drive(t.q, t.token, self.work))
        stop(t.q, t.digest)
        self.assertRaises(Stopped, resume, t.q, t.digest)
        self.assertRaises(Stopped, retime, t.q, t.digest, until=iso(t.now + 3600))
        self.assertFalse(t.started)

    def test_cannot_leave_terminal_or_fake_verified_receipt(self):
        for state in ("confirmed", "unknown", "held", "pending_admin_approval", "blocked"):
            run = {"tasks": {"one": {"state": state}}}
            self.assertRaises(TransitionNotAllowed, advance, run, "checking", "one")
        run = {"tasks": {"one": {"state": "waiting"}}}
        self.assertRaises(TransitionNotAllowed, advance, run, "confirmed", "one")
        self.assertRaises(TransitionNotAllowed, advance, run, "receipt_only", "one", intent=True)

    def test_dst_both_coasts_and_half_open_boundaries(self):
        for date, close, following in [
            ("2026-03-08", 14, "2026-03-09T00:00:00+08:00"),
            ("2026-11-01", 13, "2026-11-02T01:00:00+08:00"),
            ("2026-07-19", 13, "2026-07-20T00:00:00+08:00"),
            ("2026-12-19", 14, "2026-12-20T01:00:00+08:00"),
        ]:
            end = timestamp(f"{date}T{close}:00:00+08:00")
            self.assertEqual(eligible(end - 1), (end - 1, end))
            self.assertIsNone(eligible(end, {"until": following}))
            self.assertEqual(iso(eligible(end)[0]), following)
