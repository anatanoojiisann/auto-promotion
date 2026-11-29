import asyncio
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from auto_promotion.adapters import AdapterRegistry, SimulationAdapter
from auto_promotion.core import Engine, Conflict
from auto_promotion.models import AccountInput, TaskInput, ItemInput, Policy, digest
from auto_promotion.store import Store
from auto_promotion.promotion_links import historical, x_post_id, backfill
from auto_promotion.promotion_experiments import Experiments, ExperimentInput, DemandEvidence
from auto_promotion.delivery_policy import item_deadline, late
from auto_promotion.task_progress import list_tasks, monitor, notices
from auto_promotion.local_recovery import RecoveryInput, prepare_recovery
from auto_promotion.growth import Growth
from auto_promotion.growth_models import GrowthGoal, GrowthChannel, ConversionEvent, StoreMetric
from auto_promotion.desktop_executor import DesktopExecutor
from auto_promotion import discovery_service
from auto_promotion import x_discovery_batches


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 1800000000.0
        self.store = Store(self.root / "test.db")
        self.engine = Engine(self.store, AdapterRegistry(self.root), clock=lambda: self.now)
        self.a = self.engine.add_account(AccountInput(
            platform="x", label="test", backend_label="test", mode="simulation", min_interval=0))
        self.engine.check_account(self.a["id"])

    def task(self, target="1234567890123456789", **overrides):
        policy = {"starts_at": iso(self.now), "ends_at": iso(self.now + 7200),
                  "execution_channel": "local", "execution_method": "browser", "min_interval": 0, **overrides}
        t = self.engine.create_task(TaskInput(name="fixture", account_ids=[self.a["id"]], policy=policy))
        return self.engine.set_items(t["id"], [ItemInput(account_id=self.a["id"], action="reply",
            target="https://x.com/test/status/" + target, text="A concrete reply to the original question",
            scheduled_at=iso(self.now))])

    def test_exact_id_and_reusable_history(self):
        t = self.task()
        self.task("12345678901234567890")
        with self.store.connect() as db:
            rows = historical(db, "1234567890123456789")
        self.assertEqual([t["items"][0]["id"]], [r["item_id"] for r in rows])
        self.assertFalse(rows[0]["blocks_new_interaction"])
        with self.store.connect(write=True) as db:
            db.execute("UPDATE items SET status='unknown',attempt_id='attempt-fixture' WHERE id=?", (t["items"][0]["id"],))
        with self.store.connect() as db:
            self.assertTrue(historical(db, "1234567890123456789")[0]["blocks_new_interaction"])
        self.assertIsNone(x_post_id("https://x.com.evil.test/a/status/123"))
        self.assertEqual("123", x_post_id("https://twitter.com/i/web/status/123?x=1"))

    def test_draft_progress_does_not_inherit_global_sender(self):
        from auto_promotion.workers import Workers
        t = self.task()
        Workers(self.store, lambda: self.now).start(live_enabled=True)
        row = list_tasks(self.engine)[0]
        self.assertEqual("awaiting_start", row["progress"]["state"])
        self.assertEqual(0, row["progress"]["attempted"])
        self.assertNotIn("execution", row)

    def test_completed_zero_and_unknown_are_distinct(self):
        t = self.task()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='completed' WHERE id=?", (t["id"],))
            db.execute("UPDATE items SET status='missed' WHERE task_id=?", (t["id"],))
        self.assertEqual("zero_confirmed", self.engine.task(t["id"])["progress"]["outcome"])
        with self.store.connect(write=True) as db:
            db.execute("UPDATE items SET status='unknown' WHERE task_id=?", (t["id"],))
        self.assertEqual("pending_verification", self.engine.task(t["id"])["progress"]["outcome"])

    def test_versioned_deadlines_preserve_old_policy(self):
        old = {"ends_at": iso(self.now + 7200), "dispatch_policy": "legacy"}
        new = {**old, "dispatch_policy": "desktop_window_v1"}
        self.assertEqual(self.now + 900, item_deadline(old, self.now, "reply"))
        self.assertEqual(self.now + 7200, item_deadline(new, self.now, "reply"))
        self.assertTrue(late(old, self.now, self.now + 901))
        self.assertFalse(late(new, self.now, self.now + 901))
        self.assertTrue(late(new, self.now, self.now + 7200))
        self.assertEqual("desktop_window_v1", self.task()["policy"]["dispatch_policy"])

    def test_backfill_keeps_manifest_and_payload_hashes(self):
        t = self.task()
        hashes = [(i["payload_hash"], i["payload"]) for i in t["items"]]
        backfill(self.engine)
        backfill(self.engine)
        self.assertEqual(hashes, [(i["payload_hash"], i["payload"]) for i in self.engine.task(t["id"])["items"]])
        self.assertEqual(1, len(self.store.rows("SELECT * FROM promotion_item_links")))
        # Editing the ordinary draft removes stale sidecars through the FK path.
        self.engine.set_items(t["id"], [ItemInput(account_id=self.a["id"], action="reply",
            target="https://x.com/test/status/999", text="Another original question", scheduled_at=iso(self.now))])
        self.assertEqual(1, len(self.store.rows("SELECT * FROM promotion_item_links")))

    def test_monitor_resolves_repeated_incident(self):
        t = self.task()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='active',phase='ready' WHERE id=?", (t["id"],))
        monitor(self.engine)
        monitor(self.engine)
        self.assertEqual(1, len(notices(self.engine)))
        self.engine.change_state(t["id"], "paused", source="test", reason="maintenance")
        monitor(self.engine)
        original_notice = next(n for n in notices(self.engine) if n["reason"] == "executor_not_claimed")
        self.assertIsNotNone(original_notice["resolved_at"])

    def test_recovery_never_submitted_is_idempotent_and_draft(self):
        t = self.task()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='completed' WHERE id=?", (t["id"],))
            db.execute("UPDATE items SET status='missed' WHERE task_id=?", (t["id"],))
        request = RecoveryInput(task_id=t["id"], item_ids=[t["items"][0]["id"]],
                                starts_at=iso(self.now + 60), ends_at=iso(self.now + 3600))
        new = prepare_recovery(self.engine, request)
        self.assertEqual("draft", new["state"])
        self.assertEqual(new["id"], prepare_recovery(self.engine, request)["id"])
        self.assertEqual("missed", self.engine.task(t["id"])["items"][0]["status"])

    def test_recovery_unknown_is_rejected(self):
        t = self.task()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='completed' WHERE id=?", (t["id"],))
            db.execute("UPDATE items SET status='unknown' WHERE task_id=?", (t["id"],))
        with self.assertRaises(Conflict):
            prepare_recovery(self.engine, RecoveryInput(task_id=t["id"], item_ids=[t["items"][0]["id"]],
                             starts_at=iso(self.now + 60), ends_at=iso(self.now + 3600)))

    def test_experiment_evidence_versions_and_product_scope(self):
        t = self.task()
        exp = Experiments(self.engine)
        ex = exp.create(ExperimentInput(name="value reply", project_id="aurax"))
        data = dict(item_id=t["items"][0]["id"], experiment_id=ex["id"], variant="value",
                    source_quote="How do I animate my photo?", need="animate a photo",
                    product_value="image to video", language="en", source_url=t["items"][0]["payload"]["target"])
        first = exp.evidence(DemandEvidence(**data))
        self.assertEqual(1, first["revision"])
        with self.assertRaises(Conflict):
            exp.evidence(DemandEvidence(**data))
        self.assertEqual(2, exp.evidence(DemandEvidence(**data, expected_revision=1))["revision"])
        self.assertEqual(2, len(self.store.rows("SELECT * FROM promotion_evidence_versions")))
        self.assertEqual(1, exp.report(ex["id"])["variants"]["value"]["unique_targets"])
        self.assertIsNone(exp.report(ex["id"])["variants"]["value"]["reply_rate"])

    def test_website_funnel_and_attributed_cost(self):
        growth = Growth(self.engine)
        goal = growth.save_goal(GrowthGoal(name="bags", product_kind="website", product_url="https://shop.example/bags",
            starts_at=iso(self.now-3600), ends_at=iso(self.now+3600)))
        channel = growth.add_channel(goal["id"], GrowthChannel(name="X", campaign_token="x-bags"))
        # Both users purchase, only one has a channel-backed entry.
        events = []
        for subject, cid in [("linked", channel["id"]), ("unlinked", "")]:
            events.extend([
                ConversionEvent(source="shop", event_id="visit-"+subject, kind="first_visit", subject_key=subject,
                                channel_id=cid, occurred_at=iso(self.now-100), evidence_reference="shop export"),
                ConversionEvent(source="shop", event_id="order-"+subject, kind="order", subject_key=subject,
                                channel_id=cid, occurred_at=iso(self.now-10), evidence_reference="shop export",
                                transaction_id="order-"+subject, amount_minor=2500, currency="USD")])
        self.assertEqual(4, growth.import_events(goal["id"], events)["imported"])
        self.assertEqual(4, growth.import_events(goal["id"], events)["duplicates"])
        day = datetime.fromtimestamp(self.now, timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Shanghai")).date()
        # A daily cost row is included only when its day lies in the goal window.
        with self.store.connect(write=True) as db:
            p = json.loads(db.execute("SELECT payload FROM growth_goals WHERE id=?", (goal["id"],)).fetchone()[0])
            p["starts_at"] = iso(self.now-86400)
            db.execute("UPDATE growth_goals SET payload=? WHERE id=?", (json.dumps(p),goal["id"]))
        growth.import_metrics(goal["id"], [StoreMetric(channel_id=channel["id"],day=str(day),source="cost",
            evidence_reference="cost export",spend_minor=500,currency="USD")])
        report = growth.report(goal["id"])
        self.assertEqual(2, report["event_funnel"]["order"])
        self.assertEqual(1, report["attributed_paid"])
        self.assertEqual(500, report["observed_cac_minor"])
        self.assertIn("utm_campaign=x-bags", growth.channels(goal["id"])[0]["url"])
        with self.assertRaises(Conflict):
            growth.import_events(goal["id"], [ConversionEvent(source="app", event_id="bad",kind="first_generation",
                subject_key="bad",occurred_at=iso(self.now-1),evidence_reference="export")])

    def test_discovery_goal_survives_reopen(self):
        official = self.engine.add_account(AccountInput(platform="x",label="official",backend_label="official",mode="live"))
        personal = self.engine.add_account(AccountInput(platform="x",label="personal",backend_label="personal",mode="live"))
        batch = x_discovery_batches.create(self.engine,"find 25",
            [{"role":"official","account_id":official["id"],"query":"photo app","topic_terms":["photo"],
              "signal_terms":["app"]}], {"official":[official["id"]],"personal":[personal["id"]]})
        identifier = batch["batch"]["id"]
        discovery_service.configure(self.engine, identifier, target_count=25, enabled=True)
        reopened = Engine(Store(self.store.path), AdapterRegistry(self.root), clock=lambda:self.now)
        status = discovery_service.status(reopened, identifier)
        self.assertEqual(25,status["target_count"])
        self.assertEqual("searching", status["state"])

    def test_api_and_mcp_publish_same_progress_and_new_tools(self):
        from auto_promotion.api import create_app
        from fastapi.testclient import TestClient
        from auto_promotion.mcp_server import create_server
        t=self.task()
        app=create_app(db_path=self.store.path,registry=AdapterRegistry(self.root),token="test-key")
        with TestClient(app) as client:
            headers={"authorization":"Bearer test-key"}
            tasks=client.get("/api/tasks",headers=headers).json()
            self.assertEqual("awaiting_start",tasks[0]["progress"]["state"])
            response=client.get("/api/local/overview",headers=headers)
            self.assertEqual(200,response.status_code)
            self.assertEqual("awaiting_start",response.json()["tasks"][0]["progress"]["state"])
            self.assertEqual(401, client.post("/api/meta-browser/local-executor",
                json={"account_id":self.a["id"]}).status_code)

    def test_independent_local_accounts_start_without_all_healthy(self):
        t = self.task(ordering_mode="independent_accounts", pacing_scope="account")
        self.engine.set_stop(False)
        with patch.object(self.engine, "account_readiness", return_value={
            "ready": False, "state": "unverified", "checked_at": self.now, "account_id": self.a["id"], "reason": "BrowserContextClosed",
            "message": "browser unavailable", "label": "test"}):
            started = self.engine.start_task(t["id"])
        self.assertEqual("active", started["state"])
        self.assertEqual("ready", started["phase"])
        self.assertEqual(0, started["progress"]["attempted"])

    def test_executor_enrollment_revocation_and_credential_scope(self):
        a = self.engine.add_account(AccountInput(platform="facebook",label="fb",backend_label="fb",mode="live"))
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO meta_browser_accounts VALUES(?,?,?,?,?,?,?,?,?)",(
                a["id"],"facebook:123","123","https://www.facebook.com/profile.php?id=123",
                "chrome_browser_use","chrome","{}","{}",self.now))
        service=DesktopExecutor(self.engine)
        result=service.enroll(a["id"],self.root/"extension")
        self.assertEqual("awaiting_browser",result["state"])
        cfg=json.loads((self.root/"extension/config.json").read_text(encoding="utf-8"))
        request=SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"),
            headers={"authorization":"Bearer "+cfg["executorToken"],"origin":"chrome-extension://"+"a"*32})
        body={"account_id":a["id"],"executor_id":cfg["executorId"],"protocol":1}
        self.assertEqual(a["id"],service.authenticate(request,body)["account_id"])
        with self.assertRaises(PermissionError):
            service.authenticate(request,{**body,"account_id":self.a["id"]})
        with self.assertRaises(PermissionError):
            service.authenticate(request,{**body,"protocol":True})
        service.revoke(a["id"])
        with self.assertRaises(PermissionError):
            service.authenticate(request,body)

    def test_blocked_progress_has_future_check_and_historical_reason(self):
        t = self.task()
        with self.store.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='active',phase='ready' WHERE id=?", (t["id"],))
        with patch.object(self.engine, "account_readiness", return_value={
            "account_id": self.a["id"], "ready": False, "reason": "BrowserContextClosed",
            "retry_at": self.now + 90}):
            view = list_tasks(self.engine)[0]["progress"]
        self.assertIn("BrowserContextClosed", view["blockers"])
        self.assertGreater(view["next_check_at"], self.now)
        self.assertTrue(view["can_self_recover"])

    def test_concurrent_desktop_reservation_has_one_owner(self):
        from concurrent.futures import ThreadPoolExecutor
        t=self.task()
        item=t["items"][0]
        with self.store.connect(write=True) as db:
            for identifier in ["executor-a","executor-b"]:
                db.execute("INSERT INTO desktop_executors VALUES(?,?,?,?,?,?)",
                           (identifier,self.a["id"],"chrome",1,self.now,"online"))
        pending={"item_id":item["id"],"task_id":t["id"],"account_id":self.a["id"],
                 "due":True,"payload":{**item["payload"],"action":"comment"},
                 "expires_at":self.now+300}
        browser=SimpleNamespace(pending=lambda:{"jobs":[pending]})
        service=DesktopExecutor(self.engine)
        def reserve(identifier):
            return service.reserve(browser,{"account_id":self.a["id"],"executor_id":identifier})
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(reserve,["executor-a","executor-b"]))
        self.assertEqual(1,sum(bool(r["job"]) for r in results))
        self.assertEqual(0,self.engine.task(t["id"])["progress"]["attempted"])


if __name__ == "__main__":
    unittest.main()
