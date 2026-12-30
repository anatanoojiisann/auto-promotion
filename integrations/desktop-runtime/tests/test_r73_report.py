"""Read-only report fixtures. No real accounts, identifiers, profiles or unscoped ledger."""

import json
import sqlite3
import unittest
from types import SimpleNamespace

import r73_report as report


class Report(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE settings(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE q(reader, root, source, url, state, reason, updated, bound, due, lease, tries, idx);
        """)
        self.queue = SimpleNamespace(db=db)
        self.owners = ["reader-" + str(i) for i in range(8)]
        self.goal = dict(
            state="active",
            digest="current",
            packet={
                "scope": {"targets": self.owners, "generation": "session", "search_rounds": 73}
            },
        )
        self.record("plan", dict(active=True, generation="session", search_rounds=73))
        for i, owner in enumerate(self.owners):
            self.ticket(owner, i, "current")
        self.ticket(self.owners[0], 9, "older")
        db.execute("PRAGMA query_only=ON")

    def record(self, key, obj):
        self.queue.db.execute(
            "INSERT INTO settings VALUES (?,?)", ("continuation:" + key, json.dumps(obj))
        )

    def ticket(self, owner, i, grant):
        ticket = "ticket-" + str(i)
        root = "discussion-" + str(i)
        self.record(
            "round72_ticket:" + ticket,
            dict(
                version=73,
                account=owner,
                grant=grant,
                generation="session",
                ticket=ticket,
                state="review",
                returned=2,
                selected=[],
                limit=1,
                candidates=[root],
                number=i,
            ),
        )
        self.queue.db.execute(
            "INSERT INTO q VALUES(?,?,?,?,?,NULL,100,0,0,0,0,?)",
            (
                owner,
                root,
                ticket + "#1",
                "https://example.org/" + root,
                "waiting" if i % 2 else "manual",
                i,
            ),
        )

    def test_eight_queues_only_count_current_grant(self):
        for i, owner in enumerate(self.owners):
            result = report.status(self.queue, owner, self.goal, now=500)
            self.assertEqual([r["ticket"] for r in result["batches"]], ["ticket-" + str(i)])
            self.assertEqual(
                result["batches"][0]["outcome"], "pending_read" if i % 2 else "editor_backlog"
            )
            self.assertEqual(len(result["alerts"]), 0 if i % 2 else 1)
            self.assertEqual(len(report.waiting(self.queue, owner, self.goal, 500)), i % 2)
        paused = report.status(self.queue, self.owners[0], dict(self.goal, state="paused"), now=500)
        self.assertFalse(paused["alerts"])

    def test_zero_selected_reasons(self):
        review = dict(state="review", selected=[])
        for state, expected in [
            ("held", "evidence_or_permission_hold"),
            ("retry", "pending_read"),
            ("manual", "awaiting_editor"),
            ("rejected", "review_rejected"),
        ]:
            from collections import Counter

            self.assertEqual(report._outcome(review, Counter([state]), 0), expected)
        self.assertEqual(report._outcome(dict(state="unconfirmed"), {}, 0), "source_unconfirmed")

    def test_receipt_totals_deduplicate_attempts_and_distinguish_visible(self):
        confirmed = dict(
            task="one",
            account="owner",
            brand="aurax",
            authorization="confirmed",
            root="a",
            target="a",
            receipt=dict(
                state="confirmed",
                verified=True,
                receipt="link",
                attempt="original",
                manifest="hash",
                account="owner",
                item="item",
                brand="aurax",
                root="a",
            ),
        )
        unknown = dict(
            confirmed,
            task="two",
            root="b",
            target="b",
            authorization="unknown",
            receipt=dict(state="unknown", attempt="second"),
        )
        parked = dict(
            state="manual_required", visible=True, target="b", discussion="b", attempt="second"
        )
        rows = [confirmed, confirmed, unknown]
        counts = report.totals(rows, {"two": parked})
        self.assertEqual(counts["attempted"], 2)
        self.assertEqual(counts["visible_unconfirmed"], 1)
        self.assertEqual(counts["completed_total"], 1)
        self.assertEqual(counts["manual_required"], 1)
        manual = dict(parked, state="manual_verified")
        self.assertEqual(report.totals(rows, {"two": manual})["completed_total"], 2)
        for mismatch in [dict(attempt="wrong"), dict(reference="link"), dict(discussion="a")]:
            self.assertEqual(
                report.totals(rows, {"two": dict(manual, **mismatch)})["completed_total"], 1
            )
        with self.assertRaises(ValueError):
            report.totals([confirmed, dict(confirmed, target="other")], {})
