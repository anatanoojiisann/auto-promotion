"""Offline R73 historical blockers. Uses the real guards and an isolated temporary Store."""

import json
import unittest

import test_r73_receipts as fixtures

from auto_promotion import r73_receipts as r
from auto_promotion.models import canonical, digest
from auto_promotion.x_history_ack import allowed_unknown_ids


class HistoricalReceipts(unittest.TestCase):
    setUp = fixtures.Receipts.setUp
    seed = fixtures.Receipts.seed
    put = fixtures.Receipts.put

    def summary(self, name="old"):
        with self.store.connect() as db:
            count = db.total_changes
            report = r.history_check(db, "i-" + name, self.now)
            self.assertEqual(db.total_changes, count)
            return report

    def fixture(self, *, challenge=False, cleared=True, proof=True, root="302"):
        self.seed("old", legacy=True)
        self.seed("other", root=root, target="303", unresolved=False)
        self.put("UPDATE tasks SET created_at=990 WHERE id='other'")
        snapshot = [dict(id="owner", platform="x", backend_label="owner", mode="live")]
        with self.store.connect(write=True) as db:
            policy = json.loads(db.execute("SELECT policy FROM tasks WHERE id='old'").fetchone()[0])
            db.execute(
                "UPDATE tasks SET account_snapshot=?,policy_hash=?,state=? WHERE id='old'",
                (
                    canonical(snapshot),
                    digest(dict(accounts=snapshot, policy=policy)),
                    "completed" if challenge else "paused",
                ),
            )
            db.execute(
                "UPDATE accounts SET health=?",
                (
                    canonical(
                        dict(
                            identity_verified=True,
                            healthy=True,
                            reason="account_read_verified",
                            last_verified_at=980,
                        )
                    ),
                ),
            )
            result = dict(status="unknown", verified=False, submission_started=challenge)
            if challenge:
                result.update(
                    reason="XChallengeRequired",
                    execution_step="receipt_lookup",
                    external_reference=self.ref,
                    account_block_generation=20,
                    account_block_reason="x_challenge",
                    account_block_since=905,
                )
                if cleared:
                    db.execute(
                        "INSERT INTO audit(at,kind,details) VALUES(920,'account.outbound_resumed',?)",
                        (canonical(dict(account_id="owner", generation=21)),),
                    )
            else:
                result.update(reason="worker_lease_expired", execution_step="account_state_check")
                if cleared:
                    db.execute(
                        "INSERT INTO audit(at,kind,details,task_id) VALUES(920,'attempt.recovered_unknown',?,'old')",
                        (canonical(dict(item_id="i-old")),),
                    )
            db.execute(
                "UPDATE items SET result=?,external_reference=? WHERE id='i-old'",
                (canonical(result), result.get("external_reference")),
            )
        if proof:
            self.seed("later", legacy=True, root="209", target="209")
            link = "https://x.com/owner/status/299"
            self.put(
                "UPDATE items SET claimed_at=940,status='confirmed',result=?,external_reference=? WHERE id='i-later'",
                canonical(dict(status="confirmed", verified=True, external_reference=link)),
                link,
            )
            self.put(
                "UPDATE attempts SET outcome='confirmed',started_at=940,finished_at=949 WHERE item_id='i-later'"
            )
            self.put("UPDATE execution_jobs SET state='confirmed' WHERE reference_id='i-later'")

    def test_unknown_remains_unchanged_and_cannot_retry(self):
        self.fixture()
        self.assertEqual(self.summary()["followup_task_id"], "later")
        with self.store.connect() as db:
            self.assertEqual(allowed_unknown_ids(db, "other", "owner", 1000), {"i-old"})
            self.assertEqual(
                tuple(
                    db.execute("SELECT status,attempt_id FROM items WHERE id='i-old'").fetchone()
                ),
                ("unknown", "a-old"),
            )
            self.assertFalse(r.released_history(db, "old", "owner", "i-old", 1000))
            self.assertEqual(db.total_changes, 0)

    def test_unrelated_challenge_requires_explicit_clearance_and_later_success(self):
        self.fixture(challenge=True)
        self.assertEqual(self.summary()["state"], "history_only")
        with self.store.connect() as db:
            self.assertEqual(allowed_unknown_ids(db, "other", "owner", 1000), {"i-old"})
        self.put(
            "UPDATE audit SET details=? WHERE kind='account.outbound_resumed'",
            canonical(dict(account_id="owner", generation=20)),
        )
        self.assertEqual(self.summary()["state"], "legacy_challenge_resume_required")

    def test_challenge_login_alone_insufficient(self):
        self.fixture(challenge=True, cleared=False)
        self.assertEqual(self.summary()["state"], "legacy_challenge_resume_required")
        with self.store.connect() as db:
            self.assertIsNone(allowed_unknown_ids(db, "other", "owner", 1000))

    def test_no_success_after_challenge(self):
        self.fixture(challenge=True, proof=False)
        self.assertEqual(self.summary()["state"], "legacy_later_confirmation_required")

    def test_confirmation_before_recovery_cannot_clear(self):
        self.fixture(challenge=True)
        self.put("UPDATE audit SET at=960 WHERE kind='account.outbound_resumed'")
        self.assertEqual(self.summary()["state"], "legacy_later_confirmation_required")

    def test_unknown_challenge_other_identity_not_proof(self):
        self.fixture(challenge=True)
        self.put("UPDATE accounts SET identity_hash=?", digest(["x", "other"]))
        self.assertEqual(self.summary()["state"], "legacy_challenge_ambiguous")

    def test_wait_for_post_recovery_identity(self):
        self.fixture()
        self.put("UPDATE accounts SET health=json_set(health,'$.last_verified_at',910)")
        self.assertEqual(self.summary()["state"], "legacy_identity_required")

    def test_original_root_excluded_with_different_target(self):
        self.fixture(root="101")
        with self.store.connect() as db:
            self.assertFalse(r.released_history(db, "other", "owner", "i-old", 1000))

    def test_expiry_without_recovery_audit_is_not_evidence(self):
        self.fixture(cleared=False)
        self.assertEqual(self.summary()["state"], "legacy_lease_audit_required")

    def test_expiry_after_submit_remains_blocked(self):
        self.fixture()
        self.put(
            "UPDATE items SET result=json_set(result,'$.submission_started',json('true')) WHERE id='i-old'"
        )
        self.assertEqual(self.summary()["state"], "legacy_lease_ambiguous")

    def test_new_block_wins_over_earlier_clear(self):
        self.fixture(challenge=True)
        self.put(
            "INSERT INTO account_blocks VALUES('owner','active','x_challenge',990,NULL,22,'{}',NULL,0,NULL,990)"
        )
        self.assertEqual(self.summary()["state"], "legacy_account_unavailable")

    def test_challenge_with_new_warning(self):
        self.fixture(challenge=True)
        self.put(
            "UPDATE items SET result=json_set(result,'$.risk_warning',json('true')) WHERE id='i-old'"
        )
        self.assertEqual(self.summary()["state"], "legacy_challenge_ambiguous")

    def test_ordinary_history_uses_full_settlement_check(self):
        self.seed("old", legacy=True)
        self.assertEqual(
            self.summary(),
            dict(state="history_only", account_id="owner", reason="XReceiptParentNotVerified"),
        )
        self.put("UPDATE attempts SET finished_at=NULL WHERE item_id='i-old'")
        self.assertEqual(self.summary()["state"], "history_not_settled")

    def test_meta_claim_checked_in_preview(self):
        self.seed("old", platform="facebook", legacy=True)
        self.assertEqual(self.summary()["state"], "history_only")
        self.put("UPDATE meta_browser_claims SET submission_started=0")
        self.assertEqual(self.summary()["state"], "history_meta_claim_missing")
