"""Durable, read-only X discovery and conservative human/agent review.

No task, item, attempt, account permission or platform write is created here.
"""

import json
import re
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .aurax_hours import RULES as AURAX_RULES
from .aurax_hours import next_publish_at
from .aurax_x_discovery import query_plan, refill_query, review_hint, selection
from .core import Conflict
from .dispatcher import AccountBusy
from .local_release_control import outbound_blocker
from .promotion_links import historical_many, x_post_id
from .store import Store

SHORTFALL_CHECK_INTERVAL = 30 * 60
ACCOUNT_CHECK_INTERVAL = 30 * 60
ACCOUNT_BUSY_SCOPES = {None, "unknown", "account", "browser_resource", "leased_outbound_job"}
GROK_WEB = "grok_web"
GROK_TARGET_COUNT = AURAX_RULES["discovery"]["grok"]["target_count"]
GROK_ADDITIONAL_PRIORITIES = AURAX_RULES["discovery"]["grok"]["additional_priorities"]
REVIEW_FIELDS = ("post_detail", "contribution", "aurax_fit")

SCHEMA = """
CREATE TABLE IF NOT EXISTS x_discovery_batches (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, roles TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS x_discovery_audience (
 batch_id TEXT PRIMARY KEY REFERENCES x_discovery_batches(id), promotion_track TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS x_discovery_goals (
 batch_id TEXT PRIMARY KEY REFERENCES x_discovery_batches(id), target_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS x_discovery_expansion (
 batch_id TEXT PRIMARY KEY REFERENCES x_discovery_batches(id), enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS x_discovery_closed (
 batch_id TEXT PRIMARY KEY REFERENCES x_discovery_batches(id), closed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS x_discovery_priorities (
 batch_id TEXT NOT NULL, post_id TEXT NOT NULL, priority TEXT NOT NULL,
 PRIMARY KEY(batch_id,post_id)
);
CREATE TABLE IF NOT EXISTS x_discovery_queries (
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, role TEXT NOT NULL,
 account_id TEXT NOT NULL, query TEXT NOT NULL, topic_terms TEXT NOT NULL,
 signal_terms TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
 attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
 lease_until REAL NOT NULL DEFAULT 0, lease_token TEXT NOT NULL DEFAULT '', observed_count INTEGER NOT NULL DEFAULT 0,
 stop_reason TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}',
 FOREIGN KEY(batch_id) REFERENCES x_discovery_batches(id)
);
CREATE TABLE IF NOT EXISTS x_discovery_candidates (
 batch_id TEXT NOT NULL, post_id TEXT NOT NULL, source TEXT NOT NULL,
 topic_hits TEXT NOT NULL, signal_hits TEXT NOT NULL, query_ids TEXT NOT NULL,
 review_state TEXT NOT NULL DEFAULT 'pending', review_note TEXT NOT NULL DEFAULT '',
 context TEXT NOT NULL DEFAULT '', context_source TEXT NOT NULL DEFAULT '',
 context_evidence TEXT NOT NULL DEFAULT '{}',
 assigned_account_id TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL,
 PRIMARY KEY(batch_id,post_id), FOREIGN KEY(batch_id) REFERENCES x_discovery_batches(id)
);
CREATE TABLE IF NOT EXISTS x_discovery_reviews (
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, post_id TEXT NOT NULL,
 decision TEXT NOT NULL, note TEXT NOT NULL, context TEXT NOT NULL,
 context_source TEXT NOT NULL, account_id TEXT NOT NULL, created_at REAL NOT NULL
);
"""
SCHEMA_TABLES = frozenset(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA))


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _review_note(note, decision, reply_review):
    """Keep human observations separate from unverified search results in the existing audit log."""
    if reply_review is None:
        return note.strip()
    kinds = {"qualified": ("conversation", "recommendation"), "rejected": ("skip",)}
    if not isinstance(reply_review, dict) or reply_review.get("kind") not in kinds.get(
        decision, ()
    ):
        raise Conflict("DiscoveryReplyKindMismatch")
    record = {"kind": reply_review["kind"]}
    for key in REVIEW_FIELDS:
        value = reply_review.get(key)
        if not isinstance(value, str) or not value.strip():
            raise Conflict("DiscoveryReplyReviewRequired")
        record[key] = value.strip()
    return _json({"aurax_x_review": record, "note": note.strip()})


def _read_review_note(item):
    # Prior reviews used an unconstrained text field, including pasted JSON.
    raw = item["review_note"]
    if not raw.startswith('{"aurax_x_review":'):
        return
    try:
        saved = json.loads(raw)
    except ValueError:
        return
    record = saved.get("aurax_x_review")
    if (
        isinstance(record, dict)
        and record.get("kind") in ("conversation", "recommendation", "skip")
        and all(isinstance(record.get(k), str) for k in REVIEW_FIELDS)
        and isinstance(saved.get("note"), str)
    ):
        item["review_note"], item["reply_review"] = saved["note"], record


def _unavailable_x_accounts(db, now):
    return {
        row[0]
        for row in db.execute(
            "SELECT a.id FROM accounts a LEFT JOIN account_blocks b ON b.account_id=a.id "
            "WHERE a.platform='x' AND (a.disabled OR (b.state='active' AND (b.until_at IS NULL OR b.until_at>?)))",
            (now,),
        )
    }


def _check_discussion_owner(db, batch_id, post_id, source, account_id):
    discussion = source.get("conversation_id") or post_id
    assigned = db.execute(
        "SELECT batch_id,post_id,assigned_account_id FROM x_discovery_candidates "
        "WHERE assigned_account_id<>'' AND review_state IN ('qualified','needs_context') "
        "AND (post_id IN (?,?) OR json_extract(source,'$.conversation_id') IN (?,?))",
        (post_id, discussion, post_id, discussion),
    )
    if any(tuple(row) != (batch_id, post_id, account_id) for row in assigned):
        raise Conflict("DiscoveryDiscussionAlreadyAssigned")


PUNCTUATION = str.maketrans({"‐": "-", "‑": "-", "–": "-", "—": "-", "’": "'"})


def _matches(text, terms):
    text = unicodedata.normalize("NFKC", text).casefold().translate(PUNCTUATION)
    hits = []
    for term in terms:
        t = unicodedata.normalize("NFKC", str(term)).strip().casefold().translate(PUNCTUATION)
        if not t:
            continue
        pattern = r"[\s-]+".join(re.escape(word) for word in re.split(r"[\s-]+", t))
        if t[0].isascii() and t[0].isalnum():
            pattern = r"(?<![a-z0-9_])" + pattern
        if t[-1].isascii() and t[-1].isalnum():
            pattern += r"(?![a-z0-9_])"
        if re.search(pattern, text):
            hits.append(term)
    return hits


def _ensure(db):
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)


@contextmanager
def _read_snapshot(engine):
    with engine.store.connect() as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if SCHEMA_TABLES <= tables:
            yield db
            return
    # Initialize legacy or empty stores once, outside the read snapshot.
    with engine.store.connect(write=True) as db:
        _ensure(db)
    with engine.store.connect() as db:
        db.execute("BEGIN")
        yield db


def _validate_queries(engine, queries):
    if not isinstance(queries, list) or not 1 <= len(queries) <= 60:
        raise Conflict("DiscoveryQueriesMustContain1To60Entries")
    for q in queries:
        if not isinstance(q, dict) or set(q) != {
            "account_id",
            "role",
            "query",
            "topic_terms",
            "signal_terms",
        }:
            raise Conflict("DiscoveryQueryInvalid")
        if (
            q["role"] not in {"official", "personal"}
            or not isinstance(q["query"], str)
            or not 1 <= len(q["query"].strip()) <= 1000
        ):
            raise Conflict("DiscoveryQueryInvalid")
        if any(
            not isinstance(q[k], list)
            or not 1 <= len(q[k]) <= 30
            or any(not isinstance(x, str) or not x.strip() or len(x) > 100 for x in q[k])
            for k in ("topic_terms", "signal_terms")
        ):
            raise Conflict("DiscoveryTermsInvalid")
        account = engine.account(q["account_id"])
        if account["platform"] != "x" or account["mode"] != "live" or account.get("disabled"):
            raise Conflict("DiscoveryLiveXAccountRequired")


def _insert_query(db, batch, q):
    query_id = "xq-" + uuid.uuid4().hex
    db.execute(
        "INSERT INTO x_discovery_queries(id,batch_id,role,account_id,query,topic_terms,signal_terms) VALUES(?,?,?,?,?,?,?)",
        (
            query_id,
            batch,
            q["role"],
            q["account_id"],
            q["query"].strip(),
            _json(q["topic_terms"]),
            _json(q["signal_terms"]),
        ),
    )
    return query_id


def create(
    engine, name, queries, roles, *, promotion_track=None, target_count=None, auto_expand=False
):
    if not isinstance(name, str) or not name.strip() or len(name) > 160:
        raise Conflict("DiscoveryBatchNameRequired")
    if (
        not isinstance(roles, dict)
        or set(roles) != {"official", "personal"}
        or any(not isinstance(v, list) or not v for v in roles.values())
    ):
        raise Conflict("DiscoveryAccountRolesRequired")
    if len(set(roles["official"] + roles["personal"])) != len(
        roles["official"] + roles["personal"]
    ):
        raise Conflict("DiscoveryAccountRoleOverlap")
    for account_id in roles["official"] + roles["personal"]:
        account = engine.account(account_id)
        if account["platform"] != "x" or account["mode"] != "live" or account.get("disabled"):
            raise Conflict("DiscoveryLiveXAccountRequired")
    if target_count is not None and (
        not promotion_track or type(target_count) is not int or not 1 <= target_count <= 2**31 - 1
    ):
        raise Conflict("InvalidAuraXDiscoveryTarget")
    _validate_queries(engine, queries)
    batch = "XD-" + uuid.uuid4().hex[:16].upper()
    with engine.store.connect(write=True) as db:
        _ensure(db)
        db.execute(
            "INSERT INTO x_discovery_batches VALUES(?,?,?,?)",
            (batch, name.strip(), _json(roles), engine.clock()),
        )
        if promotion_track is not None:
            if promotion_track not in AURAX_RULES["tracks"]:
                raise Conflict("UnknownAuraXPromotionTrack")
            db.execute("INSERT INTO x_discovery_audience VALUES(?,?)", (batch, promotion_track))
            db.execute("INSERT INTO x_discovery_expansion VALUES(?,?)", (batch, int(auto_expand)))
            db.execute(
                "INSERT INTO x_discovery_goals VALUES(?,?)",
                (batch, target_count or AURAX_RULES["discovery"]["default_shortlist_size"]),
            )
        for q in queries:
            _insert_query(db, batch, q)
    return get(engine, batch)


def extend(engine, batch_id, queries, *, replace_query_id=None):
    """Append variants and optionally replace one unattempted query in place."""
    _validate_queries(engine, queries)
    with engine.store.connect(write=True) as db:
        _ensure(db)
        row = db.execute(
            "SELECT b.roles FROM x_discovery_batches b JOIN x_discovery_audience a "
            "ON a.batch_id=b.id WHERE b.id=?",
            (batch_id,),
        ).fetchone()
        if not row:
            raise Conflict("AuraXDiscoveryBatchRequired")
        if _closed(db, batch_id):
            raise Conflict("DiscoveryBatchClosed")
        if db.execute(
            "SELECT 1 FROM x_discovery_queries WHERE batch_id=? AND query=?", (batch_id, GROK_WEB)
        ).fetchone():
            raise Conflict("GrokDiscoveryNeedsNewWebResults")
        roles = json.loads(row[0])
        known = {
            (r, " ".join(q.casefold().split()))
            for r, q in db.execute(
                "SELECT role,query FROM x_discovery_queries WHERE batch_id=? AND id IS NOT ?",
                (batch_id, replace_query_id),
            )
        }
        for q in queries:
            if q["account_id"] not in roles[q["role"]]:
                raise Conflict("DiscoveryAccountRoleMismatch")
        if replace_query_id is not None:
            replacement, *queries = queries
            key = (replacement["role"], " ".join(replacement["query"].casefold().split()))
            if key in known:
                raise Conflict("DiscoveryReplacementAlreadyExists")
            updated = db.execute(
                "UPDATE x_discovery_queries SET query=?,topic_terms=?,signal_terms=? "
                "WHERE batch_id=? AND id=? AND role=? AND account_id=? AND state='queued' AND attempts=0",
                (
                    replacement["query"].strip(),
                    _json(replacement["topic_terms"]),
                    _json(replacement["signal_terms"]),
                    batch_id,
                    replace_query_id,
                    replacement["role"],
                    replacement["account_id"],
                ),
            )
            if not updated.rowcount:
                raise Conflict("DiscoveryReplacementRequiresUnattemptedQueryWithSameReader")
            known.add(key)
        for q in queries:
            key = (q["role"], " ".join(q["query"].casefold().split()))
            if key not in known:
                _insert_query(db, batch_id, q)
                known.add(key)
    return get(engine, batch_id)


def _history(db, post_id):
    from .promotion_links import historical

    return historical(db, post_id)


def _closed(db, batch_id):
    return db.execute(
        "SELECT closed_at FROM x_discovery_closed WHERE batch_id=?", (batch_id,)
    ).fetchone()


def close(engine, batch_id):
    """Withdraw remaining discovery work, preserving every observation and review."""
    with engine.store.connect(write=True) as db:
        _ensure(db)
        if not db.execute("SELECT 1 FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone():
            raise Conflict("DiscoveryBatchNotFound")
        db.execute(
            "INSERT OR IGNORE INTO x_discovery_closed VALUES(?,?)", (batch_id, engine.clock())
        )
        db.execute(
            "UPDATE x_discovery_queries SET state='cancelled',lease_until=0,lease_token='',retry_at=0 "
            "WHERE batch_id=? AND state IN ('queued','retry','running')",
            (batch_id,),
        )
    return {"batch_id": batch_id, "state": "closed"}


def _can_expand(db, batch_id, track):
    setting = db.execute(
        "SELECT enabled FROM x_discovery_expansion WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if setting is not None:
        return bool(setting[0])
    # The standard template in earlier releases had a fixed title and four official seed queries.
    name = db.execute("SELECT name FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone()[0]
    if name != "AuraX X · " + track:
        return False
    official = {
        row[0]
        for row in db.execute(
            "SELECT query FROM x_discovery_queries WHERE batch_id=? AND role='official'",
            (batch_id,),
        )
    }
    return set(AURAX_RULES["tracks"][track]["queries"][:4]).issubset(official)


def discovery_opens_at(at, track):
    if not track:
        return at
    return next_publish_at(
        at, {"project_id": "aurax", "promotion_track": track}, quiet_only=track != "realtime"
    )


def _reusable_queries(view):
    return [
        q
        for q in view["queries"]
        if q["state"] == "finished"
        and q["detail"].get("read_state") in {"ok", "complete", "partial"}
    ]


def shortfall_check_at(view, goal, now):
    shortlist = view.get("shortlist")
    if not goal or not goal["enabled"] or not shortlist or view["batch"]["closed_at"] is not None:
        return None
    if any(q["state"] != "finished" for q in view["queries"]) or not _reusable_queries(view):
        return None
    pending = sum(c["priority_hint"] in {"P0", "P1"} for c in shortlist["review_next"])
    if shortlist["high_priority_shortfall"] <= pending:
        return None
    last_read = max((q["detail"].get("finished_at", 0) for q in view["queries"]), default=0)
    due = max(goal["updated_at"], last_read) + SHORTFALL_CHECK_INTERVAL
    return discovery_opens_at(max(now, due), view["batch"]["promotion_track"])


def _waiting_for_account(state, reason, scope):
    return (
        state == "blocked"
        and reason == "AccountOutboundBlocked"
        or state == "retry"
        and reason == "AccountBusy"
        and scope in ACCOUNT_BUSY_SCOPES
    )


def account_checks(queries):
    """Keep queries for the same reader together while waiting for outbound access."""
    checks = {}
    for query in queries:
        detail = query["detail"]
        if not _waiting_for_account(
            query["state"], query["stop_reason"], detail.get("holder_scope")
        ):
            continue
        # Older rows saved the completion time or a short retry in retry_at.
        due = max(
            query["retry_at"], detail.get("finished_at", query["retry_at"]) + ACCOUNT_CHECK_INTERVAL
        )
        account_id = query["account_id"]
        checks[account_id] = max(checks.get(account_id, 0), due)
    return checks


def _query_detail(row):
    query = dict(row)
    query["detail"] = json.loads(query["detail"])
    return query


def step(
    engine,
    batch_id,
    *,
    timeout_seconds=None,
    query_id=None,
    background_only=False,
    recover_shortfall=False,
    recover_account=False,
):
    if timeout_seconds is not None and (
        type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120
    ):
        raise Conflict("DiscoveryTimeoutInvalid")
    with engine.store.connect(write=True) as db:
        now = engine.clock()
        _ensure(db)
        if not db.execute("SELECT 1 FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone():
            raise Conflict("DiscoveryBatchNotFound")
        if _closed(db, batch_id):
            return {"state": "closed", "batch_id": batch_id}
        if background_only or recover_shortfall or recover_account:
            goal = db.execute(
                "SELECT * FROM discovery_settings WHERE batch_id=? AND enabled=1", (batch_id,)
            ).fetchone()
            if not goal:
                return {"state": "paused", "batch_id": batch_id, "reason": "discovery_goal_paused"}
            if blocker := outbound_blocker(db):
                return {"state": "waiting", "reason": blocker}
        audience = db.execute(
            "SELECT promotion_track FROM x_discovery_audience WHERE batch_id=?", (batch_id,)
        ).fetchone()
        if timeout_seconds is None:
            timeout_seconds = 75 if audience else 45
        lookback = AURAX_RULES["tracks"][audience[0]]["lookback_hours"] if audience else 168
        if audience and audience[0] == "realtime":
            lookback = AURAX_RULES["discovery"]["recent_high_relevance_hours"]
        if audience and (
            audience[0] == "realtime" or background_only or recover_shortfall or recover_account
        ):
            opening = discovery_opens_at(now, audience[0])
            if opening > now:
                reason = (
                    "aurax_realtime_discovery_window"
                    if audience[0] == "realtime"
                    else "aurax_discovery_quiet_hours"
                )
                return {"state": "waiting", "reason": reason, "retry_at": opening}
        db.execute(
            "UPDATE x_discovery_queries SET state='retry',lease_until=0,lease_token='',stop_reason='worker_interrupted' WHERE batch_id=? AND state='running' AND lease_until<?",
            (batch_id, now),
        )
        # The automatic pump stays serial, but an explicitly selected query can
        # run concurrently with other accounts. Account and browser-resource
        # lanes still arbitrate any shared login or physical browser.
        if query_id is None:
            running = db.execute(
                "SELECT MIN(lease_until) FROM x_discovery_queries WHERE batch_id=? AND state='running'",
                (batch_id,),
            ).fetchone()[0]
            if running is not None:
                return {"state": "waiting", "reason": "batch_running", "retry_at": running}
        checks = {}
        queries = []
        if audience and (background_only or recover_account):
            queries = [
                _query_detail(q)
                for q in db.execute(
                    "SELECT * FROM x_discovery_queries WHERE batch_id=? AND state IN ('retry','blocked') ORDER BY retry_at,rowid",
                    (batch_id,),
                )
            ]
            checks = account_checks(queries)
        if recover_account:
            due_accounts = {account_id for account_id, due in checks.items() if due <= now}
            selected = next(
                (
                    q
                    for q in queries
                    if q["account_id"] in due_accounts
                    and _waiting_for_account(
                        q["state"], q["stop_reason"], q["detail"].get("holder_scope")
                    )
                ),
                None,
            )
            if not selected:
                return {"state": "idle", "reason": "account_check_not_due"}
            row = db.execute(
                "SELECT * FROM x_discovery_queries WHERE id=?", (selected["id"],)
            ).fetchone()
            Store.audit(
                db,
                "discovery.account_rechecked",
                {
                    "batch_id": batch_id,
                    "query_id": row["id"],
                    "account_id": row["account_id"],
                    "reason": row["stop_reason"],
                },
                now=now,
            )
        elif recover_shortfall:
            view = _batch_view(engine, db, batch_id)
            recovery_at = shortfall_check_at(view, goal, now)
            if recovery_at is None or recovery_at > now:
                return {"state": "idle", "reason": "shortfall_check_not_due"}
            new = (
                refill_query(view["batch"], view["queries"], view["candidates"])
                if view["batch"]["auto_expand"]
                else None
            )
            if new:
                selected_id = _insert_query(db, batch_id, new)
            else:
                selected_id = min(
                    _reusable_queries(view), key=lambda q: (q["attempts"], -q["observed_count"])
                )["id"]
            row = db.execute(
                "SELECT * FROM x_discovery_queries WHERE id=?", (selected_id,)
            ).fetchone()
            Store.audit(
                db,
                "discovery.shortfall_check",
                {
                    "batch_id": batch_id,
                    "query_id": selected_id,
                    "remaining": view["shortlist"]["high_priority_shortfall"],
                },
                now=now,
            )
        elif query_id is None:
            due_rows = db.execute(
                "SELECT * FROM x_discovery_queries WHERE batch_id=? AND state IN ('queued','retry') "
                "AND retry_at<=? ORDER BY attempts, rowid",
                (batch_id, now),
            ).fetchall()
            row = next((q for q in due_rows if q["account_id"] not in checks), None)
            if (
                audience
                and not checks
                and (row is None or row["attempts"] > 0)
                and _can_expand(db, batch_id, audience[0])
            ):
                view = _batch_view(engine, db, batch_id)
                shortlist = view["shortlist"]
                if shortlist["high_priority_shortfall"] == 0:
                    return {"state": "ready", "shortlist": shortlist}
                if any(q["state"] == "finished" for q in view["queries"]):
                    new = refill_query(view["batch"], view["queries"], view["candidates"])
                    if new is not None:
                        added = _insert_query(db, batch_id, new)
                        row = db.execute(
                            "SELECT * FROM x_discovery_queries WHERE id=?", (added,)
                        ).fetchone()
                    elif row is None and not shortlist["queries_by_state"].get("retry"):
                        return {"state": shortlist["next_step"], "shortlist": shortlist}
                elif row is None and all(q["state"] == "blocked" for q in view["queries"]):
                    return {
                        "state": "blocked",
                        "reason": "no_readable_query",
                        "shortlist": shortlist,
                    }
        else:
            row = db.execute(
                "SELECT * FROM x_discovery_queries WHERE batch_id=? AND id=?", (batch_id, query_id)
            ).fetchone()
            if row is None:
                raise Conflict("DiscoveryQueryNotFoundInBatch")
            if row["state"] not in {"queued", "retry"}:
                return {"state": "idle", "reason": "query_already_processed", "query_id": query_id}
            if row["retry_at"] > now:
                return {
                    "state": "waiting",
                    "reason": "query_backoff",
                    "query_id": query_id,
                    "retry_at": row["retry_at"],
                }
            running = db.execute(
                "SELECT MIN(lease_until) FROM x_discovery_queries WHERE batch_id=? AND account_id=? AND state='running'",
                (batch_id, row["account_id"]),
            ).fetchone()[0]
            if running is not None:
                return {
                    "state": "waiting",
                    "reason": "account_query_running",
                    "query_id": query_id,
                    "retry_at": running,
                }
        if not row:
            retry_at = db.execute(
                "SELECT MIN(retry_at) FROM x_discovery_queries WHERE batch_id=? AND state='retry'",
                (batch_id,),
            ).fetchone()[0]
            if audience and retry_at is not None:
                return {"state": "waiting", "reason": "query_backoff", "retry_at": retry_at}
            return {"state": "idle", "reason": "no_due_query"}
        job = dict(row)
        token = uuid.uuid4().hex
        db.execute(
            "UPDATE x_discovery_queries SET state='running',attempts=attempts+1,lease_until=?,lease_token=? WHERE id=?",
            (now + timeout_seconds + 90, token, job["id"]),
        )
    try:
        result = engine.search_x_content(
            job["account_id"],
            job["query"],
            lookback_hours=lookback,
            timeout_seconds=timeout_seconds,
            max_results=100,
        )
    except AccountBusy as busy:
        result = {
            "read_state": "busy",
            "reason": busy.safe_code,
            "holder_scope": busy.scope,
            "candidates": [],
        }
    except Exception as exc:
        result = {
            "read_state": "error",
            "reason": getattr(exc, "safe_code", type(exc).__name__),
            "candidates": [],
        }
    state = result.get("read_state") or "unobservable"
    reason = result.get("reason") or state
    diagnostics = result.get("search_diagnostics") or {}
    observed_empty = (
        state in {"partial", "ok", "complete"}
        and reason == "browser_results_not_observable"
        and diagnostics.get("primary_column_present") is True
        and diagnostics.get("empty_message_visible") is True
        and not diagnostics.get("error_message_visible")
        and not diagnostics.get("retry_visible")
    )
    retry = (
        state != "blocked"
        and not observed_empty
        and (
            state
            in {
                "busy",
                "timeout",
                "network_error",
                "unobservable",
                "unavailable",
                "failed",
                "budget_exhausted",
                "error",
                "rate_limited",
            }
            or reason == "browser_results_not_observable"
            or (not result.get("candidates") and str(reason).endswith("Unavailable"))
        )
    )
    if observed_empty:
        reason = "visible_no_results"
    if state == "blocked":
        query_state = "blocked"
    else:
        query_state = "retry" if retry else "finished"
    # Rate limits stay in the engine; this queue never clears or circumvents them.
    delay = max(60, int(result.get("retry_after_seconds") or 60)) if retry else 0
    account_wait = audience and _waiting_for_account(
        query_state, reason, result.get("holder_scope")
    )
    if account_wait:
        delay = max(delay, ACCOUNT_CHECK_INTERVAL)
    with engine.store.connect(write=True) as db:
        current = db.execute(
            "SELECT state,lease_token FROM x_discovery_queries WHERE id=?", (job["id"],)
        ).fetchone()
        if not current or current["state"] != "running" or current["lease_token"] != token:
            return {"state": "superseded", "query_id": job["id"]}
        for candidate in result.get("candidates", []):
            post_id = str(candidate.get("id", ""))
            if not re.fullmatch(r"[0-9]{1,25}", post_id):
                continue
            text = str(candidate.get("text", ""))
            if not text.strip() or candidate.get("url") != "https://x.com/i/web/status/" + post_id:
                continue
            old = db.execute(
                "SELECT * FROM x_discovery_candidates WHERE batch_id=? AND post_id=?",
                (batch_id, post_id),
            ).fetchone()
            topics = set(json.loads(old["topic_hits"])) if old else set()
            signals = set(json.loads(old["signal_hits"])) if old else set()
            queries = set(json.loads(old["query_ids"])) if old else set()
            topics.update(_matches(text, json.loads(job["topic_terms"])))
            signals.update(_matches(text, json.loads(job["signal_terms"])))
            queries.add(job["id"])
            if old:
                db.execute(
                    "UPDATE x_discovery_candidates SET topic_hits=?,signal_hits=?,query_ids=?,updated_at=? WHERE batch_id=? AND post_id=?",
                    (
                        _json(sorted(topics)),
                        _json(sorted(signals)),
                        _json(sorted(queries)),
                        engine.clock(),
                        batch_id,
                        post_id,
                    ),
                )
            else:
                db.execute(
                    "INSERT INTO x_discovery_candidates(batch_id,post_id,source,topic_hits,signal_hits,query_ids,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (
                        batch_id,
                        post_id,
                        _json(candidate),
                        _json(sorted(topics)),
                        _json(sorted(signals)),
                        _json(sorted(queries)),
                        engine.clock(),
                    ),
                )
        finished_at = engine.clock()
        detail = {
            k: result.get(k)
            for k in (
                "read_state",
                "coverage_complete",
                "read_page_complete",
                "scan_rounds",
                "scan_stop_reason",
                "retry_after_seconds",
                "read_failure_step",
                "holder_scope",
                "search_diagnostics",
            )
        }
        detail["finished_at"] = finished_at
        db.execute(
            "UPDATE x_discovery_queries SET state=?,retry_at=?,lease_until=0,lease_token='',observed_count=?,stop_reason=?,detail=? WHERE id=? AND state='running' AND lease_token=?",
            (
                query_state,
                finished_at + delay,
                len(result.get("candidates", [])),
                str(reason),
                _json(detail),
                job["id"],
                token,
            ),
        )
    response = {
        "state": query_state,
        "query_id": job["id"],
        "reason": reason,
        "retry_at": finished_at + delay if retry or account_wait else None,
        "observed_count": len(result.get("candidates", [])),
        "coverage_complete": False,
    }
    if audience:
        response["shortlist"] = get(engine, batch_id, summary_only=True)["shortlist"]
    return response


def get(engine, batch_id, *, summary_only=False):
    with _read_snapshot(engine) as db:
        return _batch_view(engine, db, batch_id, summary_only=summary_only)


def _batch_view(engine, db, batch_id, *, summary_only=False):
    batch = db.execute("SELECT * FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone()
    if not batch:
        raise Conflict("DiscoveryBatchNotFound")
    roles = json.loads(batch["roles"])
    queries = []
    for row in db.execute(
        "SELECT * FROM x_discovery_queries WHERE batch_id=? ORDER BY rowid", (batch_id,)
    ):
        q = _query_detail(row)
        for k in ("topic_terms", "signal_terms"):
            q[k] = json.loads(q[k])
        queries.append(q)
    candidates = []
    query_map = {q["id"]: q for q in queries}
    rows = db.execute(
        "SELECT c.*,p.priority FROM x_discovery_candidates c LEFT JOIN x_discovery_priorities p "
        "ON p.batch_id=c.batch_id AND p.post_id=c.post_id WHERE c.batch_id=? ORDER BY c.updated_at DESC",
        (batch_id,),
    ).fetchall()
    history = historical_many(db, (row["post_id"] for row in rows))
    unavailable = _unavailable_x_accounts(db, engine.clock())
    for row in rows:
        item = dict(row)
        for k in ("source", "topic_hits", "signal_hits", "query_ids", "context_evidence"):
            item[k] = json.loads(item[k])
        item["history"] = history[item["post_id"]]
        source_text = str(item["source"].get("text", ""))
        matches = []
        for query_id in item["query_ids"]:
            q = query_map.get(query_id)
            if (
                q
                and _matches(source_text, q["topic_terms"])
                and _matches(source_text, q["signal_terms"])
            ):
                matches.append(q["role"])
        if item["source"].get("discovery_source") == GROK_WEB:
            matches = [role for role, accounts in roles.items() if set(accounts) - unavailable]
            _read_review_note(item)
        item["matching_roles"] = sorted(set(matches))
        item["quality_status"] = "needs_review" if matches else "missing_required_signal"
        item["assignment_ready"] = item["review_state"] == "qualified" and not any(
            h["blocks_new_interaction"] for h in item["history"]
        )
        if item["source"].get("discovery_source") == GROK_WEB and (
            not matches or item["assigned_account_id"] in unavailable
        ):
            item["quality_status"] = "account_unavailable"
            item["assignment_ready"] = False
        if item["review_state"] == "qualified" and item["priority"] is None:
            item["priority"] = "P2"
            item["priority_source"] = "previously_qualified_without_tier"
        candidates.append(item)
    info = dict(batch)
    closed = _closed(db, batch_id)
    info["closed_at"] = closed[0] if closed else None
    info["roles"] = roles
    audience = db.execute(
        "SELECT promotion_track FROM x_discovery_audience WHERE batch_id=?", (batch_id,)
    ).fetchone()
    result = {
        "batch": info,
        "queries": queries,
        "candidates": candidates,
        "coverage_complete": False,
    }
    if audience:
        info["promotion_track"] = audience[0]
        info["lookback_hours"] = AURAX_RULES["tracks"][audience[0]]["lookback_hours"]
        goal = db.execute(
            "SELECT target_count FROM discovery_settings WHERE batch_id=? UNION ALL "
            "SELECT target_count FROM x_discovery_goals WHERE batch_id=? LIMIT 1",
            (batch_id, batch_id),
        ).fetchone()
        info["project_id"] = "aurax"
        info["target_count"] = (
            goal[0] if goal else AURAX_RULES["discovery"]["default_shortlist_size"]
        )
        info["auto_expand"] = _can_expand(db, batch_id, audience[0])
        discovery_lookback = (
            AURAX_RULES["discovery"]["recent_high_relevance_hours"]
            if audience[0] == "realtime"
            else info["lookback_hours"]
        )
        info["discovery_lookback_hours"] = discovery_lookback
        result["shortlist"] = selection(
            candidates,
            queries,
            info["target_count"],
            engine.clock(),
            info["lookback_hours"],
            discovery_lookback_hours=discovery_lookback,
            grok=any(
                q["query"] == GROK_WEB and q["detail"].get("read_state") == "imported"
                for q in queries
            ),
        )
        if (
            info["auto_expand"]
            and result["shortlist"]["next_step"] == "expand_queries"
            and refill_query(info, queries, candidates)
        ):
            result["shortlist"]["next_step"] = "continue_with_new_queries"
        if closed:
            result["shortlist"]["next_step"] = "closed"
    if summary_only:
        result.pop("candidates")
        result["queries"] = [
            {
                key: q[key]
                for key in (
                    "id",
                    "account_id",
                    "query",
                    "state",
                    "observed_count",
                    "stop_reason",
                    "retry_at",
                )
            }
            for q in queries
        ]
    return result


def review(
    engine,
    batch_id,
    post_id,
    *,
    decision,
    note,
    context,
    context_source,
    account_id="",
    priority=None,
    reply_review=None,
):
    if (
        decision not in {"qualified", "rejected", "needs_context"}
        or not isinstance(note, str)
        or not note.strip()
    ):
        raise Conflict("DiscoveryReviewRequired")
    if priority is not None and (
        decision != "qualified"
        or priority
        not in (AURAX_RULES["discovery"]["priorities"].keys() | GROK_ADDITIONAL_PRIORITIES.keys())
    ):
        raise Conflict("InvalidDiscoveryReviewPriority")
    if account_id:
        account = engine.account(account_id)
        if account["platform"] != "x" or account["mode"] != "live" or account.get("disabled"):
            raise Conflict("DiscoveryLiveXAccountRequired")
    with engine.store.connect(write=True) as db:
        _ensure(db)
        row = db.execute(
            "SELECT * FROM x_discovery_candidates WHERE batch_id=? AND post_id=?",
            (batch_id, post_id),
        ).fetchone()
        if not row:
            raise Conflict("DiscoveryCandidateNotFound")
        source = json.loads(row["source"])
        grok = source.get("discovery_source") == GROK_WEB
        if not grok and reply_review is not None:
            raise Conflict("DiscoveryReplyReviewOnlyForImportedX")
        if grok and decision == "qualified":
            if account_id in _unavailable_x_accounts(db, engine.clock()):
                raise Conflict("DiscoveryAccountBlocked")
            if reply_review is None:
                raise Conflict("DiscoveryReplyReviewRequired")
        note = _review_note(note, decision, reply_review)
        if priority in GROK_ADDITIONAL_PRIORITIES and not grok:
            raise Conflict("InvalidDiscoveryReviewPriority")
        if decision == "qualified":
            if not context.strip() or not context_source.strip():
                raise Conflict("DiscoveryContextReviewRequired")
            evidence = json.loads(row["context_evidence"])
            if (
                evidence.get("target_visible") is not True
                or evidence.get("context_target") != post_id
            ):
                raise Conflict("DiscoveryContextObservationRequired")
            u = urlparse(context_source.strip())
            if (
                u.scheme != "https"
                or u.hostname not in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
                or not re.fullmatch(r"/(?:[A-Za-z0-9_]+/status|i/web/status)/[0-9]{1,25}", u.path)
            ):
                raise Conflict("DiscoveryContextSourceInvalid")
            observed = evidence.get("posts", [])
            cited = next(
                (
                    p
                    for p in observed
                    if p.get("url") == context_source.strip()
                    and context.strip() in str(p.get("text", ""))
                ),
                None,
            )
            if cited is None:
                raise Conflict("DiscoveryContextNotObserved")
            if any(h["blocks_new_interaction"] for h in _history(db, post_id)):
                raise Conflict("DiscoveryPriorInteractionReviewRequired")
            if not account_id:
                raise Conflict("DiscoveryAssignmentRequired")
            roles = json.loads(
                db.execute(
                    "SELECT roles FROM x_discovery_batches WHERE id=?", (batch_id,)
                ).fetchone()[0]
            )
            target = next(p for p in observed if p.get("id") == post_id)
            # A reviewer can substantiate a reserve discussion from the exact post even
            # when its author did not use one of the search intent phrases.
            audience = (
                db.execute(
                    "SELECT 1 FROM x_discovery_audience WHERE batch_id=?", (batch_id,)
                ).fetchone()
                is not None
            )
            reserve = audience and priority == "P2" and cited["id"] == post_id
            # A preceding statement by the same creator can identify the subject.
            same_creator_context = (
                cited["id"] != post_id
                and target.get("author_id")
                and str(target["author_id"]).casefold()
                == str(cited.get("author_id", "")).casefold()
                and 0 < (cited.get("source_event_at") or 0) < (target.get("source_event_at") or 0)
            )
            observed_need = audience and review_hint(
                target["text"], thread_context=cited["text"] if same_creator_context else ""
            ) in {"P0", "P1"}
            eligible = []
            for query_id in json.loads(row["query_ids"]):
                q = db.execute(
                    "SELECT role,topic_terms,signal_terms FROM x_discovery_queries WHERE id=?",
                    (query_id,),
                ).fetchone()
                if q and (
                    observed_need
                    or (
                        _matches(target["text"], json.loads(q["topic_terms"]))
                        and (reserve or _matches(target["text"], json.loads(q["signal_terms"])))
                    )
                ):
                    eligible.append(q["role"])
            if grok:
                _check_discussion_owner(db, batch_id, post_id, source, account_id)
                eligible = list(roles)
            if not eligible:
                raise Conflict("DiscoveryTopicAndSignalRequired")
            if not any(account_id in roles[role] for role in eligible):
                raise Conflict("DiscoveryAccountRoleMismatch")
        elif account_id:
            raise Conflict("DiscoveryAssignmentOnlyForQualified")
        db.execute(
            "DELETE FROM x_discovery_priorities WHERE batch_id=? AND post_id=?", (batch_id, post_id)
        )
        if priority:
            db.execute(
                "INSERT INTO x_discovery_priorities VALUES(?,?,?)", (batch_id, post_id, priority)
            )
        db.execute(
            "UPDATE x_discovery_candidates SET review_state=?,review_note=?,context=?,context_source=?,assigned_account_id=?,updated_at=? WHERE batch_id=? AND post_id=?",
            (
                decision,
                note.strip(),
                context.strip(),
                context_source.strip(),
                account_id,
                engine.clock(),
                batch_id,
                post_id,
            ),
        )
        db.execute(
            "INSERT INTO x_discovery_reviews VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "xr-" + uuid.uuid4().hex,
                batch_id,
                post_id,
                decision,
                note.strip(),
                context.strip(),
                context_source.strip(),
                account_id,
                engine.clock(),
            ),
        )
    return get(engine, batch_id)


def read_context(engine, batch_id, post_id, account_id, *, timeout_seconds=45, _recheck_token=None):
    from .x_reading import context

    if not isinstance(post_id, str) or not re.fullmatch(r"[0-9]{1,25}", post_id):
        raise Conflict("InvalidXContextTargetOrBudget")
    with _read_snapshot(engine) as db:
        if _closed(db, batch_id):
            raise Conflict("DiscoveryBatchClosed")
        row = db.execute(
            "SELECT * FROM x_discovery_candidates WHERE batch_id=? AND post_id=?",
            (batch_id, post_id),
        ).fetchone()
        batch = db.execute(
            "SELECT roles FROM x_discovery_batches WHERE id=?", (batch_id,)
        ).fetchone()
        if not row or not batch:
            raise Conflict("DiscoveryCandidateNotFound")
        if _recheck_token and (
            row["review_state"] != "needs_context"
            or json.loads(row["context_evidence"]).get("recheck_token") != _recheck_token
        ):
            raise Conflict("DiscoveryCandidateChangedDuringRead")
        roles = json.loads(batch["roles"])
        if account_id not in roles["official"] + roles["personal"]:
            raise Conflict("DiscoveryAccountRoleMismatch")
    source = json.loads(row["source"])
    try:
        result = context(
            engine,
            account_id,
            post_id,
            source_author=source.get("author_id"),
            timeout_seconds=timeout_seconds,
        )
    except AccountBusy as busy:
        result = {
            "read_state": "busy",
            "reason": busy.safe_code,
            "read_failure_step": "account_lane",
            "holder_scope": busy.scope,
            "holder_account_id": busy.holder_account_id,
            "holder_task_id": busy.holder_task_id,
        }
    evidence = {
        "context_target": post_id,
        "target_visible": result.get("target_visible") is True
        and result.get("read_state") in {"partial", "ok", "complete"},
        "context_complete": False,
        "read_state": result.get("read_state"),
        "observed_at": result.get("read_observed_at"),
        "account_id": account_id,
        "posts": result.get("candidates", []),
        "reason": result.get("reason"),
        "read_failure_step": result.get("read_failure_step"),
        "context_layout_diagnostics": result.get("context_layout_diagnostics", {}),
    }
    if result.get("holder_scope"):
        evidence.update(
            {key: result[key] for key in ("holder_scope", "holder_account_id", "holder_task_id")}
        )
    with engine.store.connect(write=True) as db:
        current = db.execute(
            "SELECT * FROM x_discovery_candidates WHERE batch_id=? AND post_id=?",
            (batch_id, post_id),
        ).fetchone()
        if _closed(db, batch_id) or current != row:
            raise Conflict("DiscoveryCandidateChangedDuringRead")
        previous = json.loads(row["context_evidence"])
        state = row["review_state"]
        approved = previous if state == "qualified" else previous.get("last_approved_context")
        state = "rejected" if state == "rejected" else "pending"
        if approved and row["assigned_account_id"]:
            if not evidence["target_visible"]:
                evidence["last_approved_context"] = approved
                state = "needs_context"
                if evidence["read_state"] in {
                    "busy",
                    "timeout",
                    "network_error",
                    "budget_exhausted",
                    "rate_limited",
                    "unobservable",
                    "unavailable",
                }:
                    failures = previous.get("context_retry_count", 0) + 1
                    delay = min(900, 60 * 2 ** min(failures - 1, 4))
                    evidence["context_retry_count"] = failures
                    evidence["context_retry_at"] = max(
                        engine.clock() + max(delay, result.get("retry_after_seconds") or 0),
                        result.get("account_retry_at") or 0,
                    )
            else:

                def thread_posts(observation):
                    return sorted(
                        (
                            str(p.get("id") or ""),
                            str(p.get("author_id") or ""),
                            str(p.get("url") or ""),
                            str(p.get("text") or ""),
                        )
                        for p in observation["posts"]
                    )

                if thread_posts(evidence) == thread_posts(approved) and not any(
                    h["blocks_new_interaction"] for h in _history(db, post_id)
                ):
                    state = "qualified"
        if row["review_state"] == "qualified" and state != "qualified":
            db.execute(
                "INSERT INTO x_discovery_reviews VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "xr-" + uuid.uuid4().hex,
                    batch_id,
                    post_id,
                    "invalidated",
                    "context requires recheck",
                    "",
                    "",
                    "",
                    engine.clock(),
                ),
            )
        if state == "pending" and row["assigned_account_id"]:
            db.execute(
                "DELETE FROM x_discovery_priorities WHERE batch_id=? AND post_id=?",
                (batch_id, post_id),
            )
        db.execute(
            "UPDATE x_discovery_candidates SET context_evidence=?,review_state=?,assigned_account_id=?,updated_at=? WHERE batch_id=? AND post_id=?",
            (
                _json(evidence),
                state,
                row["assigned_account_id"] if state in {"qualified", "needs_context"} else "",
                engine.clock(),
                batch_id,
                post_id,
            ),
        )
    return evidence


def aurax(
    engine,
    official_account_id,
    personal_account_ids,
    *,
    promotion_track="high_relevance",
    target_count=None,
):
    """Save a reusable track-specific search plan with its requested shortlist size."""
    if not isinstance(personal_account_ids, list) or not personal_account_ids:
        raise Conflict("DiscoveryAccountRolesRequired")
    if promotion_track not in AURAX_RULES["tracks"]:
        raise Conflict("UnknownAuraXPromotionTrack")
    return create(
        engine,
        "AuraX X · " + promotion_track,
        query_plan(promotion_track, official_account_id, personal_account_ids),
        {"official": [official_account_id], "personal": personal_account_ids},
        promotion_track=promotion_track,
        target_count=target_count,
        auto_expand=True,
    )


def _grok_observation(candidate, now):
    if not isinstance(candidate, dict):
        raise Conflict("GrokInvalidCandidate")
    url = candidate.get("target_url")
    post_id = x_post_id(url)
    parent = candidate.get("parent_url")
    parent_id = x_post_id(parent)
    round_number = candidate.get("round")
    priority_hint = candidate.get("priority_hint")
    lead_source = candidate.get("lead_source", "grok")
    if lead_source not in ("grok", "for_you"):
        raise Conflict("GrokInvalidCandidate")
    observations = {}
    for key in REVIEW_FIELDS:
        if key in candidate:
            value = candidate[key]
            if not isinstance(value, str) or len(value) > 2000:
                raise Conflict("GrokInvalidCandidate")
            observations[key] = value.strip()
    summary = candidate.get("summary")
    try:
        published = datetime.fromisoformat(candidate.get("published_at", ""))
        posted_at = published.timestamp() if published.tzinfo is not None else 0
    except (TypeError, ValueError, OSError, OverflowError):
        posted_at = 0
    if (
        not post_id
        or (parent and not parent_id)
        or post_id == parent_id
        or (
            round_number is not None
            and (type(round_number) is not int or round_number not in (1, 2, 3))
        )
        or (priority_hint is not None and priority_hint not in ("P0", "P1", "P2", "P3"))
        or not isinstance(summary, str)
        or not 1 <= len(summary.strip()) <= 2000
        or not 0 < posted_at <= now
    ):
        raise Conflict("GrokInvalidCandidate")
    path = urlparse(url).path.split("/")
    return {
        "id": post_id,
        "url": "https://x.com/i/web/status/" + post_id,
        "author_id": "@" + path[1] if path[2] == "status" else "",
        "source_event_at": posted_at,
        "text": summary.strip(),
        "discovery_source": GROK_WEB,
        "lead_source": lead_source,
        "unverified_observations": observations,
        "round": round_number,
        "priority_hint": priority_hint,
        "conversation_id": parent_id or post_id,
        "parent_url": parent or "",
    }


def aurax_grok(
    engine,
    official_account_id,
    personal_account_ids,
    *,
    promotion_track="high_relevance",
    target_count=None,
    candidates=None,
):
    """Prepare a Grok web cycle or store its leads for the existing exact-post review."""
    roles = {"official": [official_account_id], "personal": list(personal_account_ids)}
    accounts = roles["official"] + roles["personal"]
    if len(set(accounts)) != len(accounts):
        raise Conflict("DiscoveryAccountRoleOverlap")
    for account_id in accounts:
        account = engine.account(account_id)
        if account["platform"] != "x" or account["mode"] != "live" or account.get("disabled"):
            raise Conflict("DiscoveryLiveXAccountRequired")
    if promotion_track not in AURAX_RULES["tracks"]:
        raise Conflict("UnknownAuraXPromotionTrack")
    # Web search size and local import size are independent.
    if target_count is not None and (
        type(target_count) is not int
        or not 1 <= target_count <= (100 if candidates is None else GROK_TARGET_COUNT)
    ):
        raise Conflict("InvalidAuraXDiscoveryTarget")
    request_count = target_count or 100
    target_count = target_count or GROK_TARGET_COUNT
    now = engine.clock()
    observed = {}
    if candidates is not None:
        if not isinstance(candidates, list) or len(candidates) > GROK_TARGET_COUNT:
            raise Conflict("GrokDiscoveryRequiresAtMost20Candidates")
        for raw in candidates:
            post = _grok_observation(raw, now)
            previous = observed.get(post["id"])
            if previous is None or (post["round"] or 1) < (previous["round"] or 1):
                observed[post["id"]] = post
    with engine.store.connect(write=candidates is not None) as db:
        if candidates is not None:
            _ensure(db)
        known = {
            row[0]
            for row in db.execute(
                "SELECT event_id FROM promotion_item_links WHERE project_id='aurax' AND platform='x'"
            )
        }
        has_discovery = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='x_discovery_candidates'"
        ).fetchone()
        if has_discovery:
            known.update(
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT post_id FROM x_discovery_candidates WHERE json_extract(source,'$.discovery_source')=?",
                    (GROK_WEB,),
                )
            )
        if candidates is None:
            exclusions = "\n".join(
                "https://x.com/i/web/status/" + post_id for post_id in sorted(known)
            )
            prompt = (
                Path(__file__).with_name("grok_discovery_prompt.txt").read_text(encoding="utf-8")
            )
            prompt = prompt.replace("TARGET_COUNT: 100", f"TARGET_COUNT: {request_count}")
            return {
                "state": "grok_web_input_required",
                "url": "https://x.com/i/grok",
                "prompt": prompt.replace(
                    "[Paste additional previously found or already contacted target URLs here, if available.]",
                    exclusions or "No additional URLs are available.",
                ),
                "known_target_count": len(known),
                "target_count": request_count,
                "import_limit": GROK_TARGET_COUNT,
            }
        history = historical_many(db, observed)
        new_posts = [
            post
            for post_id, post in observed.items()
            if post_id not in known
            and not any(
                item["blocks_new_interaction"]
                or (
                    item["status"] == "not_attempted"
                    and item["task_state"] not in {"completed", "cancelled"}
                )
                for item in history[post_id]
            )
        ]
        duplicates = len(candidates) - len(new_posts)
        if not new_posts:
            return {
                "state": "no_new_candidates",
                "duplicates": duplicates,
                "external_interactions": 0,
            }
        batch = "XD-" + uuid.uuid4().hex[:16].upper()
        db.execute(
            "INSERT INTO x_discovery_batches VALUES(?,?,?,?)",
            (batch, "AuraX X · Grok", _json(roles), now),
        )
        db.execute("INSERT INTO x_discovery_audience VALUES(?,?)", (batch, promotion_track))
        db.execute("INSERT INTO x_discovery_expansion VALUES(?,0)", (batch,))
        db.execute("INSERT INTO x_discovery_goals VALUES(?,?)", (batch, target_count))
        source_query = _insert_query(
            db,
            batch,
            {
                "query": GROK_WEB,
                "role": "official",
                "account_id": official_account_id,
                "topic_terms": [],
                "signal_terms": [],
            },
        )
        db.execute(
            "UPDATE x_discovery_queries SET state='finished', observed_count=?, stop_reason=?, detail=? WHERE id=?",
            (
                len(new_posts),
                GROK_WEB,
                _json({"read_state": "imported", "finished_at": now}),
                source_query,
            ),
        )
        db.executemany(
            "INSERT INTO x_discovery_candidates(batch_id,post_id,source,topic_hits,signal_hits,query_ids,updated_at) "
            "VALUES(?,?,?,'[]','[]',?,?)",
            ((batch, post["id"], _json(post), _json([source_query]), now) for post in new_posts),
        )
        Store.audit(
            db,
            "discovery.grok_candidates_imported",
            {"batch_id": batch, "count": len(new_posts), "duplicates": duplicates},
            now=now,
        )
    return {
        "state": "pending_review",
        "imported": len(new_posts),
        "duplicates": duplicates,
        "external_interactions": 0,
        **get(engine, batch),
    }
