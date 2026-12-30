"""No network or browser. Exercise the real store and main receipt state transitions."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from auto_promotion.desktop_executor import bundle

from auto_promotion import r73_receipt_extension as ext
from auto_promotion import r73_receipts as r
from auto_promotion.core import Conflict, Engine
from auto_promotion.models import canonical, digest
from auto_promotion.store import Store
from auto_promotion.x_history_ack import allowed_unknown_ids


class Receipts(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(Path(d.name) / "fixture.sqlite")
        self.now = 1000
        self.engine = SimpleNamespace(store=self.store, clock=lambda: self.now)
        self.engine._mark_completed = lambda db, tid: None
        self.ref = "https://x.com/owner/status/888"
        with self.store.connect(write=True) as db:
            db.execute("UPDATE meta SET value='0' WHERE key='global_stop'")

    def put(self, sql, *args):
        with self.store.connect(write=True) as db:
            db.execute(sql, args)

    def seed(
        self,
        name="first",
        platform="x",
        aid="owner",
        *,
        root="101",
        target="101",
        legacy=False,
        unresolved=True,
        checked=False,
        conflict=False,
    ):
        base = {
            "x": "https://x.com/source/status/",
            "facebook": "https://www.facebook.com/page/posts/",
            "instagram": "https://www.instagram.com/p/",
        }[platform]
        payload = dict(
            account_id=aid,
            action="reply" if platform == "x" else "comment",
            execution_mode="automatic",
            text="A unique helpful observation",
            target=base + target,
        )
        policy = dict(project_id="aurax", execution_channel="local", execution_method="browser")
        if not legacy:
            policy.update(aurax_r73=True, aurax_r73_root=f"{platform}.com#{root}")
        manifest, snapshot = {"items": [payload]}, [{"id": aid, "platform": platform}]
        iid, attempt = "i-" + name, "a-" + name
        status = "unknown" if unresolved else "not_attempted"
        result = dict(status=status, verified=False, submission_started=True) if unresolved else {}
        if unresolved:
            if platform == "x":
                result.update(
                    reason="XReceiptParentNotVerified" if legacy else "R73XReceiptPending",
                    external_reference=self.ref,
                )
            else:
                result.update(
                    reason="MetaBrowserReceiptUnresolved", execution_step="meta_browser_submit"
                )
            if not legacy:
                r.delivery_state(
                    {"attempt_id": attempt},
                    result,
                    dict(result, r73_initial_checked=checked, x_reply_parent_conflict=conflict),
                    {},
                )
        with self.store.connect(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO accounts(id,platform,label,backend_label,mode,status,"
                "daily_limit,hourly_limit,min_interval,identity_hash) "
                "VALUES(?,?,?,?,'live','healthy',8,1,1200,?)",
                (aid, platform, aid, aid, digest([platform, aid])),
            )
            db.execute(
                "INSERT INTO tasks(id,name,mode,account_ids,account_snapshot,policy,policy_hash,"
                "state,phase,manifest,manifest_hash,created_at,updated_at) "
                "VALUES(?,?,'live',?,?,?,?,?,'ready',?,?,800,800)",
                (
                    name,
                    f"Reviewed 2026-12-30 {platform}.com#{root}",
                    canonical([aid]),
                    canonical(snapshot),
                    canonical(policy),
                    digest({"accounts": snapshot, "policy": policy}),
                    "completed" if unresolved else "active",
                    canonical(manifest),
                    digest(manifest),
                ),
            )
            db.execute(
                "INSERT INTO items(id,task_id,account_id,position,payload,payload_hash,due_at,status,"
                "attempt_id,claimed_at,external_reference,result) VALUES(?,?,?,1,?,?,900,?,?,?,?,?)",
                (
                    iid,
                    name,
                    aid,
                    canonical(payload),
                    digest(payload),
                    status,
                    attempt if unresolved else None,
                    900 if unresolved else None,
                    result.get("external_reference"),
                    canonical(result),
                ),
            )
            if not unresolved:
                return
            db.create_function("ap_pool_owner", 0, lambda: "fixture-owner")
            db.execute(
                "INSERT OR IGNORE INTO account_task_channels VALUES(?, 'local','fixture',"
                "unixepoch('now')+600,?,'ready','test',900,NULL,0)",
                (aid, name),
            )
            db.execute(
                "INSERT INTO task_channel_claims VALUES(?,'fixture-owner','fixture','local')",
                ("j-" + name,),
            )
            db.execute(
                "INSERT INTO execution_jobs(id,kind,reference_id,task_id,account_id,pool,route,"
                "version,available_at,expires_at,state,created_at,updated_at) "
                "VALUES(?,'send',?,?,?,'test','test',?,850,9999,'unknown',890,910)",
                ("j-" + name, iid, name, aid, digest(payload)),
            )
            db.execute(
                "UPDATE execution_jobs SET owner='fixture-owner',state='leased',"
                "lease_until=unixepoch('now')+60 WHERE id=?",
                ("j-" + name,),
            )
            db.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,'test','author','live',900,910,'unknown')",
                (attempt, iid, aid, name),
            )
            db.execute(
                "UPDATE execution_jobs SET owner=NULL,state='unknown',lease_until=0 WHERE id=?",
                ("j-" + name,),
            )
            if platform != "x":
                claim = dict(
                    payload=payload,
                    item_id=iid,
                    task_id=name,
                    attempt_id=attempt,
                    manifest_hash=digest(manifest),
                )
                db.execute(
                    "INSERT INTO meta_browser_claims VALUES(?,'taken','{}','{}',?,'{}',910,1,'{}')",
                    (iid, canonical(claim)),
                )

    def test_one_read_preserves_unknown_and_separates_operator_evidence(self):
        self.seed()

        def observe(engine, row):
            # Replay while the first reader is in progress may not consume another read.
            self.assertTrue(r.reconcile_once(engine, row["id"])["r73_receipt"]["checked"])
            return dict(
                reason="XReceiptParentNotVerified",
                receipt_api_issue="HTTP403",
                r73_page_visible=True,
            )

        with patch.object(r, "_observe", side_effect=observe) as reader:
            seen = r.reconcile_once(self.engine, "i-first")
            self.assertEqual("unknown", seen["status"])
            self.assertEqual("manual_required", seen["r73_receipt"]["state"])
            self.assertEqual("HTTP403", seen["r73_receipt"]["receipt_api_issue"])
            self.assertTrue(seen["r73_receipt"]["page_visible"])
            self.assertEqual(seen, Engine.reconcile(self.engine, "i-first"))
            with self.assertRaises(Conflict):
                r.mark_manual(self.engine, "i-first", "wrong", "visible")
            with self.assertRaises(Conflict):
                r.mark_manual(self.engine, "i-first", "a-first", " ")
            verified = r.mark_manual(
                self.engine, "i-first", "a-first", "operator saw the exact reply"
            )
            self.assertEqual("manual_verified", verified["r73_receipt"]["state"])
            self.assertEqual("unknown", verified["status"])
            self.assertEqual(verified, r.reconcile_once(self.engine, "i-first"))
            self.assertEqual(1, reader.call_count)
        self.assertEqual("unknown", self.store.one("SELECT outcome FROM attempts")["outcome"])

    def test_crash_consumes_only_read(self):
        self.seed()
        with patch.object(r, "_observe", side_effect=KeyboardInterrupt()) as reader:
            with self.assertRaises(KeyboardInterrupt):
                r.reconcile_once(self.engine, "i-first")
            restarted = SimpleNamespace(
                store=Store(self.store.path, initialize=False), clock=lambda: self.now
            )
            self.assertEqual(
                "manual_required", r.reconcile_once(restarted, "i-first")["r73_receipt"]["state"]
            )
            self.assertEqual(1, reader.call_count)

    def test_confirmed_upgrade_same_attempt(self):
        self.seed()

        def observe(engine, row):
            return Engine.finish(
                engine,
                dict(item_id=row["id"], task_id=row["task_id"], attempt_id=row["attempt_id"]),
                dict(status="confirmed", verified=True, external_reference=self.ref),
            )

        with patch.object(r, "_observe", side_effect=observe):
            result = r.reconcile_once(self.engine, "i-first")
        self.assertEqual("confirmed", result["r73_receipt"]["state"])
        self.assertEqual(1, len(self.store.rows("SELECT * FROM attempts")))

    def test_disallowed_legacy_mutations(self):
        self.seed(legacy=True)
        with self.assertRaises(Conflict):
            r.reconcile_once(self.engine, "i-first")
        with self.assertRaises(Conflict):
            r.mark_manual(self.engine, "i-first", "a-first", "visible")

    def test_different_discussion_old_x_does_not_block(self):
        self.seed(legacy=True)
        self.seed("next", root="202", target="202", unresolved=False)
        before = self.store.one("SELECT * FROM items WHERE id='i-first'")
        with self.store.connect() as db:
            self.assertEqual({"i-first"}, allowed_unknown_ids(db, "next", "owner", self.now))
        self.assertEqual(before, self.store.one("SELECT * FROM items WHERE id='i-first'"))
        self.put("UPDATE execution_jobs SET owner='someone'")
        with self.store.connect() as db:
            self.assertIsNone(allowed_unknown_ids(db, "next", "owner", self.now))
        self.put("UPDATE execution_jobs SET owner=NULL")
        self.put("UPDATE accounts SET identity_hash='changed'")
        with self.store.connect() as db:
            self.assertIsNone(allowed_unknown_ids(db, "next", "owner", self.now))

    def test_later_unknown_on_another_target_with_same_root_is_not_released(self):
        self.seed(legacy=True, root="333")
        self.seed("next", root="333", target="222", unresolved=False)
        self.seed("other", root="333", target="444", aid="other", unresolved=False)
        with self.store.connect() as db:
            self.assertIsNone(allowed_unknown_ids(db, "next", "owner", self.now))
            head = db.execute("SELECT * FROM tasks WHERE id='other'").fetchone()
            payload = json.loads(
                db.execute("SELECT payload FROM items WHERE id='i-other'").fetchone()[0]
            )
            self.assertTrue(r.duplicate(db, head, payload, "x", "i-other"))

    def test_meta_history_and_old_extension_stops_after_one_check(self):
        self.seed(platform="facebook", legacy=True)
        self.seed("second", platform="facebook", root="202", target="202", checked=True)
        self.seed("next", platform="facebook", root="303", target="303", unresolved=False)
        with self.store.connect() as db:
            for prior in ("i-first", "i-second"):
                self.assertTrue(r.released_history(db, "next", "owner", prior, self.now))
        with patch.object(r, "_observe") as reader:
            self.assertEqual(
                "manual_required", r.reconcile_once(self.engine, "i-second")["r73_receipt"]["state"]
            )
            reader.assert_not_called()
        self.put("UPDATE meta_browser_claims SET submission_started=0")
        with self.store.connect() as db:
            self.assertFalse(r.released_history(db, "next", "owner", "i-first", self.now))

    def test_send_has_priority_and_stop_spends_no_read(self):
        self.seed(platform="instagram")
        self.seed("next", platform="instagram", root="202", target="202", unresolved=False)
        with patch.object(r, "_observe") as reader:
            self.assertEqual("R73SendPriority", r.reconcile_once(self.engine, "i-first")["reason"])
            self.put("UPDATE items SET due_at=2000 WHERE id='i-next'")
            self.put("UPDATE meta SET value='1' WHERE key='global_stop'")
            self.assertEqual(
                "R73ReadUnavailable", r.reconcile_once(self.engine, "i-first")["reason"]
            )
            reader.assert_not_called()
            self.put("UPDATE meta SET value='0' WHERE key='global_stop'")
            reader.side_effect = TimeoutError
            self.assertEqual(
                "manual_required", r.reconcile_once(self.engine, "i-first")["r73_receipt"]["state"]
            )
            reader.assert_called_once()

    def test_conflict_and_moderation(self):
        self.seed(conflict=True)
        self.seed("next", root="202", target="202", unresolved=False)
        with self.store.connect() as db:
            self.assertIsNone(allowed_unknown_ids(db, "next", "owner", self.now))
        with self.assertRaises(Conflict):
            r.mark_manual(self.engine, "i-first", "a-first", "visible")
        safe = dict(
            status="unknown", submission_started=True, platform_status="pending_admin_approval"
        )
        r.delivery_state(dict(attempt_id="a"), safe, safe.copy(), {})
        self.assertEqual("pending_review", safe["r73_receipt"]["state"])

    def test_click_and_link_are_not_publication(self):
        for visible in (False, True):
            safe = dict(status="unknown", submission_started=True, external_reference=self.ref)
            r.delivery_state(dict(attempt_id="a"), safe, dict(safe, r73_page_visible=visible), {})
            self.assertEqual("pending", safe["r73_receipt"]["state"])
            self.assertEqual(visible, safe["r73_receipt"]["page_visible"])
            self.assertFalse(safe["r73_receipt"]["checked"])

    def test_new_bundles_are_pinned_and_old_bundles_stay_available(self):
        for account in ext.SOURCES:
            version, digest_ = bundle(account, ext.VERSION)
            files = ext.assets(account)
            self.assertEqual(ext.VERSION, version)
            self.assertIn(digest_, files["worker.js"])
            self.assertIn(digest_, files["executor.js"])
            self.assertIn(digest_, files["profile.js"])
            self.assertEqual(ext.VERSION, json.loads(files["manifest.json"])["version"])
            self.assertIn("r73_no_prior", files["executor.js"])
            self.assertIn("r73_deferred:true", files["worker.js"])
            if shutil.which("node"):
                for name in ("worker.js", "executor.js"):
                    subprocess.run(
                        ["node", "--check"], input=files[name].encode(), check=True, timeout=15
                    )
            old = "1.3.10" if account in ext.BOUND_BUILDS else "1.3.9"
            self.assertEqual(old, bundle(account, old)[0])
            self.assertNotEqual(bundle(account, old)[1], digest_)

    def test_tabbit_mock_issues_no_inline_lookup_or_repeat_submission(self):
        from auto_promotion.backends import tabbit

        stages = []

        def fake(args, instance, code=None):
            if args[0] != "nodejs":
                return {}
            stage = args[args.index("--request-id") + 1].split("-")[0]
            stages.append(stage)
            if stage == "submit":
                self.assertIn("const r73Snapshot", code)
                if shutil.which("node"):
                    subprocess.run(
                        ["node", "--check"],
                        input=("async function fixture() {\n" + code + "\n}").encode(),
                        check=True,
                        timeout=15,
                    )
            value = (
                dict(prepared=True)
                if stage == "prepare"
                else dict(
                    status="unknown",
                    verified=False,
                    external_reference=self.ref,
                    submission_started=True,
                )
            )
            return {"status": "succeeded", "result": {"value": value}}

        request = dict(
            item_id="fixture",
            _aurax_r73=True,
            payload={
                "action": "reply",
                "text": "one observation",
                "target": "https://x.com/source/status/101",
            },
        )
        with patch.object(tabbit, "cli", side_effect=fake):
            result = tabbit.reply(
                {"identity": "owner", "tabbit_instance": "0123456789ABCDEF"},
                "execute",
                request,
                lambda _: None,
                lambda: None,
            )
            self.assertEqual(["prepare", "submit"], stages)
            self.assertEqual("R73XReceiptPending", result["reason"])
            self.assertEqual(False, result["verified"])

    def test_local_ig_coordination_releases_only_finished_owned_marker(self):
        from auto_promotion.meta_browser import MetaBrowser

        self.seed(platform="instagram")
        browser = MetaBrowser(self.engine)
        self.engine.account = lambda aid: dict(next_at=1500)
        path = Path(self.store.path).parent / "mock-state.json"
        marker = {
            "item_id": "i-first",
            "task_id": "first",
            "owner": "taken",
            "source": "auto_promotion",
            "status": "executing",
        }
        path.write_text(canonical({"coordination_inflight": marker}))
        browser.connection = lambda aid: dict(
            identity="owner", details={"coordination_paths": [str(path)]}
        )
        item = self.store.one("SELECT * FROM items WHERE id='i-first'")
        claim = self.store.one("SELECT * FROM meta_browser_claims WHERE item_id='i-first'")
        browser._legacy_result(claim, item, json.loads(item["result"]))
        self.assertIsNone(json.loads(path.read_text())["coordination_inflight"])
        receipt = path.parent / "meta-browser-receipts" / "i-first.json"
        self.assertEqual("unknown", json.loads(receipt.read_text())["status"])
        marker["owner"] = "unrelated"
        path.write_text(canonical({"coordination_inflight": marker}))
        browser._legacy_result(claim, item, json.loads(item["result"]))
        self.assertEqual(marker, json.loads(path.read_text())["coordination_inflight"])


if __name__ == "__main__":
    unittest.main()
