"""Read closed phone history and preserve earlier task-scoped acknowledgments."""

import json

from .models import canonical, digest, epoch
from .store import Store


def _key(task_id, account_id):
    return f"meta_phone_unknown_ack:{task_id}:{account_id}"


def closed_phone_history(db, account, item_id, now):
    """Identify the conversation touched by a closed legacy phone attempt."""
    from .meta_browser import META, event_key

    platform = account["platform"]
    if platform not in META or account["mode"] != "live" or not account["identity_hash"]:
        return None
    old = db.execute(
        "SELECT i.*,t.state task_state,t.policy task_policy,t.created_at task_created "
        "FROM items i JOIN tasks t ON t.id=i.task_id WHERE i.id=?",
        (item_id,),
    ).fetchone()
    if (
        not old
        or old["account_id"] != account["id"]
        or old["status"] != "unknown"
        or not old["attempt_id"]
        or old["external_reference"]
        or old["task_state"] not in {"completed", "cancelled", "paused"}
    ):
        return None
    try:
        policy = json.loads(old["task_policy"])
        payload = json.loads(old["payload"])
        if (
            policy.get("execution_method") != "phone"
            or policy.get("dispatch_policy") != "phone_queue_v1"
            or payload.get("action") not in {"comment", "reply"}
            or digest(payload) != old["payload_hash"]
        ):
            return None
        target = event_key(platform, payload["target"], payload)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    attempts = db.execute("SELECT * FROM attempts WHERE item_id=?", (item_id,)).fetchall()
    jobs = db.execute(
        "SELECT * FROM execution_jobs WHERE reference_id=? AND kind='send'", (item_id,)
    ).fetchall()
    if not (
        len(attempts) == len(jobs) == 1
        and attempts[0]["id"] == old["attempt_id"]
        and attempts[0]["account_id"] == jobs[0]["account_id"] == account["id"]
        and attempts[0]["task_id"] == jobs[0]["task_id"] == old["task_id"]
        and attempts[0]["outcome"] == "unknown"
        and attempts[0]["finished_at"] is not None
        and jobs[0]["pool"] == platform + ".phone"
        and jobs[0]["state"] == "unknown"
        and jobs[0]["owner"] is None
        and (jobs[0]["lease_until"] or 0) <= now
        and not db.execute(
            "SELECT 1 FROM cloud_receipt_outbox WHERE job_id=?", (jobs[0]["id"],)
        ).fetchone()
    ):
        return None
    return {
        "item_id": item_id,
        "task_id": old["task_id"],
        "attempt_id": old["attempt_id"],
        "job_id": jobs[0]["id"],
        "payload_hash": old["payload_hash"],
        "event": target,
    }


def _scope(db, task_id, account_id, old_ids, now, *, creating=False):
    from .meta_browser import event_key

    task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    account = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not task or not account or account["platform"] != "instagram" or account["mode"] != "live":
        raise ValueError("PhoneUnknownAckScopeInvalid")
    policy = json.loads(task["policy"])
    if not (
        task["state"] == "active"
        and task["mode"] == "live"
        and task["phase"] == "ready"
        and task["manifest_hash"]
        and task["manifest"]
        and json.loads(task["account_ids"]) == [account_id]
        and policy.get("execution_method") == "browser"
        and policy.get("dispatch_policy") == "legacy"
        and epoch(policy["ends_at"]) > now
        and account["identity_hash"]
        and db.execute(
            "SELECT 1 FROM meta_browser_accounts WHERE account_id=?", (account_id,)
        ).fetchone()
    ):
        raise ValueError("PhoneUnknownAckScopeInvalid")
    manifest = json.loads(task["manifest"])
    if digest(manifest) != task["manifest_hash"]:
        raise ValueError("PhoneUnknownAckManifestChanged")
    rows = db.execute(
        "SELECT * FROM items WHERE task_id=? ORDER BY position", (task_id,)
    ).fetchall()
    if (
        not rows
        or len(rows) > 50
        or manifest.get("items") != [json.loads(r["payload"]) for r in rows]
    ):
        raise ValueError("PhoneUnknownAckTargetsInvalid")
    targets = []
    for item in rows:
        payload = json.loads(item["payload"])
        if (
            item["account_id"] != account_id
            or digest(payload) != item["payload_hash"]
            or payload.get("action") not in {"comment", "reply"}
            or payload.get("execution_mode") != "automatic"
            or (
                creating
                and (item["status"] != "not_attempted" or item["attempt_id"] or item["claimed_at"])
            )
        ):
            raise ValueError("PhoneUnknownAckTargetsInvalid")
        targets.append(
            {
                "item_id": item["id"],
                "payload_hash": item["payload_hash"],
                "event": event_key("instagram", payload["target"], payload),
            }
        )
    if len({t["event"] for t in targets}) != len(targets):
        raise ValueError("PhoneUnknownAckTargetsInvalid")
    history = []
    for old_id in sorted(old_ids):
        old = closed_phone_history(db, account, old_id, now)
        if (
            not old
            or old["task_id"] == task_id
            or db.execute("SELECT created_at FROM tasks WHERE id=?", (old["task_id"],)).fetchone()[
                0
            ]
            > task["created_at"]
        ):
            raise ValueError("PhoneUnknownAckHistoryInvalid")
        if old["event"] in {t["event"] for t in targets}:
            raise ValueError("PhoneUnknownAckOldTargetForbidden")
        history.append(old)
    return {
        "version": 1,
        "task_id": task_id,
        "account_id": account_id,
        "identity_hash": account["identity_hash"],
        "manifest_hash": task["manifest_hash"],
        "until": epoch(policy["ends_at"]),
        "targets": targets,
        "history": history,
    }


def record_ack(engine, task_id, account_id, old_item_ids, *, source):
    if not isinstance(source, str) or not source.strip() or len(source) > 500:
        raise ValueError("ExplicitPhoneUnknownSkipRequired")
    if (
        not isinstance(old_item_ids, list)
        or not old_item_ids
        or len(old_item_ids) > 20
        or any(not isinstance(i, str) or not i for i in old_item_ids)
        or len(set(old_item_ids)) != len(old_item_ids)
    ):
        raise ValueError("PhoneUnknownAckHistoryInvalid")
    now = engine.clock()
    with engine.store.connect(write=True) as db:
        scope = _scope(db, task_id, account_id, old_item_ids, now, creating=True)
        unresolved = {
            r["id"]
            for r in db.execute(
                "SELECT id FROM items WHERE account_id=? AND status IN ('unknown','executing','scheduled')",
                (account_id,),
            )
        }
        if unresolved != set(old_item_ids):
            raise ValueError("PhoneUnknownAckAdditionalUnsettled")
        key = _key(task_id, account_id)
        previous = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if previous:
            prior = json.loads(previous[0])
            if {k: v for k, v in prior.items() if k not in {"source", "acknowledged_at"}} != scope:
                raise ValueError("PhoneUnknownAckChanged")
            return {
                "task_id": task_id,
                "account_id": account_id,
                "history_count": len(old_item_ids),
                "unchanged": True,
            }
        db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?)",
            (key, canonical({**scope, "source": source.strip(), "acknowledged_at": now})),
        )
        Store.audit(
            db,
            "meta_browser.phone_unknown_acknowledged",
            {
                "account_id": account_id,
                "manifest_hash": scope["manifest_hash"],
                "old_item_ids": sorted(old_item_ids),
                "source": source.strip(),
                "old_outcomes_changed": False,
                "old_targets_retry_allowed": False,
            },
            task_id,
            now,
        )
    return {
        "task_id": task_id,
        "account_id": account_id,
        "history_count": len(old_item_ids),
        "unchanged": False,
    }


def allowed_unknown_ids(db, account, payload, item_id, now):
    """Return only still-valid phone unknowns for this frozen browser item."""
    try:
        item = db.execute(
            "SELECT task_id,account_id,payload_hash FROM items WHERE id=?", (item_id,)
        ).fetchone()
        if (
            not item
            or item["account_id"] != account["id"]
            or digest(payload) != item["payload_hash"]
        ):
            return set()
        saved = db.execute(
            "SELECT value FROM meta WHERE key=?", (_key(item["task_id"], account["id"]),)
        ).fetchone()
        if not saved:
            return set()
        marker = json.loads(saved[0])
        if not isinstance(marker.get("source"), str) or not marker["source"].strip():
            return set()
        ids = [h["item_id"] for h in marker["history"]]
        if (
            not ids
            or any(not isinstance(i, str) or not i for i in ids)
            or len(set(ids)) != len(ids)
        ):
            return set()
        current = _scope(db, item["task_id"], account["id"], ids, now)
        if {k: v for k, v in marker.items() if k not in {"source", "acknowledged_at"}} != current:
            return set()
        return set(ids)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return set()
