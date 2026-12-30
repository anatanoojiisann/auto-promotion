"""Scoped, preview-first publication windows for already started AuraX R73 jobs.

A window can restrict the original permission, never widen it. Only the wake-up
installed by this module can be moved back. Never rewrite an account clock, a
frozen manifest, a prior attempt, a reservation, or another scheduler's wait.
"""

import json
import math
from collections import defaultdict

from .aurax_hours import next_publish_at
from .local_release_control import outbound_blocker
from .models import canonical, digest, epoch
from .store import Store

PREFIX = "aurax.r73.window:"


def _supported(policy):
    from .aurax_rolling import RANGE
    from .r73_receipts import scoped

    return (
        scoped(policy)
        and policy.get("search_round_ticket")
        and policy.get("interaction_interval_seconds") == list(RANGE)
        and policy.get("local_aurax_rolling") is True
        and policy.get("dispatch_policy") == "desktop_window_v1"
        and policy.get("pacing_scope") == "account"
    )


def _window(db, task_id):
    raw = db.execute("SELECT value FROM meta WHERE key=?", (PREFIX + task_id,)).fetchone()
    if raw is None:
        return None
    saved = json.loads(raw[0])
    if not isinstance(saved, dict) or saved.get("version") != 1:
        raise ValueError("R73WindowInvalid")
    return saved


def _binding(task, item, identity):
    return [
        task["id"],
        task["policy_hash"],
        task["manifest_hash"],
        item["account_id"],
        item["id"],
        item["payload_hash"],
        identity,
    ]


def not_before(db, task_id, item_id, earliest):
    """Return the next allowed time after other scheduler checks, or None for a hold."""
    try:
        window = _window(db, task_id)
        if window is None:
            return earliest
        row = db.execute(
            "SELECT t.id,t.state,t.phase,t.policy_hash,t.manifest_hash,t.policy,t.name,"
            "i.id AS item,i.payload_hash,i.account_id,i.due_at,a.identity_hash "
            "FROM tasks t JOIN items i ON i.task_id=t.id JOIN accounts a ON a.id=i.account_id "
            "WHERE t.id=? AND i.id=?",
            (task_id, item_id),
        ).fetchone()
        if not row or row["state"] != "active" or row["phase"] != "ready":
            return None
        policy = json.loads(row["policy"])
        item = dict(id=row["item"], payload_hash=row["payload_hash"], account_id=row["account_id"])
        if not _supported(policy) or window["binding"] != _binding(row, item, row["identity_hash"]):
            return None
        start, end = window["start"], window["end"]
        if not math.isfinite(start) or not math.isfinite(end) or start >= end:
            return None
        at = max(earliest, row["due_at"], epoch(policy["starts_at"]), start)
        at = next_publish_at(at, policy, row["name"])
        return at if at < min(epoch(policy["ends_at"]), end) else None
    except (ValueError, KeyError, OverflowError, AttributeError, TypeError, OSError):
        return None


def blocker(db, task_id, item_id, now):
    at = not_before(db, task_id, item_id, now)
    if at is None:
        return "r73_window_closed"
    if at > now:
        return "r73_window_pending"
    return None


def _read_original(db, engine, tid, now):
    """Return an immutable original plus its current wait, or an explicit exclusion."""
    from .core import Conflict

    task = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    info = {"task_id": tid, "account_id": None, "covered": False}

    def excluded(reason):
        return dict(info, reason=reason)

    if not task or not _supported(json.loads(task["policy"])):
        return excluded("outside_r73_scope")
    owners = json.loads(task["account_ids"])
    if task["mode"] != "live" or task["campaign_id"] or len(owners) != 1:
        return excluded("unsupported_task")
    aid = info["account_id"] = owners[0]
    if task["state"] != "active" or task["phase"] != "ready":
        return excluded("task_not_active_ready")
    items = db.execute("SELECT * FROM items WHERE task_id=?", (tid,)).fetchall()
    if len(items) != 1 or items[0]["account_id"] != aid:
        return excluded("requires_one_original")
    item = items[0]
    iid = info["item_id"] = item["id"]
    if (
        item["status"] != "not_attempted"
        or item["attempt_id"] is not None
        or item["claimed_at"] is not None
        or item["external_reference"]
        or db.execute("SELECT 1 FROM attempts WHERE task_id=? OR item_id=?", (tid, iid)).fetchone()
    ):
        return excluded("attempted_or_in_flight")
    acc = db.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    payload = json.loads(item["payload"])
    if (
        not acc
        or acc["mode"] != "live"
        or not acc["identity_hash"]
        or acc["platform"] not in ("x", "facebook", "instagram")
        or not json.loads(task["policy"])["aurax_r73_root"].startswith(acc["platform"] + ".com#")
        or payload.get("account_id") != aid
        or payload.get("execution_mode") != "automatic"
        or payload.get("action") != ("reply" if acc["platform"] == "x" else "comment")
    ):
        return excluded("unsupported_account_or_action")
    if (
        acc["disabled"]
        or acc["status"] != "healthy"
        or db.execute(
            "SELECT 1 FROM account_blocks WHERE account_id=? AND state='active' "
            "AND (until_at IS NULL OR until_at>?)",
            (aid, now),
        ).fetchone()
    ):
        return excluded("account_blocked")
    if db.execute(
        "SELECT 1 FROM items WHERE account_id=? AND status='executing'", (aid,)
    ).fetchone():
        return excluded("account_busy")
    if db.execute(
        "SELECT 1 FROM desktop_reservations WHERE item_id=? AND expires_at>?", (iid, now)
    ).fetchone():
        return excluded("desktop_reserved")
    try:
        policy = engine._integrity(db, task, "outbound")
    except Conflict:
        return excluded("original_changed")
    start = db.execute(
        "SELECT details FROM audit WHERE task_id=? AND kind='task.started' ORDER BY id DESC LIMIT 1",
        (tid,),
    ).fetchone()
    auth = json.loads(start[0]) if start else {}
    if (
        auth.get("manifest_hash") != task["manifest_hash"]
        or not task["manifest_hash"]
        or auth.get("policy_hash") != task["policy_hash"]
        or auth.get("actor") != "operator"
        or auth.get("source") != "codex"
    ):
        return excluded("original_start_not_verified")
    job = db.execute(
        "SELECT * FROM execution_jobs WHERE kind='send' AND reference_id=?", (iid,)
    ).fetchone()
    if (
        not job
        or job["state"] != "pending"
        or job["task_id"] != tid
        or job["owner"]
        or job["lease_until"] > now
        or job["version"] != item["payload_hash"]
        or job["account_id"] != aid
        or job["expires_at"] <= now
        or epoch(policy["ends_at"]) <= now
        or next_publish_at(item["due_at"], policy, task["name"]) != item["due_at"]
    ):
        return excluded("job_not_pending_or_expired")
    if db.execute(
        "SELECT 1 FROM meta WHERE key=?", ("desktop.preflight.hold:" + iid,)
    ).fetchone() or json.loads(job["result"]).get("control_wait", {}).get("waiting_for") in (
        "configuration_change",
        "deadline",
    ):
        return excluded("unresolved_control_hold")
    check = db.execute(
        "SELECT retry_at FROM desktop_preflight_backoff WHERE item_id=?", (iid,)
    ).fetchone()
    binding = _binding(task, item, acc["identity_hash"])
    old = _window(db, tid)
    if old and old["binding"] != binding:
        return excluded("window_binding_changed")
    # If anything else moved or rewrote this wake, retain the new external floor.
    floor = job["available_at"]
    if (
        old
        and old["written_at"] == job["updated_at"]
        and old["wake"] == floor
        and old["job"] == job["id"]
        and old["job_result"] == digest(job["result"])
    ):
        floor = old["base_wake"]
    earliest = max(
        item["due_at"],
        epoch(policy["starts_at"]),
        floor,
        acc["next_at"],
        acc["cooldown_until"],
        check[0] if check else 0,
    )
    until = min(job["expires_at"], epoch(policy["ends_at"]))
    old_open = next_publish_at(max(now, earliest, job["available_at"]), policy, task["name"])
    old_open = not_before(db, tid, iid, old_open)
    info.update(
        covered=True,
        previous_at=old_open if old_open and old_open < until else None,
        account_next_at=acc["next_at"],
        previous_wake=job["available_at"],
    )
    return dict(
        info,
        _job=dict(job),
        _policy=policy,
        _account=dict(acc),
        _task=dict(task),
        _payload=payload,
        _binding=binding,
        _floor=floor,
        _earliest=earliest,
        _until=until,
        _old=old,
        _due=item["due_at"],
    )


def _opportunity(row, at, end, activity, delivery):
    """Forecast a slot only. Dispatch still checks the live account, quota and channel."""
    limits = row["_limits"]
    if delivery.blocker(limits, row["_due"], "live")[0]:
        return None, "delivery_limit"
    while at < end:
        at = next_publish_at(at, row["_policy"], row["_task"]["name"])
        if at >= end:
            return None, "quiet_until_deadline"
        reason, next_at = activity.blocker(limits, at, "live", future=False)
        if not reason:
            return at, None
        if next_at <= at or next_at >= end:
            return None, reason
        at = next_at
    return None, "no_time_before_deadline"


def _project(db, rows, now, start, end):
    from . import quotas

    summary = defaultdict(
        lambda: dict(requested=0, covered=0, capacity_upper_bound=0, previous_at=None, next_at=None)
    )
    for r in rows:
        if r["account_id"]:
            summary[r["account_id"]]["requested"] += 1
    valid = [r for r in rows if r["covered"]]
    if not valid:
        return dict(summary)
    for r in valid:
        r["_limits"] = quotas.scopes(db, r["_account"], r["_task"], r["_payload"])
    activity = quotas.Calendar(quotas.events(db, "live"))
    delivery = quotas.Calendar(quotas.events(db, "live", delivery=True))
    free = defaultdict(float)
    # The queued jobs retain their own earliest wake times. Later estimates use
    # the minimum gap only. Real claim draws and persists its own interval once.
    for r in valid:
        at = max(now, start, r["_earliest"])
        until = min(r["_until"], end)
        due = next_publish_at(at, r["_policy"], r["_task"]["name"])
        # Never expire a frozen job on behalf of a temporary user window.
        r["wake"] = due if due < until else r["_job"]["expires_at"]
        r["cutoff"] = until
    # Match JobQueue.claim's per-account tie breaker for single-item tasks.
    for r in sorted(valid, key=lambda v: (v["wake"], v["_job"]["id"])):
        aid = r["account_id"]
        summary[aid]["covered"] += 1
        r["forecast_order"] = summary[aid]["covered"]
        old = r["previous_at"]
        if old is not None:
            summary[aid]["previous_at"] = min(old, summary[aid]["previous_at"] or old)
        at = max(now, start, r["_earliest"])
        when, why = _opportunity(r, max(at, free[aid]), r["cutoff"], activity, delivery)
        r.update(estimated_at=when, reason=why)
        if when is not None:
            info = summary[aid]
            info["capacity_upper_bound"] += 1
            info["next_at"] = min(when, info["next_at"] or when)
            policy = r["_policy"]
            gap = max(
                policy["interaction_interval_seconds"][0],
                policy["min_interval"],
                r["_account"]["min_interval"],
            )
            free[aid] = when + gap
            activity.add(quotas.event(r["_account"], r["_task"], r["_payload"], when))
            delivery.add(quotas.event(r["_account"], r["_task"], r["_payload"], r["_due"]))
    return dict(summary)


def _fingerprint(row):
    # Do not bind the clock's changing seconds; bind original identities,
    # outstanding protections, prior window revision and the coverage decision.
    if not row["covered"]:
        return row
    return [
        row["_binding"],
        row["_job"],
        row["_old"],
        row["_earliest"],
        row["_until"],
        row["account_next_at"],
        row["_account"]["cooldown_until"],
        row["_limits"],
        row["forecast_order"],
        row["reason"],
    ]


def retime(
    engine, task_ids: list[str], starts_at: str, ends_at: str, *, apply_digest: str | None = None
) -> dict:
    """Only a matching digest may change the selected active R73 jobs. Never start a task."""
    if (
        not isinstance(task_ids, list)
        or not 1 <= len(task_ids) <= 64
        or not all(isinstance(k, str) and k.strip() for k in task_ids)
        or len(set(task_ids)) != len(task_ids)
    ):
        raise ValueError("R73ExpectedDistinctTaskIDs")
    start, end = epoch(starts_at), epoch(ends_at)
    write = apply_digest is not None
    with engine.store.connect(write=write) as db:
        if not write:
            db.execute("BEGIN")
        now = engine.clock()
        if not start < end or now >= end:
            raise ValueError("R73WindowElapsedOrInvalid")
        stop = db.execute("SELECT value FROM meta WHERE key='global_stop'").fetchone()
        blocked = outbound_blocker(db) or (
            "global_stop"
            if not stop or stop[0] != "0"
            else "live_writes_disabled"
            if not engine.live_enabled
            else None
        )
        rows = [_read_original(db, engine, tid, now) for tid in sorted(task_ids)]
        if blocked:
            for row in rows:
                if row["covered"]:
                    row.update(covered=False, reason=blocked)
        summary = _project(db, rows, now, start, end)
        stamp = digest(["aurax.r73.window.v1", start, end, [_fingerprint(r) for r in rows]])
        changed = [r for r in rows if r["covered"]]
        if write:
            if apply_digest != stamp or not changed or blocked:
                raise ValueError("R73PreviewChangedOrEmpty")
            for row in changed:
                job = row["_job"]
                tid = row["task_id"]
                window = dict(
                    version=1,
                    start=start,
                    end=end,
                    binding=row["_binding"],
                    revision=(row["_old"] or {}).get("revision", 0) + 1,
                    base_wake=row["_floor"],
                    wake=row["wake"],
                    written_at=now,
                    job=job["id"],
                    job_result=digest(job["result"]),
                    preview=stamp,
                )
                db.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (PREFIX + tid, canonical(window)),
                )
                count = db.execute(
                    "UPDATE execution_jobs SET available_at=?,updated_at=? WHERE id=? AND task_id=? "
                    "AND state='pending' AND owner IS NULL AND version=? AND available_at=?",
                    (row["wake"], now, job["id"], tid, job["version"], job["available_at"]),
                ).rowcount
                wake = db.execute(
                    "SELECT available_at FROM execution_jobs WHERE id=?", (job["id"],)
                ).fetchone()
                if count != 1 or not wake or wake[0] != row["wake"] or _window(db, tid) != window:
                    raise ValueError("R73RetimeReadbackMismatch")
                Store.audit(
                    db,
                    "task.r73_window_changed",
                    dict(
                        preview=stamp,
                        revision=window["revision"],
                        start=start,
                        end=end,
                        old_wake=job["available_at"],
                        wake=row["wake"],
                    ),
                    tid,
                    now,
                )
                row["revision"] = window["revision"]
        return dict(
            state="applied" if write else "preview",
            digest=stamp,
            now=now,
            starts_at=start,
            ends_at_exclusive=end,
            accounts=summary,
            affected=len(changed),
            changed=len(changed) if write else 0,
            started=False,
            timing_estimates_only=True,
            rows=[{k: v for k, v in r.items() if not k.startswith("_")} for r in rows],
        )
