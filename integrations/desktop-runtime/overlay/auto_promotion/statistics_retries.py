"""Durable read-only retry policy, shared by old and newly created statistics slots."""

import json
import math
import sqlite3

from .models import canonical


def claim_round(store, slot, owner, clock):
    """Return None for a lease, otherwise the result of an idle or contested poll."""
    busy = {"processed": [], "complete": False, "reason": "statistics_collection_busy"}
    now = clock()
    active = (
        "SELECT 1 FROM telegram_statistics_rounds WHERE owner IS NOT NULL AND lease_until>? LIMIT 1"
    )
    with store.connect() as db:
        if db.execute(active, (now,)).fetchone():
            return busy
        current = db.execute(
            "SELECT complete FROM telegram_statistics_rounds WHERE slot=?", (slot,)
        ).fetchone()
        if (
            current
            and current[0]
            and not db.execute(
                "SELECT 1 FROM telegram_statistics_rounds WHERE complete=0 AND slot<=? LIMIT 1",
                (slot,),
            ).fetchone()
        ):
            return {"processed": [], "complete": True, "slot": slot, "read_rpc_used_by_account": {}}
        # Freeze the ordered ID snapshot without reserving the SQLite writer.
        if not current:
            items = [
                r[0]
                for r in db.execute(
                    "SELECT i.id FROM items i JOIN accounts a ON a.id=i.account_id JOIN tasks t ON t.id=i.task_id "
                    "WHERE a.platform='telegram' AND a.mode='live' AND t.mode='live' "
                    "AND i.status IN ('confirmed','scheduled','unknown') ORDER BY i.due_at,i.id"
                )
            ]
            snapshot = canonical(items)
    try:
        with store.connect(write=True, wait_for_lock=False) as db:
            now = clock()
            if db.execute(active, (now,)).fetchone():
                return busy
            if (
                not current
                and db.execute(
                    "INSERT INTO telegram_statistics_rounds(slot,items,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(slot) DO NOTHING",
                    (slot, snapshot, now),
                ).rowcount
            ):
                db.execute(
                    "INSERT INTO telegram_statistics_progress(slot,item_id) SELECT ?,value FROM json_each(?)",
                    (slot, snapshot),
                )
            if not db.execute(
                "UPDATE telegram_statistics_rounds SET owner=?,lease_until=?,updated_at=? WHERE slot=?",
                (owner, now + 600, now, slot),
            ).rowcount:
                return busy
    except sqlite3.OperationalError as exc:
        if getattr(exc, "db_phase", None) in ("connection_setup", "write_lock") and store.locked(
            exc
        ):
            return busy
        raise
    return None


def round_pending(store, slot, now):
    # Materialize only after claiming, so a racing collector cannot replay a
    # finished item. No network request or sort runs inside the writer.
    with store.connect() as db:
        return [
            dict(r)
            for r in db.execute(
                "SELECT p.slot,p.item_id,i.account_id,i.status,i.due_at FROM telegram_statistics_progress p "
                "JOIN items i ON i.id=p.item_id WHERE p.complete=0 AND p.retry_at<=? AND p.slot<=? "
                "ORDER BY p.retry_at,p.slot,i.due_at,p.item_id",
                (now, slot),
            )
        ]


def finish_round(store, slot, owner):
    with store.connect() as db:
        finished = db.execute(
            "SELECT r.slot FROM telegram_statistics_rounds r WHERE r.complete=0 AND r.slot<=? "
            "AND NOT EXISTS (SELECT 1 FROM telegram_statistics_progress p "
            "WHERE p.slot=r.slot AND p.complete=0)",
            (slot,),
        ).fetchall()
    with store.connect(write=True) as db:
        if not db.execute(
            "SELECT 1 FROM telegram_statistics_rounds WHERE slot=? AND owner=?", (slot, owner)
        ).fetchone():
            return False
        # Progress rows are created atomically with a slot and only move to
        # complete. Never rewrite the entire history on each background tick.
        db.executemany(
            "UPDATE telegram_statistics_rounds SET complete=1 WHERE slot=? AND complete=0",
            finished,
        )
        done = bool(
            db.execute(
                "SELECT complete FROM telegram_statistics_rounds WHERE slot=?", (slot,)
            ).fetchone()[0]
        )
        if done:
            db.execute(
                "INSERT INTO meta VALUES('statistics_collection_slot',?) ON CONFLICT(key) "
                "DO UPDATE SET value=excluded.value WHERE value<>excluded.value",
                (str(slot),),
            )
        return done


def retry_key(item_id):
    return "statistics_retry:" + item_id


def pending_until(db, item_id):
    row = db.execute("SELECT value FROM meta WHERE key=?", (retry_key(item_id),)).fetchone()
    return json.loads(row[0]).get("until", 0) if row else 0


def settle_read(db, item_id, result, complete, now):
    key = retry_key(item_id)
    if complete:
        db.execute("DELETE FROM meta WHERE key=?", (key,))
        return now
    if result.get("status") == "partial":
        return now + 1
    old = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    previous = json.loads(old[0]) if old else {}
    reason = result.get("reason") or result.get("status") or "read_unavailable"
    count = min(10, previous.get("failures", 0) + 1) if previous.get("reason") == reason else 1
    base = (
        3600
        if reason in {"no_durable_receipt", "feedback_parent_unavailable", "ChannelPrivateError"}
        else 300
    )
    seconds = min(21600, base * 2 ** (count - 1))
    until = now + seconds
    for field in ("read_rpc_budget_resets_at", "account_retry_at"):
        stamp = result.get(field)
        if type(stamp) in {int, float} and math.isfinite(stamp):
            until = max(until, stamp)
    delay = result.get("read_retry_after_seconds") or result.get("retry_after_seconds")
    if type(delay) in {int, float} and math.isfinite(delay) and delay > 0:
        until = max(until, now + delay)
    db.execute(
        "INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, canonical({"until": until, "failures": count, "reason": reason})),
    )
    return until
