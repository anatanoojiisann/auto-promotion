"""Isolated ledger + simulated MCP. Never open an account or submit a real item."""

import asyncio
import copy
import os
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from continuation import value
from delivery_evidence import controls
from delivery_state import ENGINE
from delivery_worker import account_ready, resume, spawn_worker, step
from fixture_ledger import Queue, begin, enable, parse_round
from local_delivery import Stopped, authorize, preview, status, stop
from operations import cli, operate
from publisher import proposal, record
from review_queue import dump, key
from site_config import FB_PRIMARY, IG_PRIMARY, X

X_PRIMARY = sorted(X)[0]
NOW = datetime.fromisoformat("2026-12-20T03:00:00+08:00").timestamp()


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = Queue(Path(tmp.name), "2026-12-19")
        self.addCleanup(self.q.db.close)
        self.now = NOW
        clock = patch.object(time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tasks, self.observations, self.accounts = {}, {}, {}
        self.calls, self.started = [], []
        self.outcome = "confirmed"
        self.on_prepare = None
        for aid, pf in [(X_PRIMARY, "x"), (IG_PRIMARY, "instagram"), (FB_PRIMARY, "facebook")]:
            self.accounts[aid] = dict(
                id=aid,
                platform=pf,
                status="healthy",
                writable=True,
                mode="live",
                automatic_actions=["reply", "comment"],
                identity_hash="identity-" + aid,
                health=dict(identity_verified=True, healthy=True, permissions=["reply", "comment"]),
                connection_state="healthy",
                next_at=0,
                local_executor=dict(online=True, matches_release=True, build_state="verified"),
            )
        begin(self.q, list(self.accounts), goal=8)

    def seed(self, aid=X_PRIMARY, brand="aurax"):
        q = self.q
        pf = self.accounts[aid]["platform"]
        n = str(12345000 + len(self.tasks))
        url = {
            "x": "https://x.com/maker/status/",
            "instagram": "https://www.instagram.com/p/",
            "facebook": "https://www.facebook.com/maker/posts/",
        }[pf] + n
        stamp = datetime.fromtimestamp(self.now - 500, timezone.utc).isoformat()
        data = dict(
            target_url=url,
            account_id=aid,
            source="fixture",
            brand=brand,
            published_at=stamp,
            reach_bucket="discussion",
        )
        if pf == "x" and aid not in X:
            data["public_reader_id"] = X_PRIMARY
        q.seed(parse_round(dict(planning_date=q.day, candidates=[data]), q.day)[0])
        root = key(url)
        url = q.db.execute("SELECT url FROM q WHERE root=?", (root,)).fetchone()[0]
        obs = dict(
            url=url,
            account_id=aid,
            external_interactions=0,
            comment_state="empty",
            read_state="observed",
            observed_at=self.now,
            read_id="read-" + n,
            root_time=stamp,
            body_excerpt="A clock in winter",
            exact_original=dict(body="A clock in winter", author="maker", published=stamp),
        )
        if pf == "x" and aid not in X:
            obs.update(
                account_id=X_PRIMARY,
                candidate_check=dict(
                    control=True,
                    discussion=True,
                    speaker=aid,
                    public_reader=X_PRIMARY,
                    root=root,
                    target=url,
                    source="inspect_x_candidate_controls",
                    control_evidence="verified_empty",
                    publication_authorized=False,
                ),
            )
        if pf == "x":
            obs.update(
                target_visible=True,
                context_target=n,
                candidates=[dict(id=n, text="A clock in winter")],
                context_layout_diagnostics=dict(reply_control="visible_enabled"),
            )
        elif pf == "instagram":
            obs.update(
                comment_control=dict(
                    revision="ig-comment-control-20261221-v1", count=1, disabled=False
                )
            )
        else:
            obs.update(
                composer_review=dict(
                    target=url,
                    ready=True,
                    revision="fb-composer-v1",
                    author="maker",
                    thread_basis="exact_post",
                    author_basis="post_header",
                    button="deferred",
                )
            )
        self.observations[url] = obs
        with q.db:
            q.db.execute("UPDATE q SET state='manual',evidence=? WHERE root=?", (dump(obs), root))
        d = dict(
            root=root,
            url=url,
            account_id=aid,
            author="maker",
            brand=brand,
            decision="drafts",
            interest_evidence="film",
            contribution="timing",
            priority="P2",
            discussion="no comments",
            permission_evidence="controls",
            source_evidence="original",
            draft="Hold the cut at " + n + ".",
            note="editor checked",
            kind="conversation",
            no_aurax_in_thread=True,
            reply_allowed=True,
            checked_original=True,
            checked_permissions=True,
            checked_dedup=True,
            eligible=True,
            voice_reviewed=True,
            personal_experience=False,
            published_at=stamp,
        )
        q.decide(d)
        h = proposal(q, root)
        tid = "task-" + n
        task = dict(
            id=tid,
            policy=dict(h["policy"], **{"local_" + brand + "_rolling": True}),
            policy_hash="policy-" + n,
            mode="live",
            state="draft",
            manifest_hash=None,
            account_ids=[aid],
            progress=dict(attempted=0),
            items=[
                dict(
                    account_id=aid,
                    payload=h["item"],
                    payload_hash="p-" + n,
                    status="not_attempted",
                    id="item-" + n,
                )
            ],
        )
        self.tasks[tid] = task
        q.bind([root])
        with q.db:
            q.db.execute(
                "INSERT INTO settings VALUES(?,?)",
                ("staged:" + root, dump(dict(id=tid, engine=ENGINE))),
            )
        record(q, task)
        return tid

    async def reader(self, platform, account, url, **kw):
        return copy.deepcopy(dict(self.observations[url], observed_at=self.now))

    async def invoke(self, client, method, **kw):
        self.calls.append(method)
        if method == "list_accounts":
            return dict(accounts=list(self.accounts.values()))
        if method == "local_release_status":
            return dict(release=dict(active="mock", phase="idle"), loaded_release="mock")
        if method == "promotion_readiness":
            return dict(
                accounts=[
                    dict(id=a["id"], platform=a["platform"], resource="test")
                    for a in self.accounts.values()
                ],
                projects=["aurax", "nscandy"],
                new_comment_defaults=dict(
                    actions=dict(x="reply", facebook="comment", instagram="comment"),
                    explicit_start=True,
                    local_browser=True,
                    single_account=True,
                    interval_seconds=[1200, 4200],
                    quiet_zones=["America/New_York", "America/Los_Angeles"],
                ),
            )
        if method == "daily_promotion_board":
            return dict(
                day=self.q.day,
                accounts=[
                    dict(account=a, confirmed=0, queued=0, unknown=0, target=8)
                    for a in self.accounts
                ],
            )
        if method == "get_aurax_promotion_policy":
            return {}
        if method == "record_instagram_outbound_review":
            return dict(item_id=kw["item_id"], read_id=kw["read_id"], expires_at=self.now + 120)
        task = self.tasks[kw["task_id"]]
        if method == "inspect_x_reply_controls":
            return dict(
                account_id=task["account_ids"][0],
                inspect_only=True,
                target_verified=True,
                composer_ready=True,
                empty=True,
                submitted=False,
                external_interactions=0,
            )
        if method == "prepare_task":
            task["manifest_hash"] = "b" * 64
            if self.on_prepare:
                self.on_prepare(task)
        elif method == "start_task":
            self.assertEqual(kw["expected_manifest_hash"], "b" * 64)
            self.started.append(task["id"])
            if self.outcome == "timeout":
                raise TimeoutError("ambiguous")
            task["state"] = "completed"
            row = task["items"][0]
            row.update(status=self.outcome, attempt_id="once")
            if self.outcome == "confirmed":
                row.update(result=dict(verified=True, external_reference="post-" + task["id"]))
            self.accounts[row["account_id"]]["next_at"] = self.now + 1750
        else:
            self.assertEqual(method, "get_task")
        return copy.deepcopy(task)

    def packet(self, *ids):
        return asyncio.run(preview(self.q, None, list(ids or self.tasks), self.invoke))

    def authorize(self, *ids):
        self.packet_used = self.packet(*ids)
        self.digest = self.packet_used["digest"]
        self.token = authorize(self.q, self.packet_used, self.digest)

    def tick(self):
        return asyncio.run(step(self.q, None, self.token, invoke=self.invoke, reader=self.reader))

    def test_three_platforms_one_grant_no_fake_attestation(self):
        ids = [self.seed(X_PRIMARY), self.seed(IG_PRIMARY), self.seed(FB_PRIMARY, "nscandy")]
        self.authorize()
        self.assertNotIn("prepare_task", self.calls)
        self.assertFalse(self.started)
        result = self.tick()
        self.assertEqual(result["state"], "confirmed", result)
        self.assertEqual(self.started, ids)
        self.assertEqual(self.calls.count("record_instagram_outbound_review"), 1)
        for tid in ids:
            proof = value(self.q, "preflight:" + tid)
            self.assertNotIn("attested", proof)
            self.assertNotIn("own_controls", proof["detail"])
        fb = proof["detail"]["speaker_controls"]
        self.assertEqual(fb["submit"], "deferred")
        self.assertTrue(fb["final_guard_required"])
        self.assertRaises(Stopped, self.tick)

    def test_multiple_one_account_waits_native_interval_and_excludes_new(self):
        first, second = self.seed(), self.seed()
        self.authorize()
        self.seed()
        self.tick()
        self.assertEqual(self.started, [first])
        waiting = self.tick()["tasks"][second]
        self.assertEqual(waiting["due"], NOW + 1750)
        self.now += 1749
        self.tick()
        self.assertEqual(self.started, [first])
        self.now += 1
        self.assertEqual(self.tick()["state"], "confirmed")
        self.assertEqual(self.started, [first, second])

    def test_explicit_scope_and_duplicate_rejection(self):
        tid = self.seed()
        self.assertRaises(ValueError, self.packet, tid, tid)
        self.assertRaises(ValueError, self.packet, "other")
        self.assertRaises(ValueError, authorize, self.q, self.packet(), "wrong")
        self.authorize()
        self.assertRaises(ValueError, authorize, self.q, self.packet_used, self.digest)
        self.assertFalse(self.started)

    def test_unknown_stops_one_lane_no_replay(self):
        first, second = self.seed(), self.seed()
        self.authorize()
        self.outcome = "unknown"
        self.tick()
        self.now += 2000
        self.assertEqual(self.tick()["tasks"][second]["state"], "blocked")
        self.assertEqual(self.started, [first])

    def test_timeout_resume_only_checks_original_receipt(self):
        tid = self.seed()
        self.authorize()
        self.outcome = "timeout"
        self.assertEqual(self.tick()["tasks"][tid]["state"], "receipt_only")
        old = self.token
        self.token = resume(self.q, self.digest)
        self.assertRaises(Stopped, asyncio.run, step(self.q, None, old, invoke=self.invoke))
        self.assertEqual(self.tick()["tasks"][tid]["state"], "unknown")
        self.assertEqual(self.started, [tid])

    def test_missing_control_holds_one_and_continues(self):
        first, second = self.seed(IG_PRIMARY), self.seed(IG_PRIMARY)
        self.authorize()
        self.observations[self.tasks[first]["items"][0]["payload"]["target"]]["comment_control"][
            "disabled"
        ] = True
        self.assertEqual(self.tick()["tasks"][first]["state"], "held")
        self.tick()
        self.assertEqual(self.started, [second])

    def test_changed_discussion_requires_review(self):
        tid = self.seed()
        self.authorize()
        next(iter(self.observations.values())).update(
            comment_state="visible", replies=[dict(text="Try AuraX")]
        )
        self.assertEqual(self.tick()["tasks"][tid]["state"], "held")
        self.assertNotIn("prepare_task", self.calls)

    def test_guard_detects_concurrent_stop(self):
        self.seed()
        self.authorize()
        self.on_prepare = lambda task: stop(self.q, self.digest)
        self.assertRaises(Stopped, self.tick)
        self.assertFalse(self.started)

    def test_changed_after_freeze(self):
        self.seed()
        self.authorize()
        self.on_prepare = lambda task: task["items"][0]["payload"].update(text="changed")
        self.tick()
        self.assertFalse(self.started)

    def test_stale_before_submit(self):
        self.seed()
        self.authorize()
        self.on_prepare = lambda task: setattr(self, "now", NOW + 181)
        self.tick()
        self.assertFalse(self.started)

    def test_pause_invalidates_scope(self):
        self.seed()
        self.authorize()
        enable(self.q, False)
        self.assertRaises(Stopped, self.tick)
        self.assertEqual(status(self.q)["state"], "suspended")
        self.assertFalse(self.started)

    def test_worker_single_registration_without_process(self):
        self.seed()
        self.authorize()
        spawn = Mock(return_value=SimpleNamespace(pid=42))
        spawn_worker(self.q, self.token, spawn=spawn)
        self.assertRaises(ValueError, spawn_worker, self.q, self.token, spawn=spawn)
        spawn.assert_called_once()
        self.assertFalse(self.started)

    def test_delegated_x_controls_bound_to_speaker(self):
        d = dict(account_id=X_PRIMARY, external_interactions=0)
        inspection = dict(
            inspect_only=True,
            target_verified=True,
            composer_ready=True,
            empty=True,
            submitted=False,
        )
        self.assertEqual(controls("x", "speaker", "url", d, inspection)["editor"], "verified_empty")
        inspection["account_id"] = "wrong"
        self.assertEqual(controls("x", "speaker", "url", d, inspection)["editor"], "unknown")

    def test_quiet_hours(self):
        self.seed()
        self.authorize()
        self.now = datetime.fromisoformat("2026-12-20T15:00:00+08:00").timestamp()
        result = self.tick()
        self.assertEqual(next(iter(result["tasks"].values()))["reason"], "window")
        self.assertFalse(self.started)

    def test_only_matching_paired_observer_can_refresh(self):
        self.seed(IG_PRIMARY)
        self.authorize()
        item = self.packet_used["entries"][0]
        info = dict(
            self.accounts[IG_PRIMARY],
            local_identity=dict(paired=True, state="awaiting_check", observer_online=True),
            writable=False,
        )

        async def refresh(client, name, **kw):
            if name == "request_local_account_identity":
                self.assertEqual(kw, {"account_id": IG_PRIMARY})
                return kw
            return await self.invoke(client, name, **kw)

        latest = asyncio.run(account_ready(self.q, None, self.token, item, info, refresh))
        self.assertTrue(latest["writable"])
        self.assertFalse(self.started)

    def test_identity_change_cancels_authority(self):
        self.seed()
        self.authorize()
        self.accounts[X_PRIMARY]["identity_hash"] = "different"
        self.assertRaises(Stopped, self.tick)
        self.assertFalse(self.started)

    def test_unknown_on_one_account_does_not_start_other_accounts_twice(self):
        first, second = self.seed(X_PRIMARY), self.seed(FB_PRIMARY)
        self.authorize()
        self.outcome = "timeout"
        self.tick()
        self.tick()
        self.assertEqual(self.started, [first, second])
        self.assertEqual(status(self.q)["counts"], {"unknown": 2})

    def test_scoped_drafts_exclude_changed_decision(self):
        self.seed()
        self.authorize()
        with self.q.db:
            self.q.db.execute("UPDATE q SET decision=json_set(decision,'$.draft','changed')")
        self.assertEqual(self.tick()["state"], "needs_review")
        self.assertFalse(self.started)

    def test_no_implicit_cutoff_on_accounting_day_change(self):
        self.seed()
        self.authorize()
        self.now = datetime.fromisoformat("2026-12-21T02:05:00+08:00").timestamp()
        self.assertEqual(self.tick()["state"], "confirmed")

    def test_target_time_verified_to_minute_only_when_both_match(self):
        tid = self.seed(FB_PRIMARY)
        page = next(iter(self.observations.values()))
        original = page["exact_original"]
        original["published_minute"] = original.pop("published")[:16] + "+00:00"
        with self.q.db:
            self.q.db.execute("UPDATE q SET evidence=?", (dump(page),))
        self.authorize()
        self.assertEqual(self.tick()["state"], "confirmed")
        self.assertEqual(self.started, [tid])

    def test_changed_account_interval_prevents_start(self):
        self.seed()
        self.authorize()
        self.on_prepare = lambda task: self.accounts[X_PRIMARY].update(next_at=self.now + 2000)
        self.tick()
        self.assertFalse(self.started)

    def test_cli_status_and_stop_affect_only_named_run(self):
        self.seed()
        self.authorize()
        db = self.q.path / "operations.sqlite3"
        opts = cli().parse_args(["delivery-status", "--round", self.q.day])
        self.assertEqual(
            asyncio.run(operate(opts, database=db, folder=lambda day: self.q.path))["state"],
            "running",
        )
        opts = cli().parse_args(
            ["delivery-stop", "--round", self.q.day, "--digest", self.digest, "--live"]
        )
        self.assertEqual(
            asyncio.run(operate(opts, database=db, folder=lambda day: self.q.path))["state"],
            "stopped",
        )
        self.assertRaises(Stopped, resume, self.q, self.digest)
        self.assertRaises(Stopped, self.tick)
        self.assertFalse(self.started)

    def test_entrypoint_worker_and_receipts_end_to_end(self):
        ids = [self.seed(), self.seed(), self.seed(IG_PRIMARY), self.seed(FB_PRIMARY)]
        db = self.q.path / "operations.sqlite3"

        def run(*args):
            opts = cli().parse_args(list(args))
            return asyncio.run(operate(opts, database=db, folder=lambda day: self.q.path))

        async def tool(method, kw):
            data = await self.invoke(None, method, **kw)
            return SimpleNamespace(isError=False, structuredContent=data or {"ok": True})

        @asynccontextmanager
        async def local():
            yield SimpleNamespace(call_tool=tool)

        async def simulate_step(q, client, token, *, account):
            result = await step(q, client, token, reader=self.reader, account=account)
            self.now = max(self.now, self.accounts[account]["next_at"])
            return result

        simulated = Mock(return_value=SimpleNamespace(pid=os.getpid()))
        with (
            patch("delivery_worker.session", local),
            patch(
                "delivery_worker.spawn_worker",
                side_effect=lambda q, t: spawn_worker(q, t, spawn=simulated),
            ),
            patch("delivery_worker.step", simulate_step),
        ):
            scope = ["--round", self.q.day, "--live", "--tasks", *ids]
            packet = run("delivery-preview", *scope)
            self.assertFalse(packet["started"])
            simulated.assert_not_called()
            running = run("delivery-start", *scope, "--digest", packet["digest"])
            self.assertEqual(running["state"], "running")
            self.assertEqual(self.started, [])
            cmd = simulated.call_args.args[0]
            worker_args = cmd[cmd.index("delivery-worker") :]
            result = run(*worker_args)
            self.assertEqual(result["state"], "confirmed", result)
            self.assertEqual(result["digest"], packet["digest"])
            self.assertEqual(
                run("delivery-status", "--round", self.q.day)["counts"], {"confirmed": 4}
            )
            self.assertCountEqual(self.started, ids)
            self.assertRaises(Stopped, run, *worker_args)
            self.assertEqual(self.calls.count("start_task"), 4)

    def test_cli_no_accidental_start(self):
        for args in ([], ["--live"], ["--live", "--tasks", "T"]):
            opts = cli().parse_args(["delivery-start", "--round", self.q.day] + args)
            self.assertRaises(
                ValueError, asyncio.run, operate(opts, database=Path("absent.sqlite3"))
            )
        self.assertFalse(self.started)
