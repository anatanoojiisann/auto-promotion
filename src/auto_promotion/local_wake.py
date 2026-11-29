"""Durable, one-shot wake-ups owned by the local sender service."""

import json
import uuid
from typing import Literal

from pydantic import AwareDatetime, Field

from . import x_discovery_batches
from .core import Conflict
from .local_release_control import outbound_blocker
from .models import Model, epoch
from .store import Store


class WakeInput(Model):
    action: Literal["review_task", "step_x_discovery"]
    target_id: str = Field(min_length=1, max_length=100)
    due_at: AwareDatetime
    query_id: str = Field(default="", max_length=100)


class WakeUpdate(Model):
    action: Literal["pause", "resume", "acknowledge"]
    due_at: AwareDatetime | None = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS local_wake_jobs (
    id TEXT PRIMARY KEY, action TEXT NOT NULL, target_id TEXT NOT NULL, target_name TEXT NOT NULL,
    query_id TEXT NOT NULL DEFAULT '', requested_at REAL NOT NULL, due_at REAL NOT NULL,
    state TEXT NOT NULL, updated_at REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
    lease_token TEXT NOT NULL DEFAULT '', retry_count INTEGER NOT NULL DEFAULT 0,
    result TEXT NOT NULL DEFAULT '{}', UNIQUE(action,target_id,query_id,requested_at)
)
"""
INDEX = "CREATE INDEX IF NOT EXISTS local_wake_due ON local_wake_jobs(state,due_at)"
LEASE_SECONDS = 240


def _installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_wake_jobs'").fetchone()


def _view(row):
    return {k: row[k] for k in (
        "id", "action", "target_id", "target_name", "query_id", "requested_at", "due_at",
        "state", "updated_at", "retry_count",
    )} | {"result": json.loads(row["result"])}


class LocalWake:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.clock = engine.clock

    def list(self):
        with self.store.connect() as db:
            if not _installed(db):
                return []
            return [_view(row) for row in db.execute(
                "SELECT * FROM local_wake_jobs ORDER BY "
                "CASE state WHEN 'ready' THEN 0 WHEN 'attention' THEN 0 WHEN 'running' THEN 1 "
                "WHEN 'scheduled' THEN 2 WHEN 'paused' THEN 3 ELSE 4 END,"
                "CASE WHEN state IN ('scheduled','running') THEN due_at ELSE -updated_at END LIMIT 100"
            )]

    def schedule(self, value):
        now, due = self.clock(), value.due_at.timestamp()
        if value.action == "review_task":
            if value.query_id:
                raise Conflict("WakeQueryOnlyForDiscovery")
            target = self.store.one("SELECT name,state FROM tasks WHERE id=?", (value.target_id,))
            if not target:
                raise Conflict("WakeTaskNotFound")
            if target["state"] not in {"draft", "paused"}:
                raise Conflict("WakeTaskAlreadyOwnedByQueueOrFinished")
            name = target["name"]
        else:
            batch = x_discovery_batches.get(self.engine, value.target_id, summary_only=True)
            if batch["batch"]["closed_at"] is not None:
                raise Conflict("DiscoveryBatchClosed")
            if value.query_id and not any(q["id"] == value.query_id for q in batch["queries"]):
                raise Conflict("DiscoveryQueryNotFoundInBatch")
            name = batch["batch"]["name"]
        with self.store.connect(write=True) as db:
            db.execute(SCHEMA)
            db.execute(INDEX)
            existing = db.execute(
                "SELECT * FROM local_wake_jobs WHERE action=? AND target_id=? AND query_id=? AND requested_at=?",
                (value.action, value.target_id, value.query_id, due),
            ).fetchone()
            if existing:
                return _view(existing)
            if due <= now:
                raise Conflict("WakeTimeMustBeFuture")
            identifier = "wake-" + uuid.uuid4().hex
            db.execute(
                "INSERT INTO local_wake_jobs(id,action,target_id,target_name,query_id,requested_at,due_at,state,updated_at) "
                "VALUES(?,?,?,?,?,?,?,'scheduled',?)",
                (identifier, value.action, value.target_id, name, value.query_id, due, due, now),
            )
            Store.audit(db, "local_wake.scheduled", {"wake_id": identifier, "target_id": value.target_id,
                                                     "action": value.action, "due_at": due}, now=now)
            return _view(db.execute("SELECT * FROM local_wake_jobs WHERE id=?", (identifier,)).fetchone())

    def update(self, identifier, value):
        now = self.clock()
        transitions = {
            "pause": ({"scheduled"}, "paused"),
            "resume": ({"paused", "attention"}, "scheduled"),
            "acknowledge": ({"ready", "attention"}, "completed"),
        }
        allowed, destination = transitions[value.action]
        with self.store.connect(write=True) as db:
            row = (db.execute("SELECT * FROM local_wake_jobs WHERE id=?", (identifier,)).fetchone()
                   if _installed(db) else None)
            if not row:
                raise Conflict("WakeNotFound")
            if row["state"] == destination:
                return _view(row)
            if row["state"] not in allowed:
                raise Conflict("WakeStateChanged")
            due = row["due_at"]
            if value.due_at is not None:
                due = value.due_at.timestamp()
                if value.action != "resume" or due <= now:
                    raise Conflict("WakeTimeMustBeFuture")
            db.execute(
                "UPDATE local_wake_jobs SET state=?,due_at=?,updated_at=?,retry_count=? WHERE id=?",
                (destination, due, now, 0 if destination == "scheduled" else row["retry_count"], identifier),
            )
            Store.audit(db, "local_wake." + value.action, {"wake_id": identifier, "due_at": due}, now=now)
            return _view(db.execute("SELECT * FROM local_wake_jobs WHERE id=?", (identifier,)).fetchone())

    def tick(self):
        now = self.clock()
        pending = ("SELECT 1 FROM local_wake_jobs WHERE (state='scheduled' AND due_at<=?) "
                   "OR (state='running' AND lease_until<=?) LIMIT 1")
        with self.store.connect() as db:
            if not _installed(db) or not db.execute(pending, (now, now)).fetchone():
                return
        with self.store.connect(write=True) as db:
            if outbound_blocker(db):
                return
            db.execute(
                "UPDATE local_wake_jobs SET state='attention',updated_at=?,lease_token='',lease_until=0,result=? "
                "WHERE state='running' AND lease_until<=?",
                (now, json.dumps({"reason": "wake_interrupted"}), now),
            )
            job = db.execute(
                "SELECT * FROM local_wake_jobs WHERE state='scheduled' AND due_at<=? ORDER BY due_at,id LIMIT 1",
                (now,),
            ).fetchone()
            if not job:
                return
            token = uuid.uuid4().hex
            db.execute(
                "UPDATE local_wake_jobs SET state='running',updated_at=?,lease_token=?,lease_until=? WHERE id=?",
                (now, token, now + LEASE_SECONDS, job["id"]),
            )
        try:
            state, result = self._run(job)
        except Exception as exc:
            state, result = "attention", {"reason": getattr(exc, "safe_code", None) or type(exc).__name__}
        now = self.clock()
        due = max(now + 1, result["retry_at"]) if state == "scheduled" else job["due_at"]
        count = job["retry_count"] + (result.get("state") == "retry")
        with self.store.connect(write=True) as db:
            updated = db.execute(
                "UPDATE local_wake_jobs SET state=?,due_at=?,updated_at=?,result=?,retry_count=?,"
                "lease_until=0,lease_token='' WHERE id=? AND lease_token=?",
                (state, due, now, json.dumps(result), count, job["id"], token),
            ).rowcount
            if updated:
                Store.audit(db, "local_wake.checked", {"wake_id": job["id"], "state": state, **result}, now=now)

    def _run(self, job):
        if job["action"] == "step_x_discovery":
            last_attempt = json.loads(job["result"])
            query_id = job["query_id"] or last_attempt.get("query_id")
            step = x_discovery_batches.step(self.engine, job["target_id"], query_id=query_id or None)
            result = {key: step[key] for key in ("state", "reason", "query_id", "retry_at", "observed_count") if key in step}
            if query_id:
                result.setdefault("query_id", query_id)
            if "shortlist" in step:
                result["shortlist"] = {key: step["shortlist"][key] for key in (
                    "unique_observed", "selected_by_priority", "remaining", "next_step",
                )}
            if step["state"] == "blocked":
                return "attention", result
            if step.get("retry_at") is not None and step["state"] in {"waiting", "retry"}:
                return "scheduled", result
            return ("ready" if step["state"] in {"ready", "review_candidates", "finished"} else "completed"), result

        task = self.store.one("SELECT state,policy FROM tasks WHERE id=?", (job["target_id"],))
        if not task:
            return "attention", {"reason": "task_missing"}
        if task["state"] in {"draft", "paused"}:
            deadline = epoch(json.loads(task["policy"])["ends_at"])
            if self.clock() >= deadline:
                return "attention", {"reason": "review_window_elapsed", "task_state": task["state"]}
            return "ready", {"reason": "task_due_for_review", "task_state": task["state"]}
        return "completed", {"reason": "task_advanced", "task_state": task["state"]}
