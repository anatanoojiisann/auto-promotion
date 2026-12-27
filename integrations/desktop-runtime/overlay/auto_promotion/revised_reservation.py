"""Explicitly transfer one never-submitted reservation to a revised frozen reply."""

import json

from .core import Conflict
from .interaction_intents import event_id, historical_sender, scope_id
from .models import digest
from .store import Store


def transfer(engine, old_item_id, new_item_id, old_manifest_hash, new_manifest_hash, source):
    if not source or not source.strip():
        raise Conflict("RevisedTransferExplicitSourceRequired")
    now = engine.clock()
    with engine.store.connect(write=True) as db:
        old = db.execute("SELECT * FROM items WHERE id=?", (old_item_id,)).fetchone()
        new = db.execute("SELECT * FROM items WHERE id=?", (new_item_id,)).fetchone()
        if not old or not new or old["task_id"] == new["task_id"]:
            raise Conflict("RevisedTransferItemsInvalid")
        tasks = [
            db.execute("SELECT * FROM tasks WHERE id=?", (i["task_id"],)).fetchone()
            for i in (old, new)
        ]
        if any(not t or t["state"] != "paused" for t in tasks):
            raise Conflict("RevisedTransferRequiresPausedTasks")
        if [t["manifest_hash"] for t in tasks] != [old_manifest_hash, new_manifest_hash]:
            raise Conflict("RevisedTransferManifestChanged")
        for task in tasks:
            engine._integrity(db, task, "outbound")
        if any(t["mode"] != "live" for t in tasks):
            raise Conflict("RevisedTransferRequiresLiveTasks")
        if old["account_id"] != new["account_id"]:
            raise Conflict("RevisedTransferAccountMismatch")
        for item in (old, new):
            if (
                item["status"] != "not_attempted"
                or item["attempt_id"]
                or item["claimed_at"]
                or item["external_reference"]
                or json.loads(item["result"]) != {}
                or db.execute("SELECT 1 FROM attempts WHERE item_id=?", (item["id"],)).fetchone()
                or db.execute(
                    "SELECT 1 FROM execution_jobs WHERE reference_id=? AND state='leased' AND lease_until>?",
                    (item["id"], now),
                ).fetchone()
            ):
                raise Conflict("RevisedTransferItemAlreadyAttempted")
        if db.execute(
            "SELECT 1 FROM cloud_receipt_outbox r JOIN execution_jobs j ON j.id=r.job_id WHERE j.task_id IN (?,?)",
            (old["task_id"], new["task_id"]),
        ).fetchone():
            raise Conflict("RevisedTransferReceiptPending")
        old_payload, new_payload = (json.loads(i["payload"]) for i in (old, new))
        if any(digest(p) != i["payload_hash"] for p, i in ((old_payload, old), (new_payload, new))):
            raise Conflict("RevisedTransferPayloadHashMismatch")
        if old_payload.get("text") == new_payload.get("text") or {
            k: v for k, v in old_payload.items() if k != "text"
        } != {k: v for k, v in new_payload.items() if k != "text"}:
            raise Conflict("RevisedTransferOnlyTextMayChange")
        account = db.execute("SELECT * FROM accounts WHERE id=?", (old["account_id"],)).fetchone()
        policies = [json.loads(t["policy"]) for t in tasks]
        scopes = [scope_id(db, p.get("project_id", "default")) for p in policies]
        event = event_id(account["platform"], old_payload) if account else None
        if (
            not event
            or scopes[0] != scopes[1]
            or event != event_id(account["platform"], new_payload)
        ):
            raise Conflict("RevisedTransferTargetMismatch")
        if historical_sender(db, scopes[0], account["platform"], event):
            raise Conflict("RevisedTransferOtherHistoryExists")
        intent = db.execute(
            "SELECT * FROM interaction_intents WHERE project_id=? AND platform=? AND source_event_id=? AND action_kind='reply'",
            (scopes[0], account["platform"], event),
        ).fetchone()
        if not intent or intent["item_id"] != old_item_id or intent["state"] != "reserved":
            raise Conflict("RevisedTransferIntentNotReserved")
        changed = db.execute(
            "UPDATE interaction_intents SET item_id=? WHERE project_id=? AND platform=? AND source_event_id=? AND action_kind='reply' AND item_id=? AND state='reserved'",
            (new_item_id, scopes[0], account["platform"], event, old_item_id),
        ).rowcount
        if changed != 1:
            raise Conflict("RevisedTransferIntentChanged")
        Store.audit(
            db,
            "interaction.revised_reservation_transferred",
            {
                "source": source,
                "old_item_id": old_item_id,
                "old_task_id": old["task_id"],
                "new_item_id": new_item_id,
                "new_task_id": new["task_id"],
                "old_manifest_hash": old_manifest_hash,
                "new_manifest_hash": new_manifest_hash,
                "old_payload_hash": old["payload_hash"],
                "new_payload_hash": new["payload_hash"],
                "source_event_id": event,
                "account_id": old["account_id"],
                "attempts_changed": False,
            },
            new["task_id"],
            now,
        )
    return {
        "old_item_id": old_item_id,
        "new_item_id": new_item_id,
        "source_event_id": event,
        "transferred": True,
    }
