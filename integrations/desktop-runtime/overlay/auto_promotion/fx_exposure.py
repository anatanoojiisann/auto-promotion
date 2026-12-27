"""Verified public reply counts only. No posting, receipt resolution or feedback writes."""

import json
import uuid
from datetime import datetime, timedelta

from .fx_public import BACKOFF, SWITCH, Unavailable, card, fetch, setting, visible_body
from .promotion_board import PLAN, TZ
from .x_public_receipt import _owner, _status_url

HOUR = 3600
DAY = 24 * HOUR
GRACE = 15 * 60


def configure(engine, enabled, planning_date):
    from .local_release_control import outbound_blocker

    now = datetime.fromtimestamp(engine.clock(), TZ)
    start = datetime.strptime(planning_date, "%Y-%m-%d").replace(tzinfo=TZ, hour=23)
    if enabled and not now - timedelta(days=2) <= start <= now:
        raise Unavailable("FxInvalidPlanningDate")
    with engine.store.connect(write=True) as db:
        if outbound_blocker(db):
            raise Unavailable("LocalReleaseTransition")
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (SWITCH, str(int(start.timestamp())) if enabled else "0"),
        )
    return dict(
        enabled=enabled,
        since=start.isoformat() if enabled else None,
        blocked_until=setting(engine.store, BACKOFF),
        external_interactions=0,
    )


def selected(row, since):
    return bool(
        since
        and row["platform"] == "x"
        and row["account_id"] in PLAN
        and row["payload"].get("action") == "reply"
        and row.get("project") in ("aurax", "nscandy")
        and row["published_at"]
        and row["published_at"] >= since
    )


def checkpoint(age):
    if age < HOUR or age >= 2 * DAY:
        return None
    if age < DAY:
        return "1h" if age <= HOUR + GRACE else "late_1h"
    return "24h" if age <= DAY + GRACE else "late_24h"


def sample_one(engagement, rows):
    """At most one public pair per reporting cycle. Claim before I/O, release even on error."""
    engine, store = engagement.engine, engagement.store
    now = engine.clock()
    if not rows or setting(store, BACKOFF) > now:
        return []
    recent = {}
    for s in store.rows(
        "SELECT item_id,external_reference,observed_at,source FROM engagement_snapshots "
        "WHERE item_id IN (SELECT value FROM json_each(?)) AND source GLOB 'fx*'",
        (json.dumps([r["item_id"] for r in rows if r["published_at"] >= now - 2 * DAY]),),
    ):
        recent.setdefault((s["item_id"], s["external_reference"]), []).append(s)

    def urgency(row):
        age = now - row["published_at"]
        return (checkpoint(age) not in ("1h", "24h"), row["published_at"])

    for row in sorted(rows, key=urgency):
        start = row["published_at"]
        tag = checkpoint(now - start)
        if not tag:
            continue
        due = start + (DAY if now >= start + DAY else HOUR)
        item = row["item_id"]
        # Each checkpoint has a separate window. Never substitute an old sample for a missed one.
        sql = (
            "SELECT 1 FROM engagement_snapshots WHERE item_id=? AND external_reference=? "
            "AND observed_at>=? AND source GLOB 'fxembed_*' LIMIT 1"
        )
        args = (item, row["external_reference"], due)
        samples = [s for s in recent.get(args[:2], []) if s["observed_at"] >= due]
        if any(s["source"].startswith("fxembed_") for s in samples) or len(samples) >= 2:
            continue
        owner = uuid.uuid4().hex
        with store.connect(write=True) as db:
            if db.execute(sql, args).fetchone():
                continue
            db.execute("INSERT OR IGNORE INTO engagement_polls(item_id) VALUES(?)", (item,))
            if not db.execute(
                "UPDATE engagement_polls SET lease_owner=?,lease_until=? WHERE item_id=? AND lease_until<=? "
                "AND (checked_at<? OR next_at<=? OR ?=0)",
                (owner, now + 120, item, now, due, now, len(samples)),
            ).rowcount:
                continue
        next_at = now + 600
        try:
            try:
                result = collect(engine, row)
            except Unavailable as exc:
                if exc.safe_code in ("LocalReleaseTransition", "FxDisabled", "FxBackoff"):
                    return []
                # No fallback through another client on denial. Keep diagnostic and a bounded retry.
                next_at = now + max(600, exc.retry)
                result = dict(reason=exc.safe_code, engagement_source="fxerror")
            saved = engagement.save(row, result)
            if saved["status"] != "unavailable" or samples:
                next_at = start + (DAY if due < start + DAY else 2 * DAY)
            return [saved]
        finally:
            with store.connect(write=True) as db:
                db.execute(
                    "UPDATE engagement_polls SET checked_at=?,next_at=?,lease_owner=NULL,lease_until=0 "
                    "WHERE item_id=? AND lease_owner=?",
                    (now, next_at, item, owner),
                )
    return []


def subject(engine, row):
    parent = _status_url(row["payload"].get("target"))
    reply = _status_url(row["external_reference"])
    account = engine.account(row["account_id"])
    owner = _owner(account.get("owned_target_url"))
    if (
        not parent
        or not reply
        or not owner
        or parent[1] == reply[1]
        or not row["payload"].get("text")
        or row["payload"].get("media")
        or reply[0].lower() != owner.lower()
        or (row["payload"].get("source_author_id") or "").lstrip("@").lower() != parent[0].lower()
        or account.get("platform") != "x"
        or account.get("mode") != "live"
        or account.get("disabled")
        or account.get("outbound_block")
        or account.get("status") != "healthy"
        or (account.get("cooldown_until") or 0) > engine.clock()
    ):
        raise Unavailable("FxReplyScopeUnavailable")
    raw = fetch(engine, "status", reply[1]).get("status")
    child = card(raw)
    if (
        not child
        or child["id"] != reply[1]
        or child["author_id"].lower() != owner.lower()
        or child["visible_parent_id"] != parent[1]
        or child["source_event_at"] > engine.clock() + 2
        or abs(child["source_event_at"] - row["published_at"]) > 1
        or visible_body(raw, parent[0]) != row["payload"]["text"]
    ):
        raise Unavailable("FxReplyNotVerified")
    return child, parent


def check_reply(engine, item_id):
    """Read-only corroboration of one original attempt, never change its status."""
    row = engine.store.one(
        "SELECT i.id,i.status,i.account_id,i.payload,i.external_reference,i.claimed_at,i.result,"
        "p.published_at FROM items i JOIN tasks t ON t.id=i.task_id "
        "LEFT JOIN publication_evidence p ON p.item_id=i.id "
        "WHERE i.id=? AND i.status IN ('confirmed','unknown') AND i.attempt_id IS NOT NULL "
        "AND i.external_reference IS NOT NULL AND t.mode='live' "
        "AND json_extract(t.policy,'$.project_id') IN ('aurax','nscandy')",
        (item_id,),
    )
    if not row or row["account_id"] not in PLAN:
        raise Unavailable("FxNoReplyReference")
    row["payload"] = json.loads(row["payload"])
    result = json.loads(row["result"] or "{}")
    ref = _status_url(row["external_reference"])
    if (
        not ref
        or row["payload"].get("action") != "reply"
        or result.get("x_reply_parent_conflict")
        or not row["claimed_at"]
        or (row["status"] == "unknown" and result.get("submission_started") is not True)
    ):
        raise Unavailable("FxNoReplyReference")
    # For an unknown, require the exact public reference, ID time and original submission window.
    if not row["published_at"]:
        row["published_at"] = ((int(ref[1]) >> 22) + 1288834974657) / 1000
    if not -120 <= row["published_at"] - row["claimed_at"] <= 600:
        raise Unavailable("FxReplyTimeUnverified")
    child, parent = subject(engine, row)
    return dict(
        item_id=item_id,
        status=row["status"],
        reply_id=child["id"],
        parent_id=parent[1],
        published_at=child["source_event_at"],
        evidence_matches=True,
        views=child["views"],
        observed_at=engine.clock(),
        receipt_changed=False,
        external_interactions=0,
    )


def collect(engine, row):
    child, parent = subject(engine, row)
    observed = engine.clock()
    tag = checkpoint(observed - row["published_at"])
    if not tag:
        raise Unavailable("FxOutsideCheckpoint")
    # Keep target counts separate from our metrics, even when the target is itself a reply.
    context = {"target_id": parent[1], "target_views": None, "target_replies": None}
    try:
        original = card(fetch(engine, "status", parent[1]).get("status"))
        if (
            original
            and original["id"] == parent[1]
            and original["author_id"].lower() == parent[0].lower()
        ):
            context.update(
                target_views=original["views"],
                target_replies=original["replies"],
                target_observed_at=engine.clock(),
            )
        else:
            context["target_error"] = "FxTargetNotVerified"
    except Unavailable as exc:
        context["target_error"] = exc.safe_code
    return dict(
        verified=True,
        engagement_subject_verified=True,
        external_reference=row["external_reference"],
        engagement_source="fxembed_" + tag,
        engagement_observed_at=observed,
        engagement_metrics=child,
        fx_context=context,
        reason="FxViewsMissing" if child["views"] is None else None,
    )
