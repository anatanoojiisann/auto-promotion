"""Bounded read-only Instagram observations through the enrolled executor."""

import json
import logging
import re
import sqlite3
import time
import uuid
from urllib.parse import parse_qs, quote, urlsplit

from .aurax_hours import rolling as is_rolling
from .meta_browser import MetaBrowser, identity_matches, latest_reply_review
from .routing import route_for
from .store import Store

SCHEMA = """CREATE TABLE IF NOT EXISTS instagram_read_jobs (
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL, url TEXT NOT NULL,
 state TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
 executor_id TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{}')"""
NEXT_JOB = (
    "SELECT id,url,expires_at,state FROM instagram_read_jobs WHERE account_id=? "
    "AND expires_at>? AND (state='queued' OR (state='leased' AND executor_id=?)) "
    "ORDER BY state='leased' DESC,created_at LIMIT 1"
)


def comment_control_observation(expected, actual, value):
    """Validate an exact-media control observation, never infer permission."""
    if not matches_read_url(expected, actual) or not isinstance(value, dict):
        return None
    try:
        p = urlsplit(expected).path
    except ValueError:
        return None
    if not re.fullmatch(r"/(?:[\w.]+/)?(?:p|reel|reels)/[A-Za-z0-9_-]{1,64}/?", p):
        return None
    revision = "ig-comment-control-20261221-v1"
    if value.get("revision") != revision:
        return None
    count, disabled, label = value.get("count"), value.get("disabled"), value.get("label")
    if type(count) is not int or not 0 <= count <= 50 or not isinstance(label, str):
        return None
    if count != 1:
        return (
            {"revision": revision, "count": count, "disabled": None, "label": ""}
            if disabled is None and not label
            else None
        )
    if (
        type(disabled) is not bool
        or len(label) > 120
        or not re.search(
            r"(?:add|write|leave)\s+(?:a\s+)?comment|添加评论|添加留言|写评论|寫留言|留言",
            label,
            re.I,
        )
    ):
        return None
    return {"revision": revision, "count": 1, "disabled": disabled, "label": label}


def native_owner_links(rows, expected, identity, times):
    """Preserve only complete native, top-level links observed for this owner and media."""
    match = re.fullmatch(
        r"https://www\.instagram\.com/(?:p|reel)/([\w-]{1,64})/", expected, re.ASCII
    )
    if not match or not isinstance(rows, list) or len(rows) > 16:
        return []
    out = []
    for x in rows:
        if not isinstance(x, dict) or not all(
            isinstance(x.get(k), str) for k in ("url", "author", "body", "at")
        ):
            return []
        m = re.fullmatch(
            r"https://www\.instagram\.com/(?:[\w.]{1,30}/)?(?:p|reel|reels)/([\w-]{1,64})/c/([1-9][0-9]{0,29})/?",
            x["url"],
            re.ASCII,
        )
        if (
            not m
            or m[1] != match[1]
            or x["at"] not in times
            or not 0 < len(x["body"]) <= 2200
            or x["author"] != identity.removeprefix("@").casefold()
            or not x["author"]
        ):
            return []
        out.append({k: x[k] for k in ("url", "author", "body", "at")})
    return out


def matches_read_url(expected, actual):
    if not isinstance(actual, str):
        return False
    try:
        wanted, observed = urlsplit(expected), urlsplit(actual)
    except ValueError:
        return False
    if (observed.scheme, observed.netloc) != ("https", "www.instagram.com"):
        return False
    post_pattern = r"/(?:[\w.]+/)?(?:p|reel|reels)/([A-Za-z0-9_-]{1,64})/?"
    target = re.fullmatch(post_pattern, wanted.path)
    if target:
        landed = re.fullmatch(post_pattern, observed.path)
        return bool(landed and landed[1] == target[1])
    return observed.path.rstrip("/") == wanted.path.rstrip("/") and parse_qs(observed.query).get(
        "q"
    ) == parse_qs(wanted.query).get("q")


def read_url(query, target):
    if bool(query) == bool(target):
        raise ValueError("InstagramReadQueryOrTargetRequired")
    if query:
        if not isinstance(query, str) or not query.strip() or len(query) > 120:
            raise ValueError("InstagramReadQueryInvalid")
        return "https://www.instagram.com/explore/search/keyword/?q=" + quote(
            query.strip(), safe=""
        )
    if not isinstance(target, str):
        raise ValueError("InstagramReadTargetInvalid")
    url = urlsplit(target)
    if (
        url.scheme != "https"
        or url.netloc != "www.instagram.com"
        or url.query
        or url.fragment
        or not re.fullmatch(r"/(?:p|reel)/[A-Za-z0-9_-]{1,64}/?", url.path)
    ):
        raise ValueError("InstagramReadTargetInvalid")
    return "https://www.instagram.com" + url.path.rstrip("/") + "/"


def read(engine, account_id, query="", target="", timeout_seconds=75):
    from .core import Conflict

    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120:
        raise ValueError("InstagramReadTimeoutInvalid")
    url = read_url(query, target)
    account = engine.account(account_id)
    if account["platform"] != "instagram" or account["mode"] != "live" or account.get("disabled"):
        raise Conflict("LiveInstagramAccountRequired")
    connection = MetaBrowser(engine).connection(account_id)
    if connection["browser"] != "edge" or connection["connector"] != "edge_browser_use":
        raise Conflict("InstagramEdgeExecutorRequired")
    # The enrolled executor verifies signed-in ownership immediately before
    # every read. Cached evidence is unnecessary to request this read-only job.
    from .desktop_executor import DesktopExecutor

    executor = next(
        (x for x in DesktopExecutor(engine).status() if x["account_id"] == account_id), None
    )
    if not executor or not executor["matches_release"]:
        raise Conflict("InstagramReadExecutorUpgradeRequired")
    if not executor["online"]:
        raise Conflict("InstagramReadExecutorOffline")

    def has_due_send():
        return any(
            job.get("account_id") == account_id
            and job.get("due")
            and not job.get("blocker")
            and not job.get("needs_latest_reply_review")
            for job in MetaBrowser(engine).pending().get("jobs", [])
        )

    if has_due_send():
        raise Conflict("InstagramReadDeferredForSend")
    job_id = uuid.uuid4().hex
    with engine.lanes.acquire(
        account_id, resource=route_for(account, {}).resource, read_wait_seconds=45
    ):
        if has_due_send():
            raise Conflict("InstagramReadDeferredForSend")
        with engine.store.connect(write=True) as db:
            db.execute(SCHEMA)
            now = engine.clock()
            db.execute(
                "UPDATE instagram_read_jobs SET state='expired' "
                "WHERE account_id=? AND expires_at<=? AND state IN ('queued','leased')",
                (account_id, now),
            )
            db.execute(
                "INSERT INTO instagram_read_jobs(id,account_id,url,state,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                (job_id, account_id, url, "queued", now, now + timeout_seconds),
            )
        stage = "awaiting_executor"
        try:
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                try:
                    row = engine.store.one(
                        "SELECT state,result FROM instagram_read_jobs WHERE id=?", (job_id,)
                    )
                except sqlite3.OperationalError as error:
                    if not engine.store.locked(error):
                        raise
                    stage = "read_result_database_wait"
                    row = None
                if row and row["state"] == "completed":
                    stage = "completed"
                    return {**json.loads(row["result"]), "read_id": job_id}
                if row and row["state"] == "leased":
                    stage = "awaiting_post_observation"
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
            return {
                "read_state": "timeout",
                "reason": "InstagramReadDeadlineExceeded",
                "coverage_complete": False,
                "failure_stage": stage,
                "external_interactions": 0,
                "account_id": account_id,
            }
        finally:
            if stage != "completed":
                try:
                    with engine.store.connect(write=True) as db:
                        db.execute(
                            "UPDATE instagram_read_jobs SET state='expired' WHERE id=? "
                            "AND state IN ('queued','leased')",
                            (job_id,),
                        )
                except sqlite3.OperationalError as error:
                    if not engine.store.locked(error):
                        raise
                    logging.getLogger(__name__).warning(
                        "Expired Instagram read will be reaped at the next enqueue"
                    )


def _reader_job(row):
    # Keep the original job and review binding intact. Both leases and renewals
    # open the caption/thread view, validated again by media ID in finish().
    job = {key: row[key] for key in ("id", "url", "expires_at")}
    reel = re.fullmatch(r"https://www\.instagram\.com/reel/([A-Za-z0-9_-]{1,64})/", job["url"])
    if reel:
        job["url"] = "https://www.instagram.com/p/" + reel[1] + "/"
    return job


def reserve(engine, binding):
    account_id, executor_id = binding["account_id"], binding["executor_id"]
    try:
        row = engine.store.one(NEXT_JOB, (account_id, engine.clock(), executor_id))
        if not row:
            return None
    except sqlite3.OperationalError as error:
        if str(error) == "no such table: instagram_read_jobs":
            return None  # The first explicit read creates the job table.
        raise
    if row["state"] == "leased":
        # The previous poll response or result may have timed out. An enrolled
        # executor may retry its own read; finish still accepts one observation.
        return _reader_job(row)
    with engine.store.connect(write=True) as db:
        row = db.execute(NEXT_JOB, (account_id, engine.clock(), executor_id)).fetchone()
        if not row:
            return None
        if row["state"] == "queued":
            db.execute(
                "UPDATE instagram_read_jobs SET state='leased',executor_id=? WHERE id=? AND state='queued'",
                (executor_id, row["id"]),
            )
        return _reader_job(row)


def finish(engine, binding, body):
    result = body.get("observation")
    proof = body.get("identity_observation")
    if (
        not isinstance(result, dict)
        or not isinstance(proof, dict)
        or not isinstance(proof.get("evidence"), str)
        or not 0 < len(proof["evidence"]) <= 2000
    ):
        raise ValueError("InstagramReadEvidenceRequired")
    meta = MetaBrowser(engine)
    connection = meta.connection(binding["account_id"])
    if not identity_matches(connection, proof, engine.clock()):
        raise ValueError("InstagramReadIdentityMismatch")
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        if not identity_matches(connection, proof, now):
            raise ValueError("InstagramReadIdentityMismatch")
        row = db.execute(
            "SELECT * FROM instagram_read_jobs WHERE id=? AND account_id=? AND executor_id=? AND state='leased' AND expires_at>?",
            (body.get("read_id"), binding["account_id"], binding["executor_id"], now),
        ).fetchone()
        if not row:
            return {"recorded": False}
        if proof["observed_at"] < row["created_at"]:
            raise ValueError("InstagramReadIdentityMismatch")
        meta.save_identity_observation(
            db,
            binding["account_id"],
            {
                key: proof[key]
                for key in (
                    "identity",
                    "profile_url",
                    "browser",
                    "identity_verified",
                    "observed_at",
                    "evidence",
                )
            },
        )
        actual = result.get("url", "")
        if not matches_read_url(row["url"], actual):
            result = {"read_state": "unobservable", "reason": "InstagramReadTargetChanged"}
        else:
            result = {
                "url": actual,
                "read_state": result.get("read_state", "unobservable"),
                "body_excerpt": str(result.get("body_excerpt", ""))[:12000],
                "root_time": str(result["root_time"])[:50]
                if result.get("root_time")
                and result.get("root_time") in (result.get("visible_times") or [])
                else None,
                "reason": result.get("reason")
                if result.get("reason")
                in ("InstagramTimestampUnavailable", "InstagramPostBodyNotReady")
                else None,
                "posts": [x for x in result.get("posts", []) if isinstance(x, dict)][:100],
                "comment_state": result.get("comment_state")
                if result.get("comment_state") in {"visible", "empty", "unverified"}
                else None,
                "visible_times": [
                    value
                    for value in result.get("visible_times", [])
                    if isinstance(value, str) and len(value) <= 50
                ][:30],
            }
            from . import r73_receipt_extension as r73_extension
            from .executor_version import BOUND_BUILDS, BOUND_VERSION

            builds = (
                r73_extension.BUILDS
                if body.get("client_version") == r73_extension.VERSION
                else BOUND_BUILDS
            )

            if (
                body.get("client_version") in (BOUND_VERSION, r73_extension.VERSION)
                and binding["account_id"] in BOUND_BUILDS
                and binding["browser"] == "edge"
                and result["read_state"] == "observed"
                and body.get("content_build")
                == body.get("worker_build")
                == builds[binding["account_id"]]
            ):
                links = native_owner_links(
                    body["observation"].get("own_links"),
                    row["url"],
                    connection["identity"],
                    result["visible_times"],
                )
                if links:
                    result["own_links"] = links
            control = comment_control_observation(
                row["url"], actual, body["observation"].get("comment_control")
            )
            if control is not None and result["read_state"] in ("observed", "partial"):
                result["comment_control"] = control
        result.update(
            account_id=binding["account_id"],
            observed_at=now,
            coverage_complete=False,
            external_interactions=0,
        )
        db.execute(
            "UPDATE instagram_read_jobs SET state='completed',result=? WHERE id=?",
            (json.dumps(result, ensure_ascii=False), row["id"]),
        )
        from .instagram_refresh import finish as finish_refresh

        finish_refresh(db, row, result, now)
    return {"recorded": True}


def finish_error(engine, binding, body):
    stage, reason = body.get("stage"), body.get("reason")
    if (
        stage not in {"identity", "open_post", "observe_content"}
        or not isinstance(reason, str)
        or not re.fullmatch(r"[A-Za-z0-9_]{1,80}", reason)
    ):
        raise ValueError("InstagramReadFailureInvalid")
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        result = {
            "read_state": "unobservable",
            "reason": reason,
            "failure_stage": stage,
            "account_id": binding["account_id"],
            "observed_at": now,
            "coverage_complete": False,
            "external_interactions": 0,
        }
        changed = db.execute(
            "UPDATE instagram_read_jobs SET state='completed',result=? "
            "WHERE id=? AND account_id=? AND executor_id=? AND state='leased' AND expires_at>?",
            (
                json.dumps(result),
                body.get("read_id"),
                binding["account_id"],
                binding["executor_id"],
                now,
            ),
        ).rowcount
    return {"recorded": bool(changed)}


def outbound_review(engine, item_id, payload_hash, target, now):
    row = engine.store.one(
        "SELECT value FROM meta WHERE key=?",
        ("instagram_outbound_review:" + item_id,),
    )
    evidence = json.loads(row["value"]) if row else {}
    if evidence.get("payload_hash") != payload_hash:
        return None
    return latest_reply_review(evidence, target, now)


def record_outbound_review(engine, item_id, read_id, note):
    """Record an operator decision about an observation already made by the enrolled browser."""
    from .core import Conflict

    with engine.store.connect(write=True) as db:
        item = db.execute(
            "SELECT i.*,t.policy,t.state FROM items i JOIN tasks t ON t.id=i.task_id "
            "JOIN accounts a ON i.account_id=a.id WHERE i.id=? AND a.platform='instagram'",
            (item_id,),
        ).fetchone()
        if (
            not item
            or item["state"] not in {"draft", "active"}
            or item["status"] != "not_attempted"
            or item["attempt_id"]
            or not (
                json.loads(item["policy"]).get("local_ig_window_override_until")
                or is_rolling(json.loads(item["policy"]))
            )
        ):
            raise Conflict("InstagramOverrideItemRequired")
        db.execute(SCHEMA)
        row = db.execute(
            "SELECT url,result FROM instagram_read_jobs WHERE id=? AND account_id=? AND state='completed'",
            (read_id, item["account_id"]),
        ).fetchone()
        target = json.loads(item["payload"])["target"]
        observation = json.loads(row["result"]) if row else {}
        state = observation.get("comment_state")
        if (
            not row
            or row["url"] != read_url("", target)
            or not matches_read_url(target, observation.get("url"))
            or observation.get("read_state") != "observed"
            or state not in {"visible", "empty"}
            or not observation.get("body_excerpt")
            or (state == "visible" and not observation.get("visible_times"))
        ):
            raise Conflict("InstagramExactCommentObservationRequired")
        now = engine.clock()
        review = latest_reply_review(
            {
                "latest_reply_review": {
                    "target": target,
                    "safe_to_reply": True,
                    "note": note,
                    "coverage": "no_comments" if state == "empty" else "latest_replies",
                    "observed_at": observation.get("observed_at"),
                }
            },
            target,
            now,
        )
        if not review:
            raise Conflict("InstagramFreshLatestReplyReviewRequired")
        evidence = {
            "payload_hash": item["payload_hash"],
            "read_id": read_id,
            "latest_reply_review": review,
        }
        db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("instagram_outbound_review:" + item_id, json.dumps(evidence, ensure_ascii=False)),
        )
        Store.audit(
            db,
            "desktop.instagram_outbound_reviewed",
            {"item_id": item_id, "read_id": read_id},
            item["task_id"],
            now,
        )
        return {"item_id": item_id, "read_id": read_id, "expires_at": review["observed_at"] + 180}
