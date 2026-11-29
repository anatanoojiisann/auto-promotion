"""Offline regression checks for the configured seven-platform campaign policy."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from auto_promotion import x_discovery_batches
from auto_promotion.adapters import AdapterRegistry
from auto_promotion.aurax_hours import (
    RULES,
    candidate_order,
    configured_policy,
    dispatch_blocker,
    next_publish_at,
    preview,
)
from auto_promotion.campaigns import Campaigns
from auto_promotion.content_queue import ContentBatch, ContentDraft, ContentQueue
from auto_promotion.core import Conflict, Engine
from auto_promotion.delivery_policy import item_deadline, late
from auto_promotion.models import (
    AccountInput,
    AccountProfile,
    CampaignInput,
    DraftItemInput,
    ItemInput,
    PLATFORMS,
    Policy,
    PoolInput,
    OpportunityInput,
    TaskInput,
)
from auto_promotion.pools import Pools
from auto_promotion.store import Store


def et(hour, minute=0, month=11, day=26):
    return datetime(
        2026, month, day, hour, minute, tzinfo=ZoneInfo("America/New_York")
    ).timestamp()


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


class AudienceRulesTests(unittest.TestCase):
    def test_local_x_override_is_bounded_and_respects_quiet_hours(self):
        policy = Policy(
            project_id="aurax", promotion_track="high_relevance",
            execution_channel="local", execution_method="browser",
            execution_channel_source="User requested this local X batch now",
            starts_at=iso(et(23)), ends_at=iso(et(1, day=27)),
            local_x_window_override_until=iso(et(1, day=27)),
        )
        values = policy.model_dump(mode="json")
        self.assertEqual(next_publish_at(et(23, 30), values), et(23, 30))
        self.assertNotEqual(next_publish_at(et(1, day=27), values), et(1, day=27))
        self.assertNotIn("local_x_window_override_until", Policy(
            starts_at=iso(et(22)), ends_at=iso(et(23)),
        ).model_dump(mode="json"))
        with self.assertRaises(ValueError):
            Policy(
                project_id="aurax", promotion_track="realtime",
                execution_channel="local", execution_method="browser",
                execution_channel_source="Requested", starts_at=iso(et(23)),
                ends_at=iso(et(1, day=27)), local_x_window_override_until=iso(et(1, day=27)),
            )

    def test_local_ig_override_expires_and_preserves_coastal_quiet_hours(self):
        policy = {
            "project_id": "aurax",
            "promotion_track": "high_relevance",
            "starts_at": iso(et(22)),
            "local_ig_window_override_until": iso(et(2, day=27)),
        }
        self.assertEqual(next_publish_at(et(23), policy), et(23))
        self.assertEqual(next_publish_at(et(1, day=27), policy), et(13, day=27))
        self.assertEqual(next_publish_at(et(22, day=27), policy), et(13, day=28))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name)
        self.now = et(12)
        self.engine = Engine(
            Store(folder / "hours.db"), AdapterRegistry(folder), clock=lambda: self.now
        )
        self.policy = {
            "project_id": "aurax",
            "starts_at": iso(et(0)),
            "ends_at": iso(et(23, day=28)),
        }

    def task(self, platform="telegram", **overrides):
        account = self.engine.add_account(
            AccountInput(
                platform=platform,
                label=platform,
                backend_label=platform,
                mode="simulation",
            )
        )
        return self.engine.create_task(
            TaskInput(
                name="AuraX audience",
                account_ids=[account["id"]],
                policy={**self.policy, **overrides},
            )
        )

    def test_seven_platform_normal_task_defaults(self):
        self.assertEqual(set(RULES["platforms"]), set(PLATFORMS))
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                task = self.task(platform)
                self.assertEqual(task["state"], "draft")
                self.assertEqual(task["policy"]["promotion_track"], "high_relevance")
                self.assertEqual(
                    task["policy"]["queries"],
                    RULES["tracks"]["high_relevance"]["queries"],
                )
                self.assertEqual(task["policy"]["languages"], ["en", "fr"])
                self.assertFalse(task["items"])
                self.assertEqual(
                    list(preview(et(21), platform)["platforms"]), [platform]
                )
                action = (
                    "send_message" if platform in {"telegram", "discord"} else "reply"
                )
                sample = ItemInput(
                    account_id=task["account_ids"][0],
                    action=action,
                    target="sample",
                    text="A concrete answer.",
                    scheduled_at=iso(et(6)),
                )
                with self.assertRaisesRegex(Conflict, "时段"):
                    self.engine.set_items(task["id"], [sample])

    def test_market_windows_in_winter_and_summer(self):
        for month, beijing_hour in [(11, 10), (7, 9)]:
            realtime = {**self.policy, "promotion_track": "realtime"}
            daytime = {**self.policy, "promotion_track": "high_relevance"}
            for minute in range(0, 24 * 60):
                at = et(minute // 60, minute % 60, month)
                h = minute // 60
                self.assertEqual(
                    next_publish_at(at, self.policy) == at, h < 1 or h >= 12
                )
                self.assertEqual(next_publish_at(at, realtime) == at, 19 <= h < 23)
                self.assertEqual(next_publish_at(at, daytime) == at, 13 <= h < 17)
            self.assertEqual(
                datetime.fromtimestamp(
                    et(21, month=month), ZoneInfo("Asia/Shanghai")
                ).hour,
                beijing_hour,
            )

    def test_dst_transition_and_legacy_brand_scope(self):
        for month, day in [(3, 8), (11, 1)]:
            start = datetime(2026, month, day, tzinfo=timezone.utc)
            for minute in range(0, 36 * 60, 5):
                at = (start + timedelta(minutes=minute)).timestamp()
                quiet = any(
                    1 <= datetime.fromtimestamp(at, ZoneInfo(city)).hour < 9
                    for city in ("America/New_York", "America/Los_Angeles")
                )
                self.assertEqual(
                    next_publish_at(at, {"project_id": "default"}, "AuraX X") == at,
                    not quiet,
                )
                self.assertEqual(
                    next_publish_at(at, {"project_id": "aigram"}, "Shared account"), at
                )
        self.assertEqual(
            next_publish_at(et(8), {"project_id": "default"}, "AuraX X"), et(12)
        )

    def test_old_policy_and_campaign_input(self):
        plain = {
            "starts_at": self.policy["starts_at"],
            "ends_at": self.policy["ends_at"],
        }
        self.assertNotIn("promotion_track", Policy(**plain).model_dump())
        task = TaskInput(name="Other project", account_ids=["shared"], policy=plain)
        self.assertNotIn("promotion_track", task.policy.model_dump())
        campaign = CampaignInput(
            name="AuraX campaign",
            pool_id="pool",
            opportunity_ids=["id"],
            policy={**plain, "promotion_track": "realtime", "languages": ["en"]},
        )
        configured = configured_policy(campaign.policy, campaign.name)
        self.assertEqual(configured.project_id, "aurax")
        self.assertEqual(configured.languages, ["en"])
        self.assertEqual(configured.queries, RULES["tracks"]["realtime"]["queries"])
        self.assertEqual(campaign.policy.project_id, "default")

    def test_recent_activity_and_explicit_market_tags(self):
        def source(label, tag, hours):
            return {
                "id": label,
                "payload": {
                    "audience": [tag],
                    "value": 0.75,
                    "published_at": iso(self.now - hours * 3600),
                },
            }

        sources = [
            source("unknown", "English", 1),
            source("nz", "country:NZ", 1),
            source("old", "US", 12),
            source("ca", "Canada", 1),
        ]
        realtime = {**self.policy, "promotion_track": "realtime"}
        self.assertEqual(
            [
                s["id"]
                for s in sorted(
                    sources, key=lambda s: candidate_order(s, realtime, self.now)
                )
            ],
            ["ca", "nz", "unknown", "old"],
        )
        self.assertEqual(
            candidate_order(sources[0], {"project_id": "aigram"}, self.now),
            (-0.75, "unknown"),
        )

    def test_set_items_checks_explicit_and_automatic_schedule(self):
        task = self.task("x", promotion_track="realtime")
        item = dict(
            account_id=task["account_ids"][0],
            action="reply",
            target="https://x.com/creator/status/1234567890123456789",
            text="Use one source image.",
        )
        with self.assertRaisesRegex(Conflict, "时段"):
            self.engine.set_items(
                task["id"], [ItemInput(**item, scheduled_at=iso(et(16)))]
            )
        task = self.engine.set_items(task["id"], [DraftItemInput(**item)])
        self.assertEqual(task["items"][0]["due_at"], et(19))
        self.assertFalse(task["items"][0]["attempt_id"])

    def test_native_delivery_and_realtime_expiry(self):
        self.assertEqual(
            dispatch_blocker(self.policy, "", et(14), et(3)),
            "aurax_scheduled_outside_window",
        )
        self.assertEqual(
            dispatch_blocker(self.policy, "", et(3), et(14)),
            "aurax_publish_window_closed",
        )
        realtime = {
            **self.policy,
            "promotion_track": "realtime",
            "dispatch_policy": "desktop_window_v1",
        }
        self.assertIsNone(dispatch_blocker(realtime, "", et(22), et(21)))
        self.assertIsNone(dispatch_blocker(realtime, "", et(13), et(21), native=True))
        self.assertEqual(
            dispatch_blocker(realtime, "", et(6), et(21), native=True),
            "aurax_publish_window_closed",
        )
        self.assertEqual(
            dispatch_blocker(realtime, "", et(19, day=27), et(21)),
            "aurax_realtime_window_elapsed",
        )
        self.assertTrue(late(realtime, et(22), et(23)))
        self.assertEqual(item_deadline(realtime, et(22), "reply"), et(23))

    def test_closed_queue_never_enters_adapter(self):
        self.now = et(22, 58)
        self.engine.set_stop(False)
        task = self.task(
            "telegram", promotion_track="realtime", target_allowlist=["@example"]
        )
        account = task["account_ids"][0]
        self.engine.check_account(account)
        self.engine.start_task(task["id"], sending=False)
        message = ItemInput(
            account_id=account,
            action="send_message",
            target="@example",
            text="Check the framing on the first image.",
            scheduled_at=iso(et(22, 59)),
        )
        self.engine.set_items(task["id"], [message])
        self.engine.prepare(task["id"])
        self.engine.start_task(task["id"])
        self.now = et(23)
        with patch.object(
            self.engine, "call", side_effect=AssertionError("unexpected adapter call")
        ):
            self.assertEqual(self.engine.run_once(task["id"])["processed"], [])
        self.assertEqual(self.engine.task(task["id"])["items"][0]["status"], "missed")
        self.assertFalse(self.engine.store.rows("SELECT id FROM attempts"))

    def test_invalid_content_does_not_reserve_sources(self):
        task = self.task("telegram", promotion_track="realtime")
        account = task["account_ids"][0]
        queue = ContentQueue(self.engine)
        entry = queue.put(
            ContentDraft(
                platform="telegram",
                action="send_message",
                idempotency_key="sample",
                target="@example",
                text="Test the still.",
            )
        )
        batch = ContentBatch(
            idempotency_key="too-late",
            task=TaskInput(
                name="AuraX",
                account_ids=[account],
                policy={**self.policy, "promotion_track": "realtime"},
            ),
            assignments=[
                {
                    "content_id": entry["id"],
                    "account_id": account,
                    "scheduled_at": iso(et(20, day=27)),
                }
            ],
        )
        with self.assertRaisesRegex(Conflict, "重新核对"):
            queue.materialize(batch)
        self.assertFalse(self.engine.store.rows("SELECT id FROM content_queue_batches"))
        self.assertIsNone(queue.get(entry["id"])["binding"])

    def test_campaign_plan_intersects_profile_and_reuses_daylight_policy(self):
        account = self.task()["account_ids"][0]
        self.engine.check_account(account)
        pools = Pools(self.engine)
        pools.set_profile(
            account,
            AccountProfile(
                languages=["en"],
                topics=["video"],
                timezone="America/Los_Angeles",
                work_start_hour=12,
                work_end_hour=18,
            ),
        )
        pool = pools.save(PoolInput(name="Creators", account_ids=[account]))
        campaigns = Campaigns(self.engine)
        source = OpportunityInput(
            platform="telegram",
            action="reply",
            external_id="one",
            target="@example",
            reply_to=9,
            language="en",
            title="AI video on iPhone",
            context="image to video",
            draft_text="Try a small movement with the first frame fixed.",
            confidence=0.95,
        )
        imported = campaigns.import_content([source])
        campaign = campaigns.create(
            CampaignInput(
                name="AuraX",
                pool_id=pool["id"],
                opportunity_ids=imported["ids"],
                policy=self.policy,
            )
        )
        self.assertEqual(
            campaign["config"]["policy"]["promotion_track"], "high_relevance"
        )
        plan = campaigns.plan(campaign["id"])
        assignment = plan["assignments"][0]
        self.assertEqual(assignment["status"], "planned")
        self.assertEqual(
            datetime.fromisoformat(assignment["payload"]["scheduled_at"]).timestamp(),
            et(15),
        )

    def test_template_search_and_realtime_windows(self):
        engine = self.engine
        with patch.object(
            engine,
            "account",
            return_value={"platform": "x", "mode": "live", "disabled": 0},
        ):
            batches = {
                t: x_discovery_batches.aurax(
                    engine, "brand", ["creator"], promotion_track=t
                )
                for t in RULES["tracks"]
            }
        search = Mock(return_value={"candidates": [], "read_state": "ok"})
        with patch.object(engine, "search_x_content", search):
            self.assertEqual(
                x_discovery_batches.step(engine, batches["realtime"]["batch"]["id"])[
                    "retry_at"
                ],
                et(19),
            )
            search.assert_not_called()
            x_discovery_batches.step(engine, batches["high_relevance"]["batch"]["id"])
            self.assertEqual(search.call_args.kwargs["lookback_hours"], 72)
            self.now = et(21)
            x_discovery_batches.step(engine, batches["realtime"]["batch"]["id"])
            self.assertEqual(search.call_args.kwargs["lookback_hours"], 2)
