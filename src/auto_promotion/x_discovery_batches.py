"""Durable, read-only X discovery and conservative human/agent review.

No task, item, attempt, account permission or platform write is created here.
"""

import json
import re
import unicodedata
import uuid
from contextlib import contextmanager
from urllib.parse import urlparse

from .aurax_hours import RULES as AURAX_RULES, next_publish_at
from .aurax_x_discovery import query_plan, refill_query, selection
from .core import Conflict
from .dispatcher import AccountBusy
from .promotion_links import historical_many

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
        (query_id, batch, q["role"], q["account_id"], q["query"].strip(),
         _json(q["topic_terms"]), _json(q["signal_terms"])),
    )
    return query_id


def create(engine, name, queries, roles, *, promotion_track=None, target_count=None, auto_expand=False):
    if not isinstance(name, str) or not name.strip() or len(name) > 160:
        raise Conflict("DiscoveryBatchNameRequired")
    if (
        not isinstance(roles, dict)
        or set(roles) != {"official", "personal"}
        or any(not isinstance(v, list) or not v for v in roles.values())
    ):
        raise Conflict("DiscoveryAccountRolesRequired")
    if len(set(roles["official"] + roles["personal"])) != len(roles["official"] + roles["personal"]):
        raise Conflict("DiscoveryAccountRoleOverlap")
    for account_id in roles["official"] + roles["personal"]:
        account = engine.account(account_id)
        if account["platform"] != "x" or account["mode"] != "live" or account.get("disabled"):
            raise Conflict("DiscoveryLiveXAccountRequired")
    if target_count is not None and (not promotion_track or type(target_count) is not int or not 1 <= target_count <= 2**31 - 1):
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
            db.execute("INSERT INTO x_discovery_goals VALUES(?,?)",
                       (batch, target_count or AURAX_RULES["discovery"]["default_shortlist_size"]))
        for q in queries:
            _insert_query(db, batch, q)
    return get(engine, batch)


def extend(engine, batch_id, queries):
    """Append new search wording in the same scoped batch. A replay adds no jobs."""
    _validate_queries(engine, queries)
    with engine.store.connect(write=True) as db:
        _ensure(db)
        row = db.execute("SELECT b.roles FROM x_discovery_batches b JOIN x_discovery_audience a "
                         "ON a.batch_id=b.id WHERE b.id=?", (batch_id,)).fetchone()
        if not row:
            raise Conflict("AuraXDiscoveryBatchRequired")
        if _closed(db, batch_id):
            raise Conflict("DiscoveryBatchClosed")
        roles = json.loads(row[0])
        known = {(r, " ".join(q.casefold().split())) for r, q in db.execute(
            "SELECT role,query FROM x_discovery_queries WHERE batch_id=?", (batch_id,))}
        for q in queries:
            if q["account_id"] not in roles[q["role"]]:
                raise Conflict("DiscoveryAccountRoleMismatch")
            key = (q["role"], " ".join(q["query"].casefold().split()))
            if key not in known:
                _insert_query(db, batch_id, q)
                known.add(key)
    return get(engine, batch_id)


def _history(db, post_id):
    from .promotion_links import historical

    return historical(db, post_id)


def _closed(db, batch_id):
    return db.execute("SELECT closed_at FROM x_discovery_closed WHERE batch_id=?", (batch_id,)).fetchone()


def close(engine, batch_id):
    """Withdraw remaining discovery work, preserving every observation and review."""
    with engine.store.connect(write=True) as db:
        _ensure(db)
        if not db.execute("SELECT 1 FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone():
            raise Conflict("DiscoveryBatchNotFound")
        db.execute("INSERT OR IGNORE INTO x_discovery_closed VALUES(?,?)", (batch_id, engine.clock()))
        db.execute("UPDATE x_discovery_queries SET state='cancelled',lease_until=0,lease_token='',retry_at=0 "
                   "WHERE batch_id=? AND state IN ('queued','retry','running')", (batch_id,))
    return {"batch_id": batch_id, "state": "closed"}


def _can_expand(db, batch_id, track):
    setting = db.execute("SELECT enabled FROM x_discovery_expansion WHERE batch_id=?", (batch_id,)).fetchone()
    if setting is not None:
        return bool(setting[0])
    # The standard template in earlier releases had a fixed title and four official seed queries.
    name = db.execute("SELECT name FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone()[0]
    if name != "AuraX X · " + track:
        return False
    official = {row[0] for row in db.execute(
        "SELECT query FROM x_discovery_queries WHERE batch_id=? AND role='official'", (batch_id,))}
    return set(AURAX_RULES["tracks"][track]["queries"][:4]).issubset(official)


def step(engine, batch_id, *, timeout_seconds=None, query_id=None):
    if timeout_seconds is not None and (type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120):
        raise Conflict("DiscoveryTimeoutInvalid")
    now = engine.clock()
    with engine.store.connect(write=True) as db:
        _ensure(db)
        if not db.execute("SELECT 1 FROM x_discovery_batches WHERE id=?", (batch_id,)).fetchone():
            raise Conflict("DiscoveryBatchNotFound")
        if _closed(db, batch_id):
            return {"state": "closed", "batch_id": batch_id}
        audience = db.execute("SELECT promotion_track FROM x_discovery_audience WHERE batch_id=?", (batch_id,)).fetchone()
        if timeout_seconds is None:
            timeout_seconds = 75 if audience else 45
        lookback = AURAX_RULES["tracks"][audience[0]]["lookback_hours"] if audience else 168
        if audience and audience[0] == "realtime":
            opening = next_publish_at(now, {"project_id": "aurax", "promotion_track": "realtime"})
            if opening > now:
                return {"state": "waiting", "reason": "aurax_realtime_discovery_window", "retry_at": opening}
        db.execute(
            "UPDATE x_discovery_queries SET state='retry',lease_until=0,lease_token='',stop_reason='worker_interrupted' WHERE batch_id=? AND state='running' AND lease_until<?",
            (batch_id, now),
        )
        # Serialize a whole batch; a separate batch still uses existing account/resource lanes.
        running = db.execute(
            "SELECT lease_until FROM x_discovery_queries WHERE batch_id=? AND state='running'", (batch_id,)
        ).fetchone()
        if running:
            return {"state": "waiting", "reason": "batch_running", "retry_at": running[0]}
        if query_id is None:
            row = db.execute(
                "SELECT * FROM x_discovery_queries WHERE batch_id=? AND state IN ('queued','retry') "
                "AND retry_at<=? ORDER BY attempts, rowid LIMIT 1", (batch_id, now),
            ).fetchone()
            if audience and (row is None or row["attempts"] > 0) and _can_expand(db, batch_id, audience[0]):
                view = _batch_view(engine, db, batch_id)
                shortlist = view["shortlist"]
                if shortlist["high_priority_shortfall"] == 0:
                    return {"state": "ready", "shortlist": shortlist}
                if any(q["state"] == "finished" for q in view["queries"]):
                    new = refill_query(view["batch"], view["queries"], view["candidates"])
                    if new is not None:
                        added = _insert_query(db, batch_id, new)
                        row = db.execute("SELECT * FROM x_discovery_queries WHERE id=?", (added,)).fetchone()
                    elif row is None and not shortlist["queries_by_state"].get("retry"):
                        return {"state": shortlist["next_step"], "shortlist": shortlist}
                elif row is None and all(q["state"] == "blocked" for q in view["queries"]):
                    return {"state": "blocked", "reason": "no_readable_query", "shortlist": shortlist}
        else:
            row = db.execute("SELECT * FROM x_discovery_queries WHERE batch_id=? AND id=?",
                             (batch_id, query_id)).fetchone()
            if row is None:
                raise Conflict("DiscoveryQueryNotFoundInBatch")
            if row["state"] not in {"queued", "retry"}:
                return {"state": "idle", "reason": "query_already_processed", "query_id": query_id}
            if row["retry_at"] > now:
                return {"state": "waiting", "reason": "query_backoff", "query_id": query_id, "retry_at": row["retry_at"]}
        if not row:
            retry_at = db.execute("SELECT MIN(retry_at) FROM x_discovery_queries "
                                  "WHERE batch_id=? AND state='retry'", (batch_id,)).fetchone()[0]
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
    except AccountBusy:
        result = {"read_state": "busy", "reason": "AccountBusy", "candidates": []}
    except Exception as exc:
        result = {"read_state": "error", "reason": getattr(exc, "safe_code", type(exc).__name__), "candidates": []}
    state = result.get("read_state") or "unobservable"
    reason = result.get("reason") or state
    diagnostics = result.get("search_diagnostics") or {}
    observed_empty = (
        state in {"partial", "ok", "complete"} and reason == "browser_results_not_observable"
        and diagnostics.get("primary_column_present") is True and diagnostics.get("empty_message_visible") is True
        and not diagnostics.get("error_message_visible") and not diagnostics.get("retry_visible")
    )
    retry = state != "blocked" and not observed_empty and (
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
    if observed_empty:
        reason = "visible_no_results"
    if state == "blocked":
        query_state = "blocked"
    else:
        query_state = "retry" if retry else "finished"
    # Rate limits stay in the engine; this queue never clears or circumvents them.
    delay = max(60, int(result.get("retry_after_seconds") or 60)) if retry else 0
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
                "search_diagnostics",
            )
        }
        db.execute(
            "UPDATE x_discovery_queries SET state=?,retry_at=?,lease_until=0,lease_token='',observed_count=?,stop_reason=?,detail=? WHERE id=? AND state='running' AND lease_token=?",
            (
                query_state,
                engine.clock() + delay,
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
        "retry_at": engine.clock() + delay if retry else None,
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
    queries = []
    for row in db.execute(
        "SELECT * FROM x_discovery_queries WHERE batch_id=? ORDER BY rowid", (batch_id,)
    ):
        q = dict(row)
        for k in ("topic_terms", "signal_terms", "detail"):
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
        item["matching_roles"] = sorted(set(matches))
        item["quality_status"] = "needs_review" if matches else "missing_required_signal"
        item["assignment_ready"] = item["review_state"] == "qualified" and not any(h["blocks_new_interaction"] for h in item["history"])
        if item["review_state"] == "qualified" and item["priority"] is None:
            item["priority"] = "P2"
            item["priority_source"] = "previously_qualified_without_tier"
        candidates.append(item)
    info = dict(batch)
    closed = _closed(db, batch_id)
    info["closed_at"] = closed[0] if closed else None
    info["roles"] = json.loads(info["roles"])
    audience = db.execute("SELECT promotion_track FROM x_discovery_audience WHERE batch_id=?", (batch_id,)).fetchone()
    result = {"batch": info, "queries": queries, "candidates": candidates, "coverage_complete": False}
    if audience:
        info["promotion_track"] = audience[0]
        info["lookback_hours"] = AURAX_RULES["tracks"][audience[0]]["lookback_hours"]
        goal = db.execute("SELECT target_count FROM x_discovery_goals WHERE batch_id=?", (batch_id,)).fetchone()
        info["project_id"] = "aurax"
        info["target_count"] = goal[0] if goal else AURAX_RULES["discovery"]["default_shortlist_size"]
        info["auto_expand"] = _can_expand(db, batch_id, audience[0])
        result["shortlist"] = selection(candidates, queries, info["target_count"], engine.clock(), info["lookback_hours"])
        if info["auto_expand"] and result["shortlist"]["next_step"] == "expand_queries" and refill_query(info, queries, candidates):
            result["shortlist"]["next_step"] = "continue_with_new_queries"
        if closed:
            result["shortlist"]["next_step"] = "closed"
    if summary_only:
        result.pop("candidates")
        result["queries"] = [{key: q[key] for key in ("id", "account_id", "query", "state", "observed_count", "stop_reason", "retry_at")}
                             for q in queries]
    return result


def review(engine, batch_id, post_id, *, decision, note, context, context_source, account_id="", priority=None):
    if (
        decision not in {"qualified", "rejected", "needs_context"}
        or not isinstance(note, str)
        or not note.strip()
    ):
        raise Conflict("DiscoveryReviewRequired")
    if priority is not None and (decision != "qualified" or priority not in AURAX_RULES["discovery"]["priorities"]):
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
            if not any(
                p.get("url") == context_source.strip() and context.strip() in str(p.get("text", ""))
                for p in observed
            ):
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
            reserve = priority == "P2" and target.get("url") == context_source.strip() and db.execute(
                "SELECT 1 FROM x_discovery_audience WHERE batch_id=?", (batch_id,)
            ).fetchone() is not None
            eligible = []
            for query_id in json.loads(row["query_ids"]):
                q = db.execute(
                    "SELECT role,topic_terms,signal_terms FROM x_discovery_queries WHERE id=?",
                    (query_id,),
                ).fetchone()
                if (
                    q
                    and _matches(target["text"], json.loads(q["topic_terms"]))
                    and (reserve or _matches(target["text"], json.loads(q["signal_terms"])))
                ):
                    eligible.append(q["role"])
            if not eligible:
                raise Conflict("DiscoveryTopicAndSignalRequired")
            if not any(account_id in roles[role] for role in eligible):
                raise Conflict("DiscoveryAccountRoleMismatch")
        elif account_id:
            raise Conflict("DiscoveryAssignmentOnlyForQualified")
        db.execute("DELETE FROM x_discovery_priorities WHERE batch_id=? AND post_id=?", (batch_id, post_id))
        if priority:
            db.execute("INSERT INTO x_discovery_priorities VALUES(?,?,?)", (batch_id, post_id, priority))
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


def read_context(engine, batch_id, post_id, account_id, *, timeout_seconds=45):
    from .x_reading import context

    if not isinstance(post_id, str) or not re.fullmatch(r"[0-9]{1,25}", post_id):
        raise Conflict("InvalidXContextTargetOrBudget")
    with _read_snapshot(engine) as db:
        if _closed(db, batch_id):
            raise Conflict("DiscoveryBatchClosed")
        row = db.execute(
            "SELECT source FROM x_discovery_candidates WHERE batch_id=? AND post_id=?",
            (batch_id, post_id),
        ).fetchone()
        batch = db.execute(
            "SELECT roles FROM x_discovery_batches WHERE id=?", (batch_id,)
        ).fetchone()
        if not row or not batch:
            raise Conflict("DiscoveryCandidateNotFound")
        roles = json.loads(batch["roles"])
        if account_id not in roles["official"] + roles["personal"]:
            raise Conflict("DiscoveryAccountRoleMismatch")
    source = json.loads(row["source"])
    result = context(engine, account_id, post_id, source_author=source.get("author_id"),
                     timeout_seconds=timeout_seconds)
    evidence = {
        "context_target": post_id,
        "target_visible": result.get("target_visible") is True,
        "context_complete": False,
        "read_state": result.get("read_state"),
        "observed_at": result.get("read_observed_at"),
        "account_id": account_id,
        "posts": result.get("candidates", []),
        "reason": result.get("reason"),
    }
    with engine.store.connect(write=True) as db:
        old = db.execute(
            "SELECT review_state FROM x_discovery_candidates WHERE batch_id=? AND post_id=?",
            (batch_id, post_id),
        ).fetchone()
        if old and old["review_state"] == "qualified":
            db.execute(
                "INSERT INTO x_discovery_reviews VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "xr-" + uuid.uuid4().hex,
                    batch_id,
                    post_id,
                    "invalidated",
                    "context refreshed",
                    "",
                    "",
                    "",
                    engine.clock(),
                ),
            )
        db.execute(
            "UPDATE x_discovery_candidates SET context_evidence=?,review_state='pending',assigned_account_id='',updated_at=? WHERE batch_id=? AND post_id=?",
            (_json(evidence), engine.clock(), batch_id, post_id),
        )
        db.execute("DELETE FROM x_discovery_priorities WHERE batch_id=? AND post_id=?", (batch_id, post_id))
    return evidence


def aurax(engine, official_account_id, personal_account_ids, *, promotion_track="high_relevance", target_count=None):
    """Save a reusable track-specific search plan with its requested shortlist size."""
    if not isinstance(personal_account_ids, list) or not personal_account_ids:
        raise Conflict("DiscoveryAccountRolesRequired")
    if promotion_track not in AURAX_RULES["tracks"]:
        raise Conflict("UnknownAuraXPromotionTrack")
    return create(
        engine, "AuraX X · " + promotion_track,
        query_plan(promotion_track, official_account_id, personal_account_ids),
        {"official": [official_account_id], "personal": personal_account_ids},
        promotion_track=promotion_track, target_count=target_count, auto_expand=True,
    )
