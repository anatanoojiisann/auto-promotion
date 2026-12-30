"""Attempt-scoped readback of top-level Reel comments. No composer or submission operations."""

import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from . import desktop_site as site
from .core import Conflict
from .meta_browser import MetaBrowser, fresh, identity_matches
from .models import canonical
from .routing import route_for

BROWSERS = {site.account("fb_secondary"): "chrome", site.account("fb_primary"): "tabbit"}
REEL = re.compile(r"https://www\.facebook\.com/reel/([1-9]\d{0,24})/?", re.ASCII)
ID = re.compile(r"[1-9]\d{0,24}", re.ASCII)
PREFIX = "facebook.reel.review:"
CLOCK = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(?:(?:周|星期)[一二三四五六日天]|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)?\s*(上午|下午)?\s*(\d{1,2}):(\d{2})"
)
ZONE = timezone(timedelta(hours=8))


def require(ok, code):
    if not ok:
        raise Conflict("Reel" + code)


def submitted(store, item_id, account, *, audit=True):
    row = store.one(
        """SELECT i.*, c.owner,c.claim,c.submission_started,c.result saved,t.state task_state
           FROM items i JOIN meta_browser_claims c ON i.id=c.item_id JOIN tasks t ON t.id=i.task_id
           WHERE i.id=? AND i.account_id=?""",
        (item_id, account),
    )
    require(
        row and account in BROWSERS and row["submission_started"] == 1 and row["attempt_id"],
        "AttemptRequired",
    )
    payload = json.loads(row["payload"])
    claim, saved = json.loads(row["claim"]), json.loads(row["saved"])
    guard = saved.get("submission_guarded_at")
    require(
        claim.get("item_id") == item_id
        and claim.get("task_id") == row["task_id"]
        and claim.get("attempt_id") == row["attempt_id"]
        and claim.get("payload") == payload
        and payload.get("action") == "comment"
        and payload.get("platform") == "facebook"
        and payload.get("account_id") == account
        and REEL.fullmatch(payload.get("target", ""))
        and payload.get("text")
        and type(guard) in (float, int)
        and guard >= row["claimed_at"]
        and not saved.get("moderation_observation"),
        "AttemptMismatch",
    )
    if audit or row["status"] != "executing":
        prior = json.loads(row["result"])
        require(
            row["status"] == "unknown"
            and prior.get("reason") == "MetaBrowserReceiptUnresolved"
            and prior.get("submission_started") is True
            and not prior.get("platform_status")
            and (not audit or row["task_state"] == "completed"),
            "UnresolvedOnly",
        )
    return dict(
        item_id=item_id,
        task_id=row["task_id"],
        account=account,
        attempt=row["attempt_id"],
        owner=row["owner"],
        target=payload["target"],
        text=payload["text"],
        guard=guard,
    )


def check_minute(value, guard, observed):
    match = CLOCK.fullmatch(value)
    require(match, "AbsoluteMinuteRequired")
    year, month, day, half, hour, minute = match.groups()
    h = int(hour)
    if half:
        require(1 <= h <= 12, "TimeInvalid")
        h = h % 12 + (12 if half == "下午" else 0)
    try:
        stamp = datetime(int(year), int(month), int(day), h, int(minute), tzinfo=ZONE).timestamp()
    except ValueError:
        raise Conflict("ReelTimeInvalid") from None
    require(guard - 60 < stamp <= min(guard + 300, observed), "TimeMismatch")


def verify(attempt, connection, observation, now):
    owner, row = observation.get("owner"), observation.get("row")
    require(
        isinstance(row, dict)
        and connection["browser"] == BROWSERS[attempt["account"]]
        and identity_matches(connection, owner, now)
        and fresh(observation, now)
        and attempt.get("requested", attempt["guard"])
        <= owner["observed_at"]
        <= observation["observed_at"],
        "IdentityOrFreshness",
    )
    reason = row.get("reason")
    require(
        reason == "Observed" and row.get("visible") is True,
        reason
        if isinstance(reason, str) and re.fullmatch("[A-Za-z]{1,48}", reason)
        else "Unobserved",
    )
    cid = row.get("comment_id")
    require(
        isinstance(cid, str)
        and ID.fullmatch(cid)
        and (not attempt.get("comment_id") or cid == attempt["comment_id"]),
        "CommentMismatch",
    )
    target = attempt["target"]
    ref = urlsplit(row.get("reference") or "")
    params = parse_qs(ref.query, keep_blank_values=True)
    require(
        row.get("target") == target
        and ref.scheme == "https"
        and ref.netloc == "www.facebook.com"
        and ref.path.rstrip("/") == urlsplit(target).path.rstrip("/")
        and not ref.fragment
        and params.get("comment_id") == [cid]
        and not {"reply_comment_id", "story_fbid", "fbid"}.intersection(params),
        "Permalink",
    )
    require(row.get("body") == attempt["text"], "TextMismatch")
    author = row.get("author")
    own = connection["profile_url"].rstrip("/")
    expected = "https://www.facebook.com/profile.php?id=" + connection["identity"]
    activity = observation.get("activity") or {}
    corroborated = (
        activity.get("reason") == "OwnCommentActivity"
        and activity.get("comment_id") == cid
        and attempt.get("activity") is True
    )
    require(not activity.get("comment_id") or corroborated, "ActivityMismatch")
    # An activity entry may corroborate, never override a conflicting author, or
    # on its own establish publication. No display name or text-only fallback.
    vanity = bool(
        isinstance(author, str)
        and re.fullmatch(r"https://www\.facebook\.com/[\w.-]+", own, re.ASCII)
        and not own.endswith("/profile.php")
        and author.lower() == own.lower()
    )
    require(author in (own, expected) or vanity or (author == "" and corroborated), "AuthorUnknown")
    stamp = row.get("timestamp")
    if stamp is not None:
        require(
            type(stamp) in (float, int)
            and attempt["guard"] - 2
            <= stamp
            <= min(attempt["guard"] + 300, observation["observed_at"]),
            "TimeMismatch",
        )
    if row.get("minute") or stamp is None:
        check_minute(row.get("minute", ""), attempt["guard"], observation["observed_at"])
    return dict(
        status="confirmed",
        verified=True,
        identity=connection["identity"],
        parent_target=target,
        parent_verified=True,
        author_verified=True,
        observed_at=observation["observed_at"],
        observed_text=row["body"],
        external_reference=target.rstrip("/") + "/?comment_id=" + cid,
        evidence="Exact enrolled Reel, direct comment, owner, body and time; "
        + ("owner activity matched" if corroborated else "registered profile matched"),
    )


def unused(store, proof, item):
    cid = parse_qs(urlsplit(proof["external_reference"]).query)["comment_id"][0]
    for other in store.rows(
        "SELECT external_reference FROM items WHERE id<>? AND external_reference LIKE ?",
        (item, "%comment_id=" + cid + "%"),
    ):
        ref = urlsplit(other["external_reference"])
        if ref.hostname in ("facebook.com", "www.facebook.com", "m.facebook.com"):
            query = parse_qs(ref.query)
            require(
                cid not in query.get("reply_comment_id", query.get("comment_id", [])),
                "AlreadyLinked",
            )


def instant(engine, binding, item, receipt):
    """Never turn an unverifiable submission into a failure that might be retried."""
    try:
        attempt = submitted(engine.store, item, binding["account_id"], audit=False)
        obs = dict(
            owner=receipt.get("owner_proof"),
            row=receipt["reel_row"],
            observed_at=receipt["observed_at"],
        )
        proof = verify(attempt, binding, obs, engine.clock())
        unused(engine.store, proof, item)
        return proof
    except (Conflict, KeyError, ValueError, TypeError, AttributeError):
        return {"status": "unknown"}


def eligible(engine, aid):
    a = engine.account(aid)
    require(
        a["platform"] == "facebook"
        and a["mode"] == "live"
        and a.get("status") == "healthy"
        and not a.get("disabled")
        and not a.get("outbound_block")
        and (a.get("cooldown_until") or 0) <= engine.clock(),
        "AccountUnavailable",
    )
    return a


def reserve(engine, binding):
    aid = binding["account_id"]
    key = PREFIX + aid
    record = engine.store.one("SELECT value FROM meta WHERE key=?", (key,))
    if not record:
        return None
    state = json.loads(record["value"])
    if (
        state["state"] != "queued"
        or state["expires_at"] <= engine.clock()
        or state["executor"] != binding["executor_id"]
    ):
        return None
    eligible(engine, aid)
    attempt = submitted(engine.store, state["item_id"], aid)
    require(attempt["attempt"] == state["attempt"], "AttemptChanged")
    with engine.store.connect(write=True) as db:
        if not db.execute(
            "UPDATE meta SET value=? WHERE key=? AND value=?",
            (canonical(dict(state, state="leased")), key, record["value"]),
        ).rowcount:
            return None
    return dict(
        id=state["id"],
        target=attempt["target"],
        text=attempt["text"],
        action="comment",
        comment_id=state["comment_id"],
        activity=state["activity"],
    )


def finish(engine, binding, body):
    aid, now = binding["account_id"], engine.clock()
    key = PREFIX + aid
    with engine.store.connect(write=True) as db:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        require(row, "ReviewExpired")
        state = json.loads(row["value"])
        require(
            state["state"] == "leased"
            and state["id"] == body.get("read_id")
            and state["executor"] == binding["executor_id"]
            and state["expires_at"] >= now,
            "ReviewExpired",
        )
        # Store only the single matched observation, never the log or surrounding comments.
        obs = body.get("observation")
        require(isinstance(obs, dict) and len(canonical(obs)) < 12000, "ObservationInvalid")
        db.execute(
            "UPDATE meta SET value=? WHERE key=?",
            (canonical(dict(state, state="done", obs=obs)), key),
        )
    return {"read_only": True}


def clock_evidence(engine, attempt, comment_id, executor, read_id):
    """A second authenticated native view may attest the minute, never the author's body."""
    now = engine.clock()
    row = engine.store.one(
        """SELECT r.* FROM facebook_chrome_reads r JOIN desktop_executors e
        ON e.id=r.executor_id AND e.account_id=r.account_id AND e.state<>'revoked'
        WHERE r.id=? AND r.account_id=? AND r.executor_id=? AND r.state='completed'
        AND r.url=? AND e.browser=?""",
        (read_id, attempt["account"], executor, attempt["target"], BROWSERS[attempt["account"]]),
    )
    require(row, "ClockReadMismatch")
    obs = json.loads(row["result"])
    require(
        obs.get("account_id") == attempt["account"]
        and obs.get("url") == attempt["target"]
        and obs.get("external_interactions") == 0
        and obs.get("read_state") == "observed"
        and obs.get("layout") == "reel"
        and obs.get("thread_binding") == "reel_comment_permalinks"
        and obs.get("comment_state") == "visible"
        and not obs.get("interaction_blocked")
        and not obs.get("interaction_skip")
        and not obs.get("account_block_reason"),
        "ClockScope",
    )
    require(
        attempt["guard"]
        <= row["created_at"]
        <= obs.get("identity_observed_at", 0)
        <= obs.get("observed_at", 0)
        <= now
        and now - row["created_at"] <= 1800
        and obs["observed_at"] <= row["expires_at"],
        "ClockExpired",
    )
    found = []
    for article in obs.get("articles", []):
        for link in article.get("links", []):
            ref = urlsplit(link.get("href", ""))
            params = parse_qs(ref.query, keep_blank_values=True)
            if comment_id not in params.get("comment_id", []):
                continue
            require(
                ref.scheme == "https"
                and ref.netloc == "www.facebook.com"
                and not ref.fragment
                and ref.path.rstrip("/") == urlsplit(attempt["target"]).path.rstrip("/")
                and params == {"comment_id": [comment_id]}
                and len(article["links"]) == 1,
                "ClockLink",
            )
            lines = [part.strip() for part in article.get("text", "").splitlines() if part.strip()]
            label = link.get("text", "").strip()
            dates = [line for line in lines if CLOCK.fullmatch(line)]
            require(
                len(dates) == 1
                and len(label) > 0
                and lines.count(label) == 1
                and lines.index(dates[0]) + 1 == lines.index(label)
                and not re.search(
                    r"pending approval|pending review|hidden by|awaiting approval|待审核|待審核|审核中|審核中",
                    article.get("text", ""),
                    re.I,
                ),
                "ClockLabel",
            )
            check_minute(dates[0], attempt["guard"], obs["observed_at"])
            found.append(dates[0])
    require(len(found) == 1, "ClockAmbiguous")
    return found[0]


def attach_clock(obs, minute, comment_id):
    row = obs.get("row") or {}
    require(
        row.get("reason") == "Observed"
        and row.get("visible") is True
        and row.get("comment_id") == comment_id,
        "ClockFreshRowMissing",
    )
    require(not row.get("minute") or row["minute"] == minute, "ClockConflict")
    # Only this one field may be enriched. All identity, exact text, parent, native
    # URL, timestamp and attempt checks are still required on the new observation.
    return dict(obs, row=dict(row, minute=minute))


def review(
    engine, item_id, comment_id="", include_activity=False, reconcile=False, clock_read_id=""
):
    from .desktop_executor import DesktopExecutor
    from .executor_version import BOUND_BUILDS, BOUND_VERSION, REEL_VERSION
    from .r73_receipt_extension import VERSION as R73_VERSION

    require(not comment_id or ID.fullmatch(comment_id), "InvalidComment")
    item = engine.store.one("SELECT account_id FROM items WHERE id=?", (item_id,))
    require(item and item["account_id"] in BROWSERS, "AccountUnbound")
    aid = item["account_id"]
    account = eligible(engine, aid)
    browser = MetaBrowser(engine)
    conn = browser.connection(aid)
    attempt = submitted(engine.store, item_id, aid)
    require(conn["browser"] == BROWSERS[aid], "BrowserMismatch")
    executors = [
        e for e in DesktopExecutor(engine).status() if e["account_id"] == aid and e["online"]
    ]
    require(
        len(executors) == 1
        and executors[0]["matches_release"]
        and (
            executors[0]["reported_version"] in (REEL_VERSION, R73_VERSION)
            or (aid in BOUND_BUILDS and executors[0]["reported_version"] == BOUND_VERSION)
        ),
        "ExecutorReloadRequired",
    )
    if clock_read_id:
        require(
            comment_id
            and ID.fullmatch(comment_id)
            and re.fullmatch(r"[a-f0-9]{32}", clock_read_id),
            "ClockIdRequired",
        )
        # Reject a mismatched or expired read before opening any tab.
        clock_evidence(engine, attempt, comment_id, executors[0]["id"], clock_read_id)
    key = PREFIX + aid
    with engine.lanes.acquire(aid, resource=route_for(account, {}).resource, read_wait_seconds=15):
        require(
            not any(
                j["account_id"] == aid and j["due"] and not j.get("blocker")
                for j in browser.pending()["jobs"]
            ),
            "SendHasPriority",
        )
        now = engine.clock()
        state = dict(
            id=uuid.uuid4().hex,
            state="queued",
            item_id=item_id,
            attempt=attempt["attempt"],
            comment_id=comment_id,
            activity=include_activity,
            executor=executors[0]["id"],
            expires_at=now + 130,
        )
        with engine.store.connect(write=True) as db:
            prior = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            require(not prior or json.loads(prior["value"])["expires_at"] < now, "ReadBusy")
            db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, canonical(state))
            )
        try:
            deadline = time.monotonic() + 130
            while time.monotonic() < deadline:
                rec = engine.store.one("SELECT value FROM meta WHERE key=?", (key,))
                value = json.loads(rec["value"]) if rec else {}
                require(value.get("id") == state["id"], "ReviewExpired")
                if value["state"] == "done":
                    break
                time.sleep(0.5)
            else:
                raise Conflict("ReelReviewTimeout")
            result = dict(item_id=item_id, status="unknown", verified=False, recorded=False)
            obs = value["obs"]
            result["activity"] = (obs.get("activity") or {}).get("reason", "NotObserved")
            if obs.get("error"):
                result["reason"] = obs["error"]
                return result
            eligible(engine, aid)
            current = submitted(engine.store, item_id, aid)
            require(current == attempt, "AttemptChanged")
            try:
                if clock_read_id:
                    clock = clock_evidence(
                        engine, current, comment_id, state["executor"], clock_read_id
                    )
                    obs = attach_clock(obs, clock, comment_id)
                    result.update(clock_read_id=clock_read_id, minute=clock)
                proof = verify(
                    dict(attempt, comment_id=comment_id, activity=include_activity, requested=now),
                    browser.connection(aid),
                    obs,
                    engine.clock(),
                )
                unused(engine.store, proof, item_id)
            except Conflict as exc:
                return dict(result, reason=str(exc))
            result.update(evidence_matched=True, reference=proof["external_reference"])
            if clock_read_id:
                proof["evidence"] += "; timestamp read " + clock_read_id
            if reconcile:
                saved = browser.result(item_id, proof, attempt["owner"])
                result.update(
                    status=saved["status"], verified=saved.get("verified") is True, recorded=True
                )
            return result
        finally:
            with engine.store.connect(write=True) as db:
                db.execute(
                    "DELETE FROM meta WHERE key=? AND json_extract(value,'$.id')=?",
                    (key, state["id"]),
                )
