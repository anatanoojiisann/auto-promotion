"""Exact public event identifiers and immutable sidecar links for frozen items."""

import json
import re
from urllib.parse import urlsplit

from .store import Store


def x_post_id(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() not in {
        "x.com",
        "www.x.com",
        "twitter.com",
        "www.twitter.com",
    }:
        return None
    match = re.fullmatch(r"/(?:[A-Za-z0-9_]{1,15}/status|i/web/status)/([0-9]{1,25})/?", url.path)
    return match[1] if match else None


def _history_entry(row):
    blocking = bool(row["attempt_id"]) or row["status"] in {
        "confirmed",
        "executing",
        "unknown",
        "scheduled",
    }
    return {
        "item_id": row["id"],
        "task_id": row["task_id"],
        "account_id": row["account_id"],
        "status": row["status"],
        "task_state": row["task_state"],
        "blocks_new_interaction": blocking,
    }


_HISTORY_QUERY = (
    "SELECT i.id,i.task_id,i.account_id,i.status,i.payload,i.attempt_id,t.state AS task_state "
    "FROM items i JOIN tasks t ON t.id=i.task_id"
)


def historical(db, post_id):
    rows = db.execute(_HISTORY_QUERY + " WHERE i.payload LIKE ?", ("%" + post_id + "%",))
    return [
        _history_entry(row)
        for row in rows
        if x_post_id(json.loads(row["payload"]).get("target")) == post_id
    ]


def historical_many(db, post_ids):
    """Match exact X targets in one pass, including items without sidecar links."""
    found = {post_id: [] for post_id in post_ids}
    if found:
        for row in db.execute(_HISTORY_QUERY):
            post_id = x_post_id(json.loads(row["payload"]).get("target"))
            if post_id in found:
                found[post_id].append(_history_entry(row))
    return found


def link_items(db, task_id, now):
    rows = db.execute(
        "SELECT i.*,a.platform,t.policy FROM items i JOIN accounts a ON a.id=i.account_id "
        "JOIN tasks t ON t.id=i.task_id WHERE i.task_id=?",
        (task_id,),
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        identifier = (
            x_post_id(payload.get("target"))
            if row["platform"] == "x"
            else payload.get("content_key", "")
        )
        if not identifier:
            continue
        db.execute(
            "INSERT INTO promotion_item_links(item_id,project_id,platform,event_id,parent_id,updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET project_id=excluded.project_id,"
            "platform=excluded.platform,event_id=excluded.event_id,parent_id=excluded.parent_id,updated_at=excluded.updated_at",
            (
                row["id"],
                json.loads(row["policy"]).get("project_id", "default"),
                row["platform"],
                identifier,
                str(payload.get("reply_to") or ""),
                now,
            ),
        )


def backfill(engine):
    with engine.store.connect(write=True) as db:
        tasks = db.execute("SELECT id FROM tasks").fetchall()
        for task in tasks:
            link_items(db, task["id"], engine.clock())
        Store.audit(db, "promotion.links_backfilled", {"tasks": len(tasks)}, now=engine.clock())
    return {"tasks": len(tasks), "payloads_changed": False}
