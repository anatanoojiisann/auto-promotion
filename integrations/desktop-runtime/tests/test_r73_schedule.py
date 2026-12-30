"""Real temp SQLite schema, no sender, MCP process, browser or production DB."""

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from auto_promotion import r73_schedule as schedule
from auto_promotion.core import Engine
from auto_promotion.meta_browser import desktop_not_before
from auto_promotion.models import Policy, canonical, digest, epoch
from auto_promotion.store import Store


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()


class Retime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "isolated.sqlite"
        self.store = Store(self.path)
        self.now = epoch("2026-12-30T10:00:00+08:00")
        self.engine = SimpleNamespace(store=self.store, clock=lambda: self.now, live_enabled=True)
        self.engine._integrity = lambda db, task, stage: Engine._integrity(
            self.engine, db, task, stage
        )
        profile = patch(
            "auto_promotion.desktop_reply_style.route_for",
            return_value=SimpleNamespace(transport="desktop"),
        )
        profile.start()
        self.addCleanup(profile.stop)
        # Only synthetic flags in this temp file. No operational engine exists.
        self.put("UPDATE meta SET value='0' WHERE key='global_stop'")

    def put(self, sql, *args):
        with self.store.connect(write=True) as db:
            db.execute(sql, args)

    def seed(
        self,
        tid="a",
        platform="x",
        aid=None,
        *,
        r73=True,
        state="active",
        wake=None,
        next_at=0,
        interval=1200,
        use_limits=False,
    ):
        aid = aid or "account-" + tid
        date, until = self.now - 120, self.now + 172800
        payload = dict(
            account_id=aid,
            action="reply" if platform == "x" else "comment",
            text="Synthetic test",
            target="fixture/" + tid,
            platform=platform,
            source_author_id="fixture",
            execution_mode="automatic",
        )
        p = dict(
            project_id="aurax",
            promotion_track="high_relevance",
            execution_channel="local",
            execution_method="browser",
            dispatch_policy="desktop_window_v1",
            local_aurax_rolling=True,
            pacing_scope="account",
            starts_at=iso(date),
            ends_at=iso(until),
            min_interval=120,
            interaction_interval_seconds=[1200, 4200],
            quota_snapshot={"interaction_counts_removed": not use_limits},
            target_daily_limit=1,
            user_daily_limit=1,
            daily_limit=8,
        )
        if r73:
            suffix = int(digest(tid)[:14], 16)
            ticket = (
                "grok-20261230-01" if platform == "x" else f"muse-{platform}-20261230-0123456789ab"
            )
            p.update(
                aurax_r73=True,
                search_round_ticket=ticket,
                aurax_r73_root=f"{platform}.com#{suffix}",
            )
        p = Policy.model_validate(p).model_dump(mode="json")
        manifest = {"items": [payload]}
        snapshot = [dict(id=aid, mode="live", platform=platform, identity_hash="key-" + aid)]
        ph = digest({"accounts": snapshot, "policy": p})
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO accounts(id,platform,label,backend_label,mode,status,"
                "daily_limit,hourly_limit,min_interval,identity_hash,next_at)"
                " VALUES(?,?,?,?,'live','healthy',8,1,?,?,?)",
                (aid, platform, aid, aid, interval, "key-" + aid, next_at),
            )
            db.execute(
                "INSERT INTO tasks(id,name,mode,account_ids,account_snapshot,policy,policy_hash,"
                "state,phase,manifest,manifest_hash,created_at,updated_at)"
                " VALUES(?,?,'live',?,?,?,?,?,'ready',?,?,?,?)",
                (
                    tid,
                    tid,
                    canonical([aid]),
                    canonical(snapshot),
                    canonical(p),
                    ph,
                    state,
                    canonical(manifest),
                    digest(manifest),
                    date,
                    date,
                ),
            )
            db.execute(
                "INSERT INTO items(id,task_id,account_id,position,payload,payload_hash,due_at)"
                " VALUES(?,?,?,1,?,?,?)",
                ("item-" + tid, tid, aid, canonical(payload), digest(payload), date),
            )
            db.execute(
                "INSERT INTO execution_jobs(id,kind,reference_id,task_id,account_id,pool,route,"
                "version,available_at,expires_at,created_at,updated_at)"
                " VALUES(?,'send',?,?,?,?,?, ?,?,?,?,?)",
                (
                    "job-" + tid,
                    "item-" + tid,
                    tid,
                    aid,
                    platform + ".desktop",
                    "{}",
                    digest(payload),
                    wake or date,
                    until,
                    date,
                    date,
                ),
            )
            Store.audit(
                db,
                "task.started",
                dict(
                    actor="operator", source="codex", policy_hash=ph, manifest_hash=digest(manifest)
                ),
                tid,
                date,
            )
        return p

    def run_window(self, ids=("a",), *, start=60, end=7200, write=False):
        args = self.engine, list(ids), iso(self.now + start), iso(self.now + end)
        p = schedule.retime(*args)
        if write:
            return schedule.retime(*args, apply_digest=p["digest"])
        return p

    def blocker(self, delta=0, tid="a"):
        with self.store.connect() as db:
            return schedule.blocker(db, tid, "item-" + tid, self.now + delta)

    def test_preview_then_apply_does_not_rewrite_authority_or_account_sample(self):
        self.seed(next_at=self.now + 600)
        frozen = [self.store.rows("SELECT * FROM " + t) for t in ("tasks", "accounts", "items")]
        original = self.store.rows("SELECT * FROM execution_jobs")
        result = self.run_window(start=1800)
        self.assertEqual(result["changed"], 0)
        self.assertEqual(result["accounts"]["account-a"]["previous_at"], self.now + 600)
        self.assertEqual(result["accounts"]["account-a"]["next_at"], self.now + 1800)
        self.assertEqual(original, self.store.rows("SELECT * FROM execution_jobs"))
        self.assertFalse(self.blocker())
        a = self.run_window(start=1800, write=True)
        self.assertEqual(a["changed"], 1)
        self.assertEqual(a["rows"][0]["revision"], 1)
        self.assertFalse(a["started"])
        self.assertEqual(
            self.store.one("SELECT available_at FROM execution_jobs")["available_at"],
            self.now + 1800,
        )
        self.assertEqual(
            frozen, [self.store.rows("SELECT * FROM " + t) for t in ("tasks", "accounts", "items")]
        )
        self.assertEqual(self.blocker(1799), "r73_window_pending")
        self.assertIsNone(self.blocker(1800))
        self.assertEqual(self.blocker(7200), "r73_window_closed")
        self.assertFalse(self.store.rows("SELECT * FROM attempts"))

    def test_seven_frozen_historical_originals_excluded_then_synthetic_projection(self):
        # Four entirely synthetic identities, including one three-item queue.
        owners = [("instagram", "a")] * 3 + [("x", "b")] * 2 + [("facebook", "c"), ("x", "d")]
        old, fresh = [], []
        for index, (site, owner) in enumerate(owners):
            old.append(f"old-{index}")
            fresh.append(f"new-{index}")
            self.seed(old[-1], site, aid="fixture-" + owner, r73=False)
            self.seed(fresh[-1], site, aid="fixture-" + owner)
        previous = self.run_window(old)
        self.assertEqual(previous["affected"], 0)
        self.assertTrue(all(r["reason"] == "outside_r73_scope" for r in previous["rows"]))
        after = self.run_window(fresh, write=True)
        self.assertEqual(after["changed"], 7)
        self.assertEqual(len(after["accounts"]), 4)
        self.assertEqual(sum(r["capacity_upper_bound"] for r in after["accounts"].values()), 7)
        self.assertEqual(
            len(self.store.rows("SELECT 1 FROM audit WHERE kind='task.r73_window_changed'")), 7
        )
        self.assertEqual(
            len(
                self.store.rows(
                    "SELECT 1 FROM execution_jobs WHERE task_id LIKE 'old-%' "
                    "AND available_at=created_at"
                )
            ),
            7,
        )
        # Move the clock to the historical observation during US quiet time. The
        # requested cutoff cannot override quiet hours or previously sampled waits.
        self.now = epoch("2026-12-30T14:13:51+08:00")
        opening = epoch("2026-12-31T01:00:00+08:00")
        self.put("UPDATE accounts SET next_at=? WHERE platform='instagram'", opening)
        self.put("UPDATE accounts SET next_at=? WHERE platform='x'", opening + 90)
        clocks = self.store.rows("SELECT id,next_at FROM accounts ORDER BY id")
        quiet = self.run_window(fresh, start=0, end=2 * 3600, write=True)
        self.assertEqual(sum(s["capacity_upper_bound"] for s in quiet["accounts"].values()), 0)
        for r in quiet["rows"]:
            self.assertIsNone(r["estimated_at"])
            self.assertEqual(self.blocker(0, r["task_id"]), "r73_window_closed")
        # Open only 35 min beyond the quiet period. The third IG opportunity
        # cannot fit, and must not use a fresh short interval to squeeze in.
        cutoff = opening + 2100
        result = self.run_window(list(reversed(fresh)), start=0, end=cutoff - self.now, write=True)
        by_id = {r["task_id"]: r for r in result["rows"]}
        self.assertEqual(sum(s["capacity_upper_bound"] for s in result["accounts"].values()), 6)
        self.assertEqual(clocks, self.store.rows("SELECT id,next_at FROM accounts ORDER BY id"))
        for acc in clocks:
            aid = acc["id"]
            jobs = self.store.rows(
                "SELECT id,task_id,reference_id,available_at FROM execution_jobs "
                "WHERE account_id=? AND task_id LIKE 'new-%' ORDER BY available_at,id",
                (aid,),
            )
            first = max(acc["next_at"], opening)
            self.assertEqual(result["accounts"][aid]["next_at"], first)
            for seq, job in enumerate(jobs):
                r = by_id[job["task_id"]]
                self.assertEqual(r["forecast_order"], seq + 1)
                self.assertEqual(r["wake"], job["available_at"])
                self.assertEqual(r["wake"], first)
                self.assertEqual(r["cutoff"], cutoff)
                when = first + 1200 * seq
                self.assertEqual(r["estimated_at"], when if when < cutoff else None)
                self.assertEqual(
                    self.blocker(cutoff - self.now, job["task_id"]), "r73_window_closed"
                )
                with self.store.connect() as db:
                    self.assertEqual(desktop_not_before(db, job["reference_id"], self.now), first)
        self.assertFalse(self.store.rows("SELECT * FROM attempts"))

    def test_desktop_precheck_respects_native_expiry_even_without_a_window(self):
        self.seed(platform="instagram")
        with self.store.connect() as db:
            self.assertIsNone(desktop_not_before(db, "item-a", self.now + 172800))
        self.run_window(start=120, end=3600, write=True)
        with self.store.connect() as db:
            self.assertEqual(desktop_not_before(db, "item-a", self.now), self.now + 120)
            self.assertIsNone(desktop_not_before(db, "item-a", self.now + 3600))

    def test_dispatch_filters_closed_windows_and_preserves_account_wait(self):
        self.seed()
        self.run_window(start=120, end=3600, write=True)
        skipped = []
        self.engine.account = lambda key: self.store.one(
            "SELECT * FROM accounts WHERE id=?", (key,)
        )
        self.engine._skip = lambda *args: skipped.append(args)
        rows = self.store.rows(
            "SELECT i.id,i.account_id,i.task_id,i.payload,i.due_at,t.name,t.policy,"
            "t.mode,t.next_at,t.state,t.phase FROM items i JOIN tasks t ON t.id=i.task_id"
        )
        self.assertFalse(Engine._dispatchable_rows(self.engine, rows, False))
        self.assertEqual(skipped.pop(), ("item-a", "r73_window_pending"))
        self.now += 120
        self.assertEqual(Engine._dispatchable_rows(self.engine, rows, False), rows)
        self.put("UPDATE accounts SET next_at=?", self.now + 1200)
        self.assertFalse(Engine._dispatchable_rows(self.engine, rows, False))
        self.assertEqual(skipped.pop(), ("item-a", "pacing_wait"))
        self.now += 3480
        self.assertFalse(Engine._dispatchable_rows(self.engine, rows, False))
        self.assertEqual(skipped.pop(), ("item-a", "r73_window_closed"))
        self.assertFalse(self.store.rows("SELECT * FROM attempts"))

    def test_stale_digest_account_change_blocks_entire_write(self):
        self.seed()
        self.seed("b")
        args = self.engine, ["a", "b"], iso(self.now), iso(self.now + 8000)
        p = schedule.retime(*args)
        self.put("UPDATE accounts SET next_at=? WHERE id='account-b'", self.now + 300)
        with self.assertRaisesRegex(ValueError, "PreviewChanged"):
            schedule.retime(*args, apply_digest=p["digest"])
        self.assertIsNone(self.blocker())
        self.assertFalse(
            self.store.rows("SELECT 1 FROM audit WHERE kind='task.r73_window_changed'")
        )

    def test_stable_readback_retime_can_only_move_its_own_wake(self):
        self.seed(next_at=self.now + 200)
        self.run_window(start=3000, write=True)
        row = self.run_window(write=True)["rows"][0]
        self.assertEqual(row["wake"], self.now + 200)
        self.assertEqual(row["revision"], 2)
        self.put(
            "UPDATE execution_jobs SET available_at=?,updated_at=?", self.now + 1100, self.now + 2
        )
        self.assertEqual(self.run_window(write=True)["rows"][0]["wake"], self.now + 1100)

    def test_no_opening_parks_job_and_a_later_change_can_restore_original(self):
        self.seed()
        # 14:00 Beijing in December is 01:00 in New York.
        quiet = self.run_window(start=14400, end=25200, write=True)
        self.assertEqual(quiet["rows"][0]["reason"], "quiet_until_deadline")
        self.assertIsNone(quiet["rows"][0]["estimated_at"])
        self.assertEqual(self.blocker(14600), "r73_window_closed")
        after = self.run_window(start=14400, end=60000, write=True)
        self.assertEqual(after["rows"][0]["wake"], epoch("2026-12-31T01:00:00+08:00"))
        self.assertIsNone(self.blocker(54000))

    def test_summer_transition_coasts(self):
        self.now = epoch("2027-07-01T11:00:00+08:00")
        self.seed()
        after = self.run_window(start=7200, end=57000, write=True)
        self.assertEqual(after["rows"][0]["wake"], epoch("2027-07-02T00:00:00+08:00"))

    def test_closed_tasks_and_inflight_are_never_changed(self):
        for name in ("paused", "draft", "completed", "cancelled"):
            self.seed(name, state=name)
        self.seed()
        self.seed("b")
        self.seed("c")
        self.put("UPDATE execution_jobs SET state='leased' WHERE task_id='b'")
        self.put("UPDATE items SET status='unknown' WHERE task_id='c'")
        a = self.run_window(
            ["paused", "draft", "completed", "cancelled", "a", "b", "c"], write=True
        )
        self.assertEqual(a["changed"], 1)
        self.assertEqual([r["task_id"] for r in a["rows"] if r["covered"]], ["a"])
        self.assertIsNone(self.blocker(tid="b"))
        self.assertEqual(
            len(self.store.rows("SELECT 1 FROM execution_jobs WHERE available_at=created_at")), 6
        )

    def test_invalid_identity_or_start_or_preflight_is_excluded(self):
        self.seed()
        self.seed("b")
        self.seed("c")
        self.put("UPDATE accounts SET identity_hash='changed' WHERE id='account-a'")
        self.put("UPDATE audit SET details='{}' WHERE task_id='b'")
        self.put("INSERT INTO meta(key,value) VALUES('desktop.preflight.hold:item-c','{}')")
        preview = self.run_window(["a", "b", "c"])
        self.assertEqual(preview["affected"], 0)
        self.assertEqual(
            [r["reason"] for r in preview["rows"]],
            ["original_changed", "original_start_not_verified", "unresolved_control_hold"],
        )

    def test_revisions_quota_and_actual_attempt_boundary(self):
        self.seed(use_limits=True)
        self.seed("b", aid="account-a", use_limits=True)
        projection = self.run_window(["a", "b"], start=0, end=1800, write=True)
        self.assertEqual(projection["accounts"]["account-a"]["capacity_upper_bound"], 1)
        self.assertIsNone(self.blocker(1799))
        self.assertEqual(self.blocker(1800), "r73_window_closed")
        with self.assertRaisesRegex(ValueError, "PreviewChanged"):
            schedule.retime(
                self.engine,
                ["a", "b"],
                iso(self.now),
                iso(self.now + 1800),
                apply_digest=projection["digest"],
            )

    def test_guard_failure_is_closed_after_restart(self):
        self.seed()
        self.run_window(write=True)
        self.store = Store(self.path, initialize=False)
        self.assertEqual(self.blocker(0), "r73_window_pending")
        self.put("UPDATE meta SET value='bad' WHERE key=?", schedule.PREFIX + "a")
        self.assertEqual(self.blocker(100), "r73_window_closed")

    def test_global_stop_and_arguments(self):
        self.seed()
        self.put("UPDATE meta SET value='1' WHERE key='global_stop'")
        self.assertEqual(self.run_window()["rows"][0]["reason"], "global_stop")
        with self.assertRaises(ValueError):
            self.run_window(write=True)
        with self.assertRaises(ValueError):
            self.run_window(["a", "a"])
        with self.assertRaises(ValueError):
            self.run_window(start=500, end=400)
        with self.assertRaises(ValueError):
            schedule.retime(self.engine, ["a"], "2026-12-30T10:00:00", iso(self.now + 3000))


if __name__ == "__main__":
    unittest.main()
