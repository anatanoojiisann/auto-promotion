"""Move an unattempted X reply reservation to a reviewed different account."""

import json

from .core import Conflict
from .interaction_intents import event_id, historical_sender, scope_id
from .models import digest
from .store import Store


def transfer(engine, old_item_id, new_item_id, old_manifest_hash, new_manifest_hash, source):
    if not isinstance(source, str) or not source.strip():
        raise Conflict("CrossAccountTransferExplicitSourceRequired")
    now = engine.clock()
    with engine.store.connect(write=True) as db:
        old = db.execute("SELECT * FROM items WHERE id=?", (old_item_id,)).fetchone()
        new = db.execute("SELECT * FROM items WHERE id=?", (new_item_id,)).fetchone()
        if not old or not new or old["task_id"] == new["task_id"]:
            raise Conflict("CrossAccountTransferItemsInvalid")
        tasks = [
            db.execute("SELECT * FROM tasks WHERE id=?", (i["task_id"],)).fetchone()
            for i in (old, new)
        ]
        if any(not task or task["state"] != "paused" for task in tasks):
            raise Conflict("CrossAccountTransferRequiresPausedTasks")
        if [task["manifest_hash"] for task in tasks] != [old_manifest_hash, new_manifest_hash]:
            raise Conflict("CrossAccountTransferManifestChanged")
        for task in tasks:
            engine._integrity(db, task, "outbound")
        if any(task["mode"] != "live" for task in tasks):
            raise Conflict("CrossAccountTransferRequiresLiveTasks")
        if old["account_id"] == new["account_id"]:
            raise Conflict("CrossAccountTransferRequiresDifferentAccounts")
        accounts = [
            db.execute("SELECT * FROM accounts WHERE id=?", (i["account_id"],)).fetchone()
            for i in (old, new)
        ]
        if any(not a or a["platform"] != "x" or a["mode"] != "live" for a in accounts):
            raise Conflict("CrossAccountTransferRequiresLiveXAccounts")
        for item in (old, new):
            result = json.loads(item["result"])
            # A recorded pre-dispatch health skip is not a submission attempt.
            # Keep the original record intact and accept no other result shapes.
            health_skip = (
                item["id"] == old_item_id
                and isinstance(result, dict)
                and set(result) <= {"skip_reason", "skip_message", "skip_recorded_at"}
                and result.get("skip_reason") in {"account_unhealthy", "account_outbound_blocked"}
                and isinstance(result.get("skip_recorded_at"), (int, float))
            )
            if (
                item["status"] != "not_attempted"
                or item["attempt_id"]
                or item["claimed_at"]
                or item["external_reference"]
                or (result != {} and not health_skip)
                or db.execute("SELECT 1 FROM attempts WHERE item_id=?", (item["id"],)).fetchone()
                or db.execute(
                    "SELECT 1 FROM execution_jobs WHERE reference_id=? AND state='leased' AND lease_until>?",
                    (item["id"], now),
                ).fetchone()
            ):
                raise Conflict("CrossAccountTransferItemAlreadyAttempted")
        if db.execute(
            "SELECT 1 FROM cloud_receipt_outbox r JOIN execution_jobs j ON j.id=r.job_id WHERE j.task_id IN (?,?)",
            (old["task_id"], new["task_id"]),
        ).fetchone():
            raise Conflict("CrossAccountTransferReceiptPending")
        old_payload, new_payload = (json.loads(item["payload"]) for item in (old, new))
        if any(
            digest(p) != item["payload_hash"]
            for p, item in ((old_payload, old), (new_payload, new))
        ):
            raise Conflict("CrossAccountTransferPayloadHashMismatch")
        if any(
            p.get("action") != "reply"
            or p.get("execution_mode") != "automatic"
            or p.get("platform") != "x"
            for p in (old_payload, new_payload)
        ):
            raise Conflict("CrossAccountTransferAutomaticXReplyRequired")
        allowed = {"account_id", "account_label", "scheduled_at", "position"}
        if {k: v for k, v in old_payload.items() if k not in allowed} != {
            k: v for k, v in new_payload.items() if k not in allowed
        }:
            raise Conflict("CrossAccountTransferOnlyAccountAndScheduleMayChange")
        scopes = [
            scope_id(db, json.loads(task["policy"]).get("project_id", "default")) for task in tasks
        ]
        event = event_id("x", old_payload)
        if not event or scopes[0] != scopes[1] or event != event_id("x", new_payload):
            raise Conflict("CrossAccountTransferTargetMismatch")
        if historical_sender(db, scopes[0], "x", event):
            raise Conflict("CrossAccountTransferOtherHistoryExists")
        intent = db.execute(
            "SELECT * FROM interaction_intents WHERE project_id=? AND platform='x' AND source_event_id=? AND action_kind='reply'",
            (scopes[0], event),
        ).fetchone()
        if not intent or intent["item_id"] != old_item_id or intent["state"] != "reserved":
            raise Conflict("CrossAccountTransferIntentNotReserved")
        changed = db.execute(
            "UPDATE interaction_intents SET item_id=? WHERE project_id=? AND platform='x' AND source_event_id=? AND action_kind='reply' AND item_id=? AND state='reserved'",
            (new_item_id, scopes[0], event, old_item_id),
        ).rowcount
        if changed != 1:
            raise Conflict("CrossAccountTransferIntentChanged")
        Store.audit(
            db,
            "interaction.cross_account_reservation_transferred",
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
                "old_account_id": old["account_id"],
                "new_account_id": new["account_id"],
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
