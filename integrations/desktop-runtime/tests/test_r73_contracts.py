"""Isolated tests against the MCP factory, including signed policy compatibility."""

from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError

from auto_promotion import aurax_rolling, desktop_site, r73_receipts
from auto_promotion.models import Policy, TaskInput, digest, epoch


class Contracts(TestCase):
    def setUp(self):
        self.aid = "fixture-secondary"
        self.base = dict(
            project_id="aurax",
            promotion_track="high_relevance",
            execution_channel="local",
            execution_method="browser",
            pacing_scope="account",
            dispatch_policy="desktop_window_v1",
            daily_limit=8,
            starts_at="2026-12-30T15:30:00+08:00",
            ends_at=aurax_rolling.END,
        )
        self.modern = dict(
            self.base,
            aurax_r73=True,
            aurax_r73_root="x.com#123",
            search_round_ticket="grok-20261230-01",
            interaction_interval_seconds=[1200, 4200],
        )

    def task(self, policy, accounts=None):
        return TaskInput(name="Test", account_ids=accounts or [self.aid], policy=policy)

    def test_no_legacy_policy_fields_or_short_delay_on_new_drafts(self):
        older = dict(
            self.base,
            search_round_ticket="grok-20261229-01",
            interaction_interval_seconds=[120, 120],
        )
        with self.assertRaises(ValidationError):
            self.task(older)
        for raw, expected in [(self.base, [1200, 4200]), (self.modern, [1200, 4200])]:
            policy = self.task(raw).policy.model_dump(mode="json")
            self.assertEqual("search_round_ticket" in policy, raw is self.modern)
            self.assertEqual("aurax_r73" in policy, raw is self.modern)
            self.assertEqual("aurax_r73_root" in policy, raw is self.modern)
            self.assertEqual(
                digest(policy), digest(Policy.model_validate(policy).model_dump(mode="json"))
            )
            rolling = aurax_rolling.rolling_policy(policy, epoch(self.base["starts_at"]))
            self.assertEqual(rolling["interaction_interval_seconds"], expected)
            self.assertTrue(rolling["local_aurax_rolling"])
            self.assertGreaterEqual(epoch(rolling["starts_at"]), epoch("2026-12-31T01:00:00+08:00"))

    def test_fail_closed_for_unbound_or_mixed_tasks(self):
        for values in [
            dict(aurax_r73=False),
            dict(aurax_r73_root=None),
            dict(aurax_r73_root="facebook.com#1"),
            dict(aurax_r73_root=""),
            dict(aurax_r73=None),
            dict(daily_limit=9),
            dict(search_round_ticket=None),
            dict(project_id="nscandy"),
            dict(execution_channel="cloud"),
            dict(interaction_interval_seconds=[120, 120]),
        ]:
            with self.subTest(values=values), self.assertRaises(ValidationError):
                self.task(dict(self.modern, **values))
        with self.assertRaises(ValidationError):
            self.task(self.modern, [self.aid, "fixture-other"])

    def test_only_enrolled_readers_can_bind_for_you(self):
        ticket = "for-you-20261230-abc123abc123"
        allowed = ["fixture-a"]
        roles = patch.dict(desktop_site.ROLES, {"x_reader_a": "fixture-a"})
        roles.start()
        self.addCleanup(roles.stop)
        self.task(dict(self.modern, search_round_ticket=ticket), allowed)
        with self.assertRaises(ValidationError):
            self.task(dict(self.modern, search_round_ticket=ticket))
        with self.assertRaises(ValidationError):
            self.task(
                dict(
                    self.base, search_round_ticket=ticket, interaction_interval_seconds=[120, 120]
                ),
                allowed,
            )

    def test_read_403_and_link_only_are_not_confirmations(self):
        for visible in [False, True]:
            safe = dict(
                status="unknown",
                submission_started=True,
                external_reference="https://x.com/me/status/1",
            )
            raw = dict(r73_page_visible=visible, receipt_api_issue="HTTP403")
            r73_receipts.delivery_state(dict(attempt_id="original"), safe, raw, {})
            self.assertEqual(safe["r73_receipt"]["state"], "pending")
            self.assertEqual(safe["r73_receipt"]["page_visible"], visible)
            self.assertFalse(safe.get("verified"))
            self.assertEqual(safe["r73_receipt"]["attempt_id"], "original")
