"""Persistent, pre-submission diagnostics only. Never alter task text or attempt state."""

import json

from .models import canonical
from .store import Store

PREFIX = "desktop.preflight.hold:"
STREAK = "desktop.preflight.streak:"
LIMIT = 3


def load(db, key):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def put(db, key, data):
    db.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, canonical(data)),
    )


def record(db, item, stage, reason, now):
    key = STREAK + item["id"]
    old = load(db, key) or {}
    count = old["count"] + 1 if (old.get("stage"), old.get("reason")) == (stage, reason) else 1
    entry = dict(
        stage=stage, reason=reason, count=count, observed_at=now, payload_hash=item["payload_hash"]
    )
    put(db, key, entry)
    if count >= LIMIT and stage in ("open_target", "review_context", "prepare_editor"):
        if item["status"] != "not_attempted" or item["attempt_id"]:
            return
        put(db, PREFIX + item["id"], entry)
        Store.audit(
            db, "desktop.preflight_held", {**entry, "item_id": item["id"]}, item["task_id"], now
        )


def held(db, item_id):
    return bool(load(db, PREFIX + item_id))


def clear_after_repair(engine, task_id, item_id, expected_hash, reason):
    """A paused task stays paused. Only the original untouched item is eligible."""
    from .core import Conflict

    if not reason.strip() or len(reason) > 180:
        raise Conflict("RepairNoteRequired")
    with engine.store.connect(write=True) as db:
        item = db.execute(
            "SELECT i.* FROM items i JOIN tasks t ON t.id=i.task_id "
            "WHERE i.task_id=? AND i.id=? AND t.state='paused' AND i.status='not_attempted' "
            "AND i.attempt_id IS NULL AND NOT EXISTS(SELECT 1 FROM attempts WHERE item_id=i.id) "
            "AND NOT EXISTS(SELECT 1 FROM desktop_reservations r WHERE r.item_id=i.id AND r.expires_at>?)",
            (task_id, item_id, engine.clock()),
        ).fetchone()
        rec = load(db, PREFIX + item_id)
        if (
            not item
            or not rec
            or not expected_hash
            or item["payload_hash"] != expected_hash
            or rec["payload_hash"] != expected_hash
        ):
            raise Conflict("PausedUntouchedHeldItemRequired")
        db.execute("DELETE FROM meta WHERE key IN (?,?)", (PREFIX + item_id, STREAK + item_id))
        db.execute("DELETE FROM desktop_preflight_backoff WHERE item_id=?", (item_id,))
        db.execute("DELETE FROM desktop_executor_preflight_errors WHERE item_id=?", (item_id,))
        Store.audit(
            db,
            "desktop.preflight_repaired",
            {"item_id": item_id, "previous": rec, "reason": reason},
            task_id,
            engine.clock(),
        )
    return {"state": "paused", "started": False, "item_id": item_id}
