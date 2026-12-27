"""Independent receipt checks for a submitted Chrome comment. No sends or job restarts."""

import json
import sqlite3
import uuid

from .facebook_chrome_reading import CHROME_ACCOUNT, SCHEMA, is_bound, read_url
from .store import Store

PREFIX = "rolling_receipt_read:"


def enqueue(engine, binding, item_id):
    if not is_bound(binding):
        return
    with engine.store.connect(write=True) as db:
        row = db.execute(
            """SELECT i.attempt_id,i.payload,i.result,t.id task_id,c.result claim_result
               FROM items i JOIN tasks t ON t.id=i.task_id
               JOIN meta_browser_claims c ON c.item_id=i.id
               WHERE i.id=? AND i.account_id=? AND i.status='unknown'
               AND i.attempt_id IS NOT NULL AND c.submission_started=1
               AND (json_extract(t.policy,'$.local_aurax_rolling')=1 OR json_extract(t.policy,'$.local_nscandy_rolling')=1)""",
            (item_id, CHROME_ACCOUNT),
        ).fetchone()
        if not row:
            return
        result = json.loads(row["result"])
        claim = json.loads(row["claim_result"])
        if (
            result.get("reason") != "MetaBrowserReceiptUnresolved"
            or result.get("submission_started") is not True
            or result.get("platform_status")
            or claim.get("moderation_observation")
            or not claim.get("submission_guarded_at")
        ):
            return
        url = read_url(target=json.loads(row["payload"])["target"])
        rid = uuid.uuid5(uuid.NAMESPACE_URL, PREFIX + row["attempt_id"]).hex
        now = engine.clock()
        db.execute(SCHEMA)
        if not db.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (PREFIX + rid, item_id)
        ).rowcount:
            return
        db.execute(
            "INSERT INTO facebook_chrome_reads(id,account_id,executor_id,url,created_at,expires_at,state) "
            "VALUES(?,?,?,?,?,?,'queued')",
            (rid, CHROME_ACCOUNT, binding["executor_id"], url, now, now + 150),
        )
        Store.audit(
            db,
            "meta_browser.independent_read_queued",
            {"item_id": item_id, "read_id": rid},
            row["task_id"],
            now,
        )


def delayed_id(attempt_id):
    return uuid.uuid5(uuid.NAMESPACE_URL, PREFIX + attempt_id + ":settled").hex


def settle(engine, row, first_id):
    """A missing comment may still be indexing. Reserve one later read, never another submission."""
    import re

    from .meta_browser import MODERATION_LABELS

    if first_id != uuid.uuid5(uuid.NAMESPACE_URL, PREFIX + row["attempt_id"]).hex:
        return
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        current = db.execute(
            """SELECT i.result,i.payload,c.result claim_result,r.executor_id,r.url,r.result observation,r.created_at
               FROM items i JOIN meta_browser_claims c ON c.item_id=i.id
               JOIN facebook_chrome_reads r ON r.account_id=i.account_id
               WHERE i.id=? AND i.attempt_id=? AND i.account_id=? AND i.status='unknown'
               AND c.submission_started=1 AND r.id=? AND r.state='completed'""",
            (row["id"], row["attempt_id"], CHROME_ACCOUNT, first_id),
        ).fetchone()
        if not current:
            return
        claim, result, payload, observation = (
            json.loads(current[k]) for k in ("claim_result", "result", "payload", "observation")
        )
        guard = claim.get("submission_guarded_at")
        if (
            type(guard) not in (float, int)
            or not 0 <= now - guard < 240
            or claim.get("moderation_observation")
            or result.get("platform_status")
            or result.get("reason") != "MetaBrowserReceiptUnresolved"
            or result.get("submission_started") is not True
            or payload.get("action") != "comment"
            or not payload.get("text")
            or payload.get("target") != current["url"]
            or observation.get("account_id") != CHROME_ACCOUNT
            or observation.get("url") != current["url"]
            or observation.get("read_state") != "observed"
            or observation.get("interaction_skip")
            or observation.get("external_interactions") != 0
            or observation.get("interaction_blocked")
            or not observation.get("identity_observed_at")
            or not guard
            < current["created_at"]
            <= observation["identity_observed_at"]
            <= observation.get("observed_at", 0)
            <= now
        ):
            return
        text = "\n".join(
            [observation.get("body_excerpt", "")]
            + [a.get("text", "") for a in observation.get("articles", [])]
        )
        if (
            payload["text"] in text
            or any(label.casefold() in text.casefold() for label in MODERATION_LABELS)
            or re.search(
                r"審核|审核|pending (?:admin |group )?(?:approval|review)|awaiting approval|受限|禁言",
                text,
                re.I,
            )
        ):
            return
        rid = delayed_id(row["attempt_id"])
        if not db.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (PREFIX + rid, row["id"])
        ).rowcount:
            return
        due = max(now + 15, guard + 240)
        db.execute(
            "INSERT INTO facebook_chrome_reads(id,account_id,executor_id,url,created_at,expires_at,state) "
            "VALUES(?,?,?,?,?,?,'queued')",
            (rid, CHROME_ACCOUNT, current["executor_id"], current["url"], due, due + 150),
        )
        Store.audit(
            db,
            "meta_browser.independent_read_deferred",
            {"item_id": row["id"], "read_id": rid, "due_at": due},
            row["task_id"],
            now,
        )


def finish(engine, browser, rid):
    from .core import Conflict

    row = engine.store.one(
        """SELECT i.id,i.task_id,i.attempt_id,c.owner FROM meta m
           JOIN items i ON i.id=m.value JOIN meta_browser_claims c ON c.item_id=i.id
           WHERE m.key=? AND i.account_id=? AND i.status='unknown' AND c.submission_started=1""",
        (PREFIX + rid, CHROME_ACCOUNT),
    )
    if (
        not row
        or not row["attempt_id"]
        or rid
        not in (
            uuid.uuid5(uuid.NAMESPACE_URL, PREFIX + row["attempt_id"]).hex,
            delayed_id(row["attempt_id"]),
        )
    ):
        return
    try:
        browser.result(row["id"], {"status": "confirmed", "facebook_read_id": rid}, row["owner"])
    except (Conflict, ValueError, KeyError, RuntimeError, TypeError, IndexError) as exc:
        # Never infer failure from incomplete evidence or retry a submission.
        engine.store.audit_best_effort(
            "meta_browser.independent_read_unresolved",
            {"item_id": row["id"], "read_id": rid, "error": type(exc).__name__},
            task_id=row["task_id"],
        )

        if isinstance(exc, Conflict) and rid != delayed_id(row["attempt_id"]):
            try:
                settle(engine, row, rid)
            except (ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as err:
                engine.store.audit_best_effort(
                    "meta_browser.independent_read_unavailable",
                    {"item_id": row["id"], "error": type(err).__name__},
                    task_id=row["task_id"],
                )
