import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from auto_promotion import x_discovery_batches as batches
from auto_promotion.adapters import AdapterRegistry
from auto_promotion.aurax_hours import candidate_order, preview
from auto_promotion.campaigns import Campaigns
from auto_promotion.core import Conflict, Engine
from auto_promotion.models import AccountInput, OpportunityInput
from auto_promotion.store import Store


class ReviewedShortlistTests(unittest.TestCase):
    def test_next_windows_follow_new_york_daylight_saving(self):
        for month, utc_hours in ((7, [17, 23, 1]), (11, [18, 0, 2])):
            at = datetime(2026, month, 18, 12, tzinfo=ZoneInfo("America/New_York"))
            starts = preview(at.timestamp())["upcoming_window_starts"]
            self.assertEqual([s["promotion_track"] for s in starts],
                             ["high_relevance", "realtime", "realtime"])
            self.assertEqual([datetime.fromisoformat(s["at_utc"]).hour for s in starts], utc_hours)

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.now = 1800000000
        self.engine = Engine(Store(root / "test.db"), AdapterRegistry(root), clock=lambda: self.now)
        self.accounts = {}
        for role in ("official", "personal"):
            self.accounts[role] = [self.engine.add_account(AccountInput(
                platform="x", label=role, backend_label=role, mode="live"))["id"]]
        self.reader = self.accounts["personal"][0]
        self.query = dict(account_id=self.reader, role="personal", query="Kling help",
                          topic_terms=["Kling"], signal_terms=["help", "?"])
        self.batch = batches.create(self.engine, "review", [self.query], self.accounts,
                                    promotion_track="high_relevance", target_count=3)["batch"]["id"]
        self.posts = {}

    def observe(self, texts):
        for i, text in enumerate(texts, 1):
            post_id = str(i)
            self.posts[post_id] = dict(id=post_id, text=text, source_event_at=self.now - i,
                                       url="https://x.com/i/web/status/" + post_id)
        with patch.object(self.engine, "search_x_content", return_value={
                "candidates": list(self.posts.values()), "read_state": "partial"}):
            batches.step(self.engine, self.batch)

    def qualify(self, post_id, priority):
        post = self.posts[post_id]
        with patch.object(self.engine, "call", return_value={"candidates": [post], "read_state": "partial"}):
            batches.read_context(self.engine, self.batch, post_id, self.reader)
        return batches.review(self.engine, self.batch, post_id, decision="qualified",
                              note="Reviewed the original discussion", context=post["text"],
                              context_source=post["url"], account_id=self.reader, priority=priority)

    def test_existing_batch_can_be_read_while_another_connection_has_the_write_lock(self):
        self.observe(["Kling help with drift"])
        self.engine.store.lock_timeout = 0.05
        self.engine.store.lock_retry_delays = ()
        with self.engine.store.connect(write=True):
            result = batches.get(self.engine, self.batch, summary_only=True)
        self.assertEqual(result["shortlist"]["unique_observed"], 1)

    def test_fill_partial_then_replace_lower_tier_on_new_high_review(self):
        self.observe(["Kling motion tests", "Kling help with drift", "Which Kling model?",
                      "Kling help on reference frames", "Nice unrelated post"])
        first = self.qualify("1", "P2")["shortlist"]
        self.assertEqual(first["remaining"], 2)
        self.assertEqual(first["high_priority_shortfall"], 3)
        self.assertEqual(first["next_step"], "review_candidates")
        self.assertEqual(first["review_next"][0], {"post_id": "3", "priority_hint": "P0"})
        self.qualify("2", "P1")
        mixed = self.qualify("3", "P0")["shortlist"]
        self.assertEqual([p["post_id"] for p in mixed["selected"]], ["3", "2", "1"])
        self.assertEqual(mixed["remaining"], 0)
        self.assertEqual(mixed["high_priority_shortfall"], 1)
        more = self.qualify("4", "P1")["shortlist"]
        self.assertEqual([p["post_id"] for p in more["selected"]], ["3", "2", "4"])
        self.assertEqual(more["next_step"], "shortlist_ready")
        with self.assertRaisesRegex(Conflict, "DiscoveryTopicAndSignalRequired"):
            self.qualify("5", "P2")
        self.assertEqual(self.engine.store.one("SELECT COUNT(*) n FROM tasks")["n"], 0)
        self.assertEqual(self.engine.store.one("SELECT COUNT(*) n FROM attempts")["n"], 0)

    def test_duplicate_extension_and_backoff_do_not_drop_work_or_repeat_queries(self):
        with patch.object(self.engine, "search_x_content", return_value={
            "read_state": "timeout", "reason": "TimeoutError", "read_failure_step": "identity_check",
            "retry_after_seconds": 120, "candidates": [],
        }):
            batches.step(self.engine, self.batch)
        waiting = batches.step(self.engine, self.batch)
        self.assertEqual(waiting["retry_at"], self.now + 120)
        updated = {**self.query, "query": "Kling camera drift"}
        batches.extend(self.engine, self.batch, [updated, {**updated, "query": "KLING   camera drift"}])
        detail = batches.extend(self.engine, self.batch, [updated])
        self.assertEqual(len(detail["queries"]), 2)
        self.assertEqual(detail["queries"][0]["detail"]["read_failure_step"], "identity_check")
        self.assertEqual(detail["shortlist"]["next_step"], "step_due_query")
        with patch.object(self.engine, "search_x_content", return_value={
            "read_state": "partial", "reason": "browser_results_not_observable",
            "search_diagnostics": {"available": True, "primary_column_present": True,
                                   "empty_message_visible": True}, "candidates": [],
        }):
            second = batches.step(self.engine, self.batch)
        self.assertEqual((second["state"], second["reason"]), ("finished", "visible_no_results"))
        self.assertEqual(batches.get(self.engine, self.batch)["shortlist"]["next_step"], "resume_due_reads")

    def test_run_new_query_immediately_without_bypassing_scope_or_backoff(self):
        new = {**self.query, "query": '"Kling" "how do"'}
        state = batches.extend(self.engine, self.batch, [new])
        query_id = state["queries"][1]["id"]
        with patch.object(self.engine, "search_x_content", return_value={
            "read_state": "timeout", "retry_after_seconds": 120, "candidates": [],
        }) as read:
            with self.assertRaisesRegex(Conflict, "DiscoveryQueryNotFoundInBatch"):
                batches.step(self.engine, self.batch, query_id="unknown")
            first = batches.step(self.engine, self.batch, query_id=query_id)
            self.assertEqual(first["state"], "retry")
            read.assert_called_once_with(self.reader, new["query"], lookback_hours=72, timeout_seconds=75, max_results=100)
            self.assertEqual(batches.step(self.engine, self.batch, query_id=query_id)["retry_at"], self.now + 120)
            self.assertEqual(read.call_count, 1)
            self.now += 120
            read.return_value = {"read_state": "partial", "candidates": []}
            self.assertEqual(batches.step(self.engine, self.batch, query_id=query_id)["state"], "finished")
            self.assertEqual(batches.step(self.engine, self.batch, query_id=query_id)["state"], "idle")
            self.assertEqual(read.call_count, 2)
        self.assertEqual(batches.get(self.engine, self.batch, summary_only=True)["queries"][0]["state"], "queued")

    def test_full_reserve_shortlist_keeps_searching_for_high_priority(self):
        self.batch = batches.create(self.engine, "standard", [self.query], self.accounts,
                                    promotion_track="high_relevance", target_count=1, auto_expand=True)["batch"]["id"]
        self.observe(["Kling camera tests"])
        mixed = self.qualify("1", "P2")["shortlist"]
        self.assertEqual((mixed["remaining"], mixed["high_priority_shortfall"]), (0, 1))
        post = dict(id="2", text="Kling help with drift?", url="https://x.com/i/web/status/2",
                    source_event_at=self.now)
        self.posts["2"] = post
        with patch.object(self.engine, "search_x_content", return_value={"read_state": "partial", "candidates": [post]}) as read:
            self.assertEqual(batches.step(self.engine, self.batch)["observed_count"], 1)
            self.assertEqual(read.call_args.args[1], '"Kling" "help"')
            final = self.qualify("2", "P0")["shortlist"]
            self.assertEqual(final["selected"][0]["post_id"], "2")
            self.assertEqual(batches.step(self.engine, self.batch)["state"], "ready")
            self.assertEqual(read.call_count, 1)
        self.assertEqual(len(batches.get(self.engine, self.batch)["queries"]), 2)
        self.assertEqual(self.engine.store.one("SELECT COUNT(*) n FROM tasks")["n"], 0)

    def test_read_failure_does_not_launch_variants_or_count_as_empty(self):
        batch = batches.create(self.engine, "standard", [self.query], self.accounts,
                               promotion_track="high_relevance", target_count=2, auto_expand=True)["batch"]["id"]
        with patch.object(self.engine, "search_x_content", return_value={
            "read_state": "partial", "reason": "TabbitInventoryUnavailable", "candidates": [],
        }) as read:
            self.assertEqual(batches.step(self.engine, batch)["state"], "retry")
            self.assertEqual(batches.step(self.engine, batch)["reason"], "query_backoff")
            self.assertEqual(read.call_count, 1)
        self.assertEqual(len(batches.get(self.engine, batch)["queries"]), 1)

    def test_custom_queries_and_unrelated_words_stay_scoped(self):
        self.observe(["No matches"])
        with patch.object(self.engine, "search_x_content", side_effect=AssertionError("unexpected expansion")):
            self.assertEqual(batches.step(self.engine, self.batch)["reason"], "no_due_query")
        self.assertEqual(batches._matches("IMAGE‑TO‑VIDEO: what   app？", ["image to video", "what app", "?"]),
                         ["image to video", "what app", "?"])
        self.assertEqual(batches._matches("paid clips", ["AI", "lip sync"]), [])

    def test_closed_batch_can_be_inspected_and_cannot_issue_more_reads(self):
        self.observe(["Kling help?"])
        batches.extend(self.engine, self.batch, [{**self.query, "query": "next topic"}])
        self.assertEqual(batches.close(self.engine, self.batch), batches.close(self.engine, self.batch))
        with patch.object(self.engine, "search_x_content", side_effect=AssertionError("unexpected search")):
            self.assertEqual(batches.step(self.engine, self.batch)["state"], "closed")
            with self.assertRaisesRegex(Conflict, "DiscoveryBatchClosed"):
                batches.read_context(self.engine, self.batch, "1", self.reader)
            with self.assertRaisesRegex(Conflict, "DiscoveryBatchClosed"):
                batches.extend(self.engine, self.batch, [self.query])
        archive = batches.get(self.engine, self.batch)
        self.assertEqual(len(archive["candidates"]), 1)
        self.assertEqual([q["state"] for q in archive["queries"]], ["finished", "cancelled"])
        self.assertEqual(archive["shortlist"]["next_step"], "closed")

    def test_shared_campaign_planner_uses_reviewed_priority_and_preserves_legacy_imports(self):
        base = dict(platform="x", external_id="123", target="https://x.com/example/status/123")
        old = OpportunityInput(**base)
        self.assertNotIn("priority", old.model_dump())
        campaigns = Campaigns(self.engine)
        campaigns.import_content([old])
        self.assertEqual(campaigns.import_content([old])["duplicates"], 1)
        campaigns.import_content([OpportunityInput(**base, priority="P1")])
        self.assertEqual(campaigns.import_content([old], preserve_review=True)["duplicates"], 1)
        sources = [
            {"id": grade, "payload": {"value": score, "priority": grade, "audience": [market]}}
            for grade, score, market in (("P2", 1, "US"), ("P0", 0.5, "CA"), ("P1", 0.7, "AU"))
        ]
        self.assertEqual([o["id"] for o in sorted(sources, key=lambda o: candidate_order(o, {"project_id": "aurax"}, self.now))],
                         ["P0", "P1", "P2"])

    def test_expired_reserved_and_related_posts_stay_out_of_new_shortlist(self):
        self.observe(["Kling help?", "Kling help with costs", "Kling reference frame"])
        self.qualify("1", "P0")
        self.qualify("2", "P1")
        self.qualify("3", "P2")
        with self.engine.store.connect(write=True) as db:
            db.execute("INSERT INTO tasks(id,name,mode,state,account_ids,account_snapshot,policy,policy_hash,created_at,updated_at) "
                       "VALUES('draft','existing','live','draft','[]','[]','{}','hash',1,1)")
            db.execute("INSERT INTO items(id,task_id,account_id,position,payload,payload_hash,due_at,status) "
                       "VALUES('a','draft',?,1,?,'hash',1,'not_attempted')",
                       (self.reader, '{"target":"https://x.com/author/status/1"}'))
            db.execute("UPDATE x_discovery_candidates SET source=json_set(source,'$.conversation_id','thread') "
                       "WHERE batch_id=? AND post_id IN ('2','3')", (self.batch,))
        result = batches.get(self.engine, self.batch, summary_only=True)
        self.assertNotIn("candidates", result)
        selected = result["shortlist"]
        self.assertEqual([p["post_id"] for p in selected["selected"]], ["2"])
        self.assertEqual(selected["excluded"], {"existing_task": 1, "same_discussion": 1})
        self.now += 73 * 3600
        self.assertEqual(batches.get(self.engine, self.batch)["shortlist"]["remaining"], 3)

    def test_legacy_review_keeps_positive_evidence_and_refresh_clears_tier(self):
        self.observe(["Kling help with drift"])
        value = self.qualify("1", None)
        self.assertEqual(value["candidates"][0]["priority_source"], "previously_qualified_without_tier")
        self.assertEqual(value["shortlist"]["selected"][0]["priority"], "P2")
        with patch.object(self.engine, "call", return_value={"candidates": [], "read_state": "timeout"}):
            batches.read_context(self.engine, self.batch, "1", self.reader)
        self.assertEqual(batches.get(self.engine, self.batch)["shortlist"]["selected"], [])
