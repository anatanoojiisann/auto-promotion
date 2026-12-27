"""Explicitly retime a single, unfrozen local AuraX Meta draft. Never start it."""

import json
from datetime import datetime, timezone

from .aurax_hours import next_publish_at
from .models import Policy, canonical, digest, epoch
from .store import Store

# The desktop queue schema requires a finite deadline. The existing task
# completion condition (no remaining items) ends a rolling batch.
END = "2099-12-31T00:00:00+00:00"
RANGE = (1200, 4200)


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def default_for(task, values):
    """Only unscheduled local single-account comments and X replies on new drafts."""
    p = task["policy"]
    a = task["account_snapshot"]
    return (
        task["mode"] == "live"
        and task["state"] == "draft"
        and not task["manifest_hash"]
        and not task.get("campaign_id")
        and not task["items"]
        and not task.get("approvals")
        and len(a) == 1
        and a[0]["platform"] in ("facebook", "instagram", "x")
        and p.get("project_id") in {"aurax", "nscandy"}
        and p.get("promotion_track") in ("high_relevance", "realtime")
        and p.get("execution_channel") == "local"
        and p.get("execution_method") == "browser"
        and p.get("dispatch_policy") == "desktop_window_v1"
        and not p.get("max_joins")
        and not p.get("outbound_after_task_ids")
        and not any(p.get(f"local_{k}_window_override_until") for k in ("facebook", "ig", "x"))
        and bool(values)
        and all(
            not v.scheduled_at
            and v.action == ("reply" if a[0]["platform"] == "x" else "comment")
            and v.account_id == a[0]["id"]
            and v.execution_mode == "automatic"
            and not v.opportunity_id
            and not v.media
            and not v.target_owned
            for v in values
        )
    )


def rolling_policy(old, now):
    if old.get("project_id") not in {"aurax", "nscandy"}:
        raise ValueError("UnsupportedRollingProject")
    # Default rolling changes pacing only. Never discard a supplied absolute window.
    due = next_publish_at(max(now, epoch(old["starts_at"])), old, quiet_only=True)
    if due >= epoch(old["ends_at"]):
        raise ValueError("RollingWindowClosed")
    policy = {
        **old,
        "starts_at": stamp(due),
        "ends_at": old["ends_at"],
        "pacing_scope": "account",
        "ordering_mode": "strict",
        "interaction_interval_seconds": list(RANGE),
        f"local_{old['project_id']}_rolling": True,
        "execution_channel_source": "本机指定草稿逐条发送，按账号随机间隔 20–70 分钟，两岸任一静默即等待。",
    }
    Policy.model_validate(policy)
    return policy


def retime(engine, task_id, expected_policy_hash, expected_items):
    from .core import Conflict, validate_desktop_reply_style

    with engine.store.connect(write=True) as db:
        t = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if (
            not t
            or t["state"] != "draft"
            or t["phase"] == "starting"
            or t["manifest_hash"]
            or t["manifest"]
            or t["mode"] != "live"
            or t["campaign_id"]
            or t["policy_hash"] != expected_policy_hash
            or db.execute("SELECT 1 FROM approvals WHERE task_id=?", (task_id,)).fetchone()
            or db.execute(
                "SELECT 1 FROM content_queue_batches WHERE task_id=?", (task_id,)
            ).fetchone()
            or db.execute("SELECT 1 FROM attempts WHERE task_id=?", (task_id,)).fetchone()
            or db.execute("SELECT 1 FROM execution_jobs WHERE task_id=?", (task_id,)).fetchone()
        ):
            raise Conflict("RollingRequiresUnstartedStandaloneDraft")
        old = engine._integrity(db, t, "discovery_join")
        accounts = json.loads(t["account_snapshot"])
        if (
            len(accounts) != 1
            or accounts[0]["platform"] not in {"facebook", "instagram"}
            or old.get("project_id") != "aurax"
            or old.get("promotion_track") != "high_relevance"
            or old.get("execution_method") != "browser"
            or old.get("execution_channel") != "local"
            or old.get("dispatch_policy") != "desktop_window_v1"
            or old.get("outbound_after_task_ids")
            or old.get("max_joins")
            or old.get("local_aurax_rolling")
            or any(old.get(f"local_{p}_window_override_until") for p in ("ig", "facebook", "x"))
        ):
            raise Conflict("RollingRequiresLocalAuraXMeta")
        acct = accounts[0]
        rows = db.execute(
            "SELECT * FROM items WHERE task_id=? ORDER BY position", (task_id,)
        ).fetchall()
        if not rows or {r["id"]: r["payload_hash"] for r in rows} != expected_items:
            raise Conflict("RollingDraftChanged")
        now = engine.clock()
        # Explicit retime is a different operation: it replaces the old timing on
        # an eligible, unfrozen Meta draft only after matching both hashes.
        policy = rolling_policy(dict(old, starts_at=stamp(now), ends_at=END), now)
        due = epoch(policy["starts_at"])
        validate_desktop_reply_style(db, t)
        for r in rows:
            p = json.loads(r["payload"])
            if (
                r["status"] != "not_attempted"
                or r["attempt_id"]
                or r["external_reference"]
                or r["claimed_at"]
                or r["account_id"] != acct["id"]
                or p["account_id"] != acct["id"]
                or p["platform"] != acct["platform"]
                or digest(p) != r["payload_hash"]
                or p.get("action") != "comment"
                or p.get("execution_mode") != "automatic"
                or p.get("opportunity_id")
                or p.get("media")
                or p.get("target_owned")
            ):
                raise Conflict("RollingRequiresUntouchedMetaComments")
            # This is an eligibility boundary shared by every item, not a time slot.
            # The actual not-before time is drawn once per attempt and persisted
            # on the account. Never rewrite any frozen item or intent binding.
            p["scheduled_at"] = stamp(due)
            db.execute(
                "UPDATE items SET payload=?,payload_hash=?,due_at=? WHERE id=?",
                (canonical(p), digest(p), due, r["id"]),
            )
        new_hash = digest({"accounts": accounts, "policy": policy})
        db.execute(
            "UPDATE tasks SET policy=?,policy_hash=?,updated_at=? WHERE id=?",
            (canonical(policy), new_hash, now, task_id),
        )
        Store.audit(
            db,
            "task.rolling_draft_prepared",
            {
                "original_policy_hash": expected_policy_hash,
                "previous_due": {r["id"]: r["due_at"] for r in rows},
                "policy_hash": new_hash,
                "interval_seconds": RANGE,
                "quiet_hours": True,
            },
            task_id,
            now,
        )
    return {
        "task_id": task_id,
        "policy_hash": new_hash,
        "count": len(rows),
        "eligible_at": stamp(due),
        "started": False,
    }


def guard_time(db, item_id, now):
    """Move the same sampled gap to the final submission guard. Never redraw on a poll."""
    from .core import Conflict

    r = db.execute(
        "SELECT i.claimed_at,i.account_id,t.id,t.next_at,t.policy FROM items i "
        "JOIN tasks t ON t.id=i.task_id WHERE i.id=?",
        (item_id,),
    ).fetchone()
    from .aurax_hours import rolling

    if r and rolling(policy := json.loads(r["policy"])):
        if not epoch(policy["starts_at"]) <= now < epoch(policy["ends_at"]):
            raise Conflict("RollingWindowClosed")
        if next_publish_at(now, policy) != now:
            raise Conflict("aurax_publish_window_closed")
        gap = r["next_at"] - r["claimed_at"]
        if not RANGE[0] <= gap <= RANGE[1]:
            raise Conflict("RollingIntervalMismatch")
        eligible = next_publish_at(now + gap, policy)
        db.execute(
            "UPDATE accounts SET next_at=max(next_at,?) WHERE id=?",
            (eligible, r["account_id"]),
        )
        db.execute("UPDATE tasks SET next_at=? WHERE id=?", (eligible, r["id"]))
