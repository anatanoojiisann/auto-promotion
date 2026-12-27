"""Renewable, process-safe account lanes shared by sending and read operations."""

import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager


class AccountBusy(RuntimeError):
    safe_code = "AccountBusy"

    def __init__(self, scope="unknown", holder_account_id=None, holder_task_id=None):
        super().__init__(self.safe_code)
        self.scope = scope
        self.holder_account_id = holder_account_id
        self.holder_task_id = holder_task_id


class AccountLanes:
    def __init__(self, store, *, lease_seconds=60):
        self.store = store
        self.lease_seconds = lease_seconds
        self.local = threading.local()

    @staticmethod
    def _blocker(db, account_id, resource, now, *, prioritize_leased_sends):
        if db.execute(
            "SELECT 1 FROM account_lanes WHERE account_id=? AND expires_at>?", (account_id, now)
        ).fetchone():
            return AccountBusy("account", account_id)
        if resource:
            occupied = db.execute(
                "SELECT lane.account_id FROM execution_resources r "
                "LEFT JOIN account_lanes lane ON lane.owner=r.owner AND lane.expires_at>? "
                "WHERE r.resource=? AND r.expires_at>?",
                (now, resource, now),
            ).fetchone()
            if occupied:
                return AccountBusy("browser_resource", occupied["account_id"])
        if prioritize_leased_sends:
            if db.execute(
                "SELECT 1 FROM desktop_reservations r JOIN items i ON i.id=r.item_id "
                "WHERE i.account_id=? AND r.expires_at>? AND i.status='not_attempted' "
                "AND i.attempt_id IS NULL AND NOT EXISTS(SELECT 1 FROM desktop_preflight_backoff b "
                "WHERE b.item_id=i.id AND b.reservation_at=r.reserved_at)",
                (account_id, now),
            ).fetchone():
                return AccountBusy("desktop_reservation", account_id)
            outbound = db.execute(
                "SELECT account_id,task_id FROM execution_jobs "
                "WHERE state='leased' AND kind IN ('send','join') AND lease_until>? "
                "AND (account_id=? OR json_extract(route,'$.resource')=?) "
                "ORDER BY updated_at DESC LIMIT 1",
                (now, account_id, resource),
            ).fetchone()
            if outbound:
                return AccountBusy(
                    "leased_outbound_job", outbound["account_id"], outbound["task_id"]
                )
        return None

    def _claim(self, account_id, owner, limits, resource, *, prioritize_leased_sends=False):
        with self.store.connect(write=True) as db:
            now = time.time()
            busy = self._blocker(
                db, account_id, resource, now, prioritize_leased_sends=prioritize_leased_sends
            )
            if busy:
                raise busy
            if limits:
                platform = db.execute(
                    "SELECT platform FROM accounts WHERE id=?", (account_id,)
                ).fetchone()[0]
                active = db.execute(
                    "SELECT a.platform FROM account_lanes l JOIN accounts a ON a.id=l.account_id WHERE l.expires_at>?",
                    (now,),
                ).fetchall()
                if len(active) >= limits["max_workers"] or sum(
                    r[0] == platform for r in active
                ) >= limits["platform_workers"].get(platform, limits["max_workers"]):
                    raise AccountBusy("worker_limit")
            if resource:
                db.execute(
                    "INSERT INTO execution_resources VALUES(?,?,?) ON CONFLICT(resource) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at",
                    (resource, owner, now + self.lease_seconds),
                )
            db.execute(
                "INSERT INTO account_lanes VALUES(?,?,?,?) ON CONFLICT(account_id) "
                "DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at,heartbeat_at=excluded.heartbeat_at",
                (account_id, owner, now + self.lease_seconds, now),
            )

    @contextmanager
    def acquire(self, account_id, limits=None, resource=None, *, read_wait_seconds=0):
        """Wait only for read admission, before any browser operation starts."""
        held = getattr(self.local, "held", {})
        if account_id in held:
            yield held[account_id]
            return
        owner = uuid.uuid4().hex
        started = time.monotonic()
        deadline = started + read_wait_seconds
        blocking = None
        claimed = False
        try:
            while not claimed:
                try:
                    if read_wait_seconds > 0:
                        # Leave the SQLite writer available to the current holder.
                        # The write transaction still repeats its admission checks.
                        with self.store.connect() as db:
                            busy = self._blocker(
                                db, account_id, resource, time.time(), prioritize_leased_sends=True
                            )
                        if busy:
                            raise busy
                    self._claim(
                        account_id,
                        owner,
                        limits,
                        resource,
                        prioritize_leased_sends=read_wait_seconds > 0,
                    )
                    claimed = True
                except (AccountBusy, sqlite3.OperationalError) as exc:
                    if read_wait_seconds <= 0 or (
                        isinstance(exc, sqlite3.OperationalError) and not self.store.locked(exc)
                    ):
                        raise
                    if blocking is None:
                        blocking = (
                            exc if isinstance(exc, AccountBusy) else AccountBusy("database_writer")
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    time.sleep(min(0.5, remaining))
                    if time.monotonic() >= deadline:
                        raise
        finally:
            if blocking is not None:
                self.store.audit_best_effort(
                    "execution.read_contention",
                    {
                        "account_id": account_id,
                        "resource": resource,
                        "scope": blocking.scope,
                        "holder_account_id": blocking.holder_account_id,
                        "holder_task_id": blocking.holder_task_id,
                        "wait_seconds": round(time.monotonic() - started, 3),
                        "outcome": "acquired" if claimed else "timed_out",
                    },
                )

        self.local.held = {**held, account_id: owner}
        stop = threading.Event()

        def pulse():
            while not stop.wait(min(10, self.lease_seconds / 3)):
                try:
                    at = time.time()
                    with self.store.connect(write=True) as db:
                        db.execute(
                            "UPDATE account_lanes SET expires_at=?,heartbeat_at=? WHERE account_id=? AND owner=?",
                            (at + self.lease_seconds, at, account_id, owner),
                        )
                        if resource:
                            db.execute(
                                "UPDATE execution_resources SET expires_at=? WHERE resource=? AND owner=?",
                                (at + self.lease_seconds, resource, owner),
                            )
                except Exception:
                    # Losing the lane cannot authorize replay of a claimed write.
                    pass

        thread = threading.Thread(target=pulse, daemon=True, name="account-lane")
        thread.start()
        try:
            yield owner
        finally:
            stop.set()
            thread.join(timeout=20)
            self.local.held = held
            try:
                with self.store.connect(write=True) as db:
                    db.execute(
                        "DELETE FROM account_lanes WHERE account_id=? AND owner=?",
                        (account_id, owner),
                    )
                    if resource:
                        db.execute(
                            "DELETE FROM execution_resources WHERE resource=? AND owner=?",
                            (resource, owner),
                        )
            except sqlite3.OperationalError as exc:
                if read_wait_seconds <= 0 or not self.store.locked(exc):
                    raise
                logging.getLogger(__name__).warning(
                    "Read lane cleanup deferred to its existing lease timeout"
                )
