"""On-demand evidence refresh. Never approve a new item or modify a submitted one."""

import json
import re
import uuid

from .instagram_reading import SCHEMA, _reader_job, matches_read_url, read_url
from .meta_browser import desktop_not_before, latest_reply_review
from .models import canonical
from .store import Store


def signature(observation, target, account):
    body = observation.get("body_excerpt", "")
    times = observation.get("visible_times") or []
    if (
        not body
        or len(body) >= 12000
        or observation.get("read_state") != "observed"
        or observation.get("account_id") != account
        or observation.get("external_interactions") != 0
        or observation.get("comment_state") not in ("empty", "visible")
        or not times
        or len(times) >= 30
        or not matches_read_url(target, observation.get("url"))
        or re.search(
            r"pending (?:review|approval)|审核中|審核中|comments (?:are )?(?:limited|off|disabled)",
            body,
            re.I,
        )
    ):
        return None
    # Relative ages change during pacing. Native ISO timestamps and every
    # other line including names, captions, likes and replies must agree.
    lines = [s.strip() for s in body.splitlines() if s.strip()]
    for i, v in enumerate(lines):
        if (
            i > 0
            and re.fullmatch(r"[a-zA-Z0-9._]{1,30}", lines[i - 1])
            and re.fullmatch(r"\d+\s*(?:s|m|h|d|w|sec|min|hr|秒|分|小時|小时|天|週|周)", v, re.I)
        ):
            lines[i] = "<age>"
    return observation["comment_state"], tuple(times), tuple(lines)


def info(store, item):
    r = store.one("SELECT value FROM meta WHERE key=?", ("instagram_refresh:" + item,))
    return json.loads(r["value"]) if r else {}


def reserve_refresh(engine, binding, jobs):
    account = binding["account_id"]
    now = engine.clock()
    for job in jobs:
        if (
            job["account_id"] != account
            or job.get("blocker")
            or not job["due"]
            or not job.get("needs_latest_reply_review")
            or job["payload"]["action"] != "comment"
        ):
            continue
        item = job["item_id"]
        target = job["payload"]["target"]
        url = read_url("", target)
        with engine.store.connect(write=True) as db:
            if db.execute(
                "SELECT 1 FROM account_lanes WHERE account_id=? AND expires_at>?", (account, now)
            ).fetchone():
                return None
            earliest = desktop_not_before(db, item, now)
            if earliest is None or earliest > now or job["expires_at"] <= now:
                continue
            k = "instagram_refresh:" + item
            old = db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
            last = json.loads(old[0]) if old else {}
            previous = db.execute(
                "SELECT value FROM meta WHERE key=?", ("instagram_outbound_review:" + item,)
            ).fetchone()
            evidence = json.loads(previous[0]) if previous else {}
            # A fresh operator review is the only reset after changed content.
            if (
                not evidence
                or evidence.get("payload_hash") != job["payload_hash"]
                or not evidence.get("read_id")
            ):
                continue
            if last.get("baseline") == evidence["read_id"]:
                if (
                    last["state"] in ("changed", "renewed", "needs_operator")
                    or last["at"] > now - 180
                    or last["tries"] >= 3
                ):
                    continue
            else:
                last = {}
            db.execute(SCHEMA)
            rid = uuid.uuid4().hex
            expiry = min(now + 90, job["expires_at"])
            if expiry - now < 30:
                continue
            db.execute(
                "INSERT INTO instagram_read_jobs(id,account_id,url,state,created_at,expires_at,executor_id) "
                "VALUES(?,?,?,'leased',?,?,?)",
                (rid, account, url, now, expiry, binding["executor_id"]),
            )
            state = {
                "at": now,
                "state": "reading",
                "baseline": evidence["read_id"],
                "read_id": rid,
                "tries": last.get("tries", 0) + 1,
            }
            db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, canonical(state)),
            )
            db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?)", ("instagram_refresh_read:" + rid, item)
            )
            Store.audit(
                db,
                "desktop.instagram_refresh_requested",
                {"item_id": item, "read_id": rid},
                job["task_id"],
                now,
            )
            return _reader_job({"id": rid, "url": url, "expires_at": expiry})
    return None


def finish(db, reading, observation, now):
    rid = reading["id"]
    key = "instagram_refresh_read:" + rid
    ref = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if not ref:
        return
    db.execute("DELETE FROM meta WHERE key=?", (key,))
    item = ref[0]
    k = "instagram_refresh:" + item
    state = json.loads(db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()[0])
    if state.get("read_id") != rid:
        return
    row = db.execute(
        "SELECT i.* FROM items i JOIN tasks t ON t.id=i.task_id WHERE i.id=? "
        "AND t.state='active' AND i.status='not_attempted' AND i.attempt_id IS NULL AND i.account_id=?",
        (item, reading["account_id"]),
    ).fetchone()
    if not row:
        return
    payload = json.loads(row["payload"])
    target = payload["target"]
    review_key = "instagram_outbound_review:" + item
    rev = db.execute("SELECT value FROM meta WHERE key=?", (review_key,)).fetchone()
    evidence = json.loads(rev[0]) if rev else {}
    if (
        evidence.get("read_id") != state["baseline"]
        or evidence.get("payload_hash") != row["payload_hash"]
    ):
        return
    baseline = db.execute(
        "SELECT result FROM instagram_read_jobs WHERE id=? AND state='completed' "
        "AND executor_id=? AND url=? AND account_id=?",
        (state["baseline"], reading["executor_id"], reading["url"], row["account_id"]),
    ).fetchone()
    current = signature(observation, target, row["account_id"])
    previous = json.loads(baseline[0]) if baseline else {}
    old = evidence.get("latest_reply_review", {})
    decision = latest_reply_review(evidence, target, previous.get("observed_at", 0))
    state["state"] = "changed" if current else "needs_operator"
    due = desktop_not_before(db, item, now)
    if (
        decision
        and due is not None
        and due <= now
        and current
        and current == signature(previous, target, row["account_id"])
        and old.get("observed_at") == previous.get("observed_at")
        and 0 < now - evidence.get("decision_at", old["observed_at"]) <= 86400
        and payload["text"] not in observation["body_excerpt"]
        and read_url("", target) == reading["url"]
    ):
        evidence.update(
            read_id=rid,
            latest_reply_review=dict(decision, observed_at=observation["observed_at"]),
            reviewed_origin=evidence.get("reviewed_origin", state["baseline"]),
            decision_at=evidence.get("decision_at", old["observed_at"]),
        )
        db.execute("UPDATE meta SET value=? WHERE key=?", (canonical(evidence), review_key))
        state["state"] = "renewed"
    db.execute("UPDATE meta SET value=? WHERE key=?", (canonical(state), k))
    Store.audit(
        db, "desktop.instagram_refresh_checked", dict(state, item_id=item), row["task_id"], now
    )
