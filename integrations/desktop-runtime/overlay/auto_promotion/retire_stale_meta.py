"""Explicitly retire one reviewed, never-attempted stale Instagram task."""

import json
import re
from datetime import datetime

from .core import Conflict
from .instagram_reading import matches_read_url
from .store import Store


def retire(engine, task_id, item_id, manifest_hash, payload_hash, read_id, approval):
    if (
        approval != "retire_this_stale_unattempted_task"
        or not all(re.fullmatch(r"[a-f0-9]{64}", x or "") for x in (manifest_hash, payload_hash))
        or not re.fullmatch(r"[a-f0-9]{32}", read_id or "")
    ):
        raise Conflict("ExplicitStaleRetirementRequired")
    now = engine.clock()
    with engine.store.connect(write=True) as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        items = db.execute("SELECT * FROM items WHERE task_id=?", (task_id,)).fetchall()
        pause = db.execute(
            "SELECT details FROM audit WHERE task_id=? AND kind IN ('task.paused','task.cancelled') ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if (
            not task
            or task["state"] != "paused"
            or task["phase"] != "ready"
            or task["manifest_hash"] != manifest_hash
            or len(items) != 1
            or not pause
            or json.loads(pause["details"]).get("reason") != "content_review"
        ):
            raise Conflict("StaleRetirementSnapshotChanged")
        item = items[0]
        p = json.loads(item["payload"])
        policy = json.loads(task["policy"])
        if (
            item["id"] != item_id
            or item["payload_hash"] != payload_hash
            or item["status"] != "not_attempted"
            or item["attempt_id"]
            or item["claimed_at"]
            or item["external_reference"]
            or json.loads(item["result"] or "{}")
            or p.get("platform") != "instagram"
            or p.get("action") != "comment"
            or p.get("execution_mode") != "automatic"
            or policy.get("project_id") != "aurax"
            or len(json.loads(task["account_ids"])) != 1
            or json.loads(task["account_ids"])[0] != item["account_id"]
            or db.execute("SELECT 1 FROM attempts WHERE item_id=?", (item_id,)).fetchone()
            or db.execute(
                "SELECT 1 FROM desktop_reservations WHERE item_id=? AND expires_at>?",
                (item_id, now),
            ).fetchone()
            or db.execute("SELECT 1 FROM quota_reservations WHERE item_id=?", (item_id,)).fetchone()
        ):
            raise Conflict("StaleRetirementRequiresUntouchedItem")
        read = db.execute(
            "SELECT * FROM instagram_read_jobs WHERE id=? AND account_id=? AND state='completed'",
            (read_id, item["account_id"]),
        ).fetchone()
        if not read or not matches_read_url(p["target"], read["url"]):
            raise Conflict("StaleRetirementReadRequired")
        obs = json.loads(read["result"])
        stamp = obs.get("root_time")
        try:
            published = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, AttributeError):
            raise Conflict("StaleRetirementReadRequired")
        if (
            obs.get("read_state") != "observed"
            or obs.get("comment_state") != "empty"
            or obs.get("external_interactions") != 0
            or not 0 <= now - obs.get("observed_at", 0) <= 1800
            or now - published <= 24 * 3600
            or not matches_read_url(p["target"], obs.get("url", ""))
        ):
            raise Conflict("StaleRetirementReadRequired")
        db.execute("UPDATE tasks SET state='cancelled',updated_at=? WHERE id=?", (now, task_id))
        db.execute("UPDATE items SET status='cancelled' WHERE id=?", (item_id,))
        detail = {
            "source": "explicit_user_approval",
            "reason": "stale_unattempted",
            "item_id": item_id,
            "manifest_hash": manifest_hash,
            "payload_hash": payload_hash,
            "read_id": read_id,
            "target": p["target"],
            "preserve_discussion": True,
        }
        Store.audit(db, "task.cancelled", detail, task_id, now)
        Store.audit(db, "task.retired_stale", detail, task_id, now)
    return engine.task(task_id)


def proof(engine, task_id):
    task = engine.task(task_id)
    row = engine.store.one(
        "SELECT details FROM audit WHERE task_id=? AND kind='task.retired_stale' ORDER BY id DESC LIMIT 1",
        (task_id,),
    )
    if not row or task.get("state") != "cancelled" or len(task.get("items") or []) != 1:
        raise Conflict("RetiredStaleProofRequired")
    detail = json.loads(row["details"])
    item = task["items"][0]
    if (
        detail.get("source") != "explicit_user_approval"
        or detail.get("preserve_discussion") is not True
        or item["id"] != detail.get("item_id")
        or item["payload_hash"] != detail.get("payload_hash")
        or task.get("manifest_hash") != detail.get("manifest_hash")
        or item["status"] != "cancelled"
        or item.get("attempt_id")
        or item.get("external_reference")
    ):
        raise Conflict("RetiredStaleProofRequired")
    return detail
