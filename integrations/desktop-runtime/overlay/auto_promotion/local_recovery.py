"""Create an exact, explicitly requested local recovery draft for never-submitted items."""

from datetime import datetime, timezone

from pydantic import Field

from .core import Conflict
from .models import ItemInput, Model, TaskInput, digest, epoch
from .store import Store


class RecoveryInput(Model):
    task_id: str
    item_ids: list[str] = Field(min_length=1, max_length=100)
    starts_at: str
    ends_at: str
    local_ig_window_override_until: str | None = None
    local_x_window_override_until: str | None = None

    @property
    def digest_fields(self):
        return self.model_dump(exclude_none=True)


def prepare_recovery(engine, value):
    if len(set(value.item_ids)) != len(value.item_ids):
        raise Conflict("RecoveryItemsMustBeUnique")
    original = engine.task(value.task_id)
    if original["state"] not in {"completed", "paused", "cancelled"}:
        raise Conflict("RecoveryRequiresClosedSource")
    from .channel_decisions import resolved

    if (
        original["phone_promotion_migrated"]
        or original["policy"].get("execution_method") == "phone"
    ):
        raise Conflict("LocalDesktopRecoveryRequired")
    if any(
        resolved(engine, original["policy"], original["id"], aid) != "local"
        for aid in original["account_ids"]
    ):
        raise Conflict("LocalSourceRecoveryRequired")
    selected = [i for i in original["items"] if i["id"] in value.item_ids]
    if len(selected) != len(value.item_ids):
        raise Conflict("RecoveryItemNotInSource")
    key = "local_recovery:" + digest(value.digest_fields)
    existing = engine.store.one("SELECT value FROM meta WHERE key=?", (key,))
    if existing:
        return engine.task(existing["value"])
    accounts = list(dict.fromkeys(i["account_id"] for i in selected))
    now = engine.clock()
    if epoch(value.starts_at) < now or epoch(value.ends_at) <= epoch(value.starts_at):
        raise Conflict("RecoveryFutureWindowRequired")
    for item in selected:
        if (
            item["status"] not in {"not_attempted", "missed", "cancelled"}
            or item["attempt_id"]
            or item["external_reference"]
        ):
            raise Conflict("RecoveryRequiresNeverSubmittedItems")
        if engine.store.one("SELECT 1 FROM attempts WHERE item_id=?", (item["id"],)):
            raise Conflict("RecoveryAttemptExists")
    policy = {
        **original["policy"],
        "starts_at": value.starts_at,
        "ends_at": value.ends_at,
        "execution_channel": "local",
        "execution_method": "browser",
        "execution_channel_source": "Explicit local recovery draft request",
        "dispatch_policy": "desktop_window_v1",
    }
    policy.pop("local_ig_window_override_until", None)
    policy.pop("local_facebook_window_override_until", None)
    policy.pop("local_x_window_override_until", None)
    if value.local_ig_window_override_until and value.local_x_window_override_until:
        raise Conflict("LocalRecoveryWindowOverrideConflict")
    if value.local_ig_window_override_until:
        if any(i["payload"]["action"] != "comment" for i in selected):
            raise Conflict("LocalInstagramWindowOverrideRequiresCommentItems")
        policy["local_ig_window_override_until"] = value.local_ig_window_override_until
        policy["execution_channel_source"] = (
            "Explicit request to start this local Instagram batch now"
        )
    if value.local_x_window_override_until:
        if len(accounts) != 1 or any(
            i["payload"].get("platform") != "x" or i["payload"].get("action") != "reply"
            for i in selected
        ):
            raise Conflict("LocalXWindowOverrideRequiresOneXReplyAccount")
        policy["local_x_window_override_until"] = value.local_x_window_override_until
        policy["execution_channel_source"] = (
            "Explicit request to send this local X reply in the stated window"
        )
    task = engine.create_task(
        TaskInput(name=original["name"][:130] + " · 恢复草稿", account_ids=accounts, policy=policy)
    )
    try:
        next_at = epoch(value.starts_at)
        values = []
        for item in selected:
            payload = {k: v for k, v in item["payload"].items() if k in ItemInput.model_fields}
            if value.local_ig_window_override_until:
                from .aurax_hours import next_publish_at

                next_at = next_publish_at(next_at, policy, task["name"])
            payload["scheduled_at"] = datetime.fromtimestamp(next_at, timezone.utc).isoformat()
            values.append(ItemInput(**payload))
            account = engine.account(item["account_id"])
            next_at += max(
                policy["min_interval"],
                account["min_interval"],
                (policy.get("interaction_interval_seconds") or [0])[0],
            )
        task = engine.set_items(task["id"], values)
        with engine.store.connect(write=True) as db:
            prior = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if prior:
                winner = prior[0]
            else:
                for old, new in zip(selected, task["items"]):
                    current = db.execute("SELECT * FROM items WHERE id=?", (old["id"],)).fetchone()
                    if (
                        not current
                        or current["status"] != old["status"]
                        or current["attempt_id"]
                        or current["external_reference"]
                        or db.execute(
                            "SELECT 1 FROM attempts WHERE item_id=?", (old["id"],)
                        ).fetchone()
                        or db.execute(
                            "SELECT 1 FROM execution_jobs WHERE reference_id=? AND state='leased' AND lease_until>?",
                            (old["id"], now),
                        ).fetchone()
                    ):
                        raise Conflict("RecoverySourceChanged")
                    from .interaction_intents import event_id, scope_id

                    account = engine.account(old["account_id"])
                    scope = scope_id(db, policy.get("project_id", "default"))
                    event = event_id(account["platform"], old["payload"])
                    intent = (
                        db.execute(
                            "SELECT item_id,state FROM interaction_intents WHERE project_id=? "
                            "AND platform=? AND source_event_id=? AND action_kind='reply'",
                            (scope, account["platform"], event),
                        ).fetchone()
                        if event
                        else None
                    )
                    if intent:
                        if intent["item_id"] != old["id"] or intent["state"] != "reserved":
                            raise Conflict("RecoveryIntentAlreadyOwned")
                        db.execute(
                            "UPDATE interaction_intents SET item_id=? WHERE item_id=? AND state='reserved'",
                            (new["id"], old["id"]),
                        )
                db.execute("INSERT INTO meta VALUES(?,?)", (key, task["id"]))
                Store.audit(
                    db,
                    "task.local_recovery_prepared",
                    {
                        "source_task_id": original["id"],
                        "source_item_ids": value.item_ids,
                        "replacement_item_ids": [i["id"] for i in task["items"]],
                    },
                    task["id"],
                    now,
                )
                winner = task["id"]
        if winner != task["id"]:
            engine.change_state(task["id"], "cancelled", source="recovery_duplicate")
        return engine.task(winner)
    except Exception:
        engine.change_state(task["id"], "cancelled", source="recovery_preparation_failed")
        raise
