"""Run X health checks in the local sender that owns the registered browser."""

import json
import os
import re
import time
from uuid import uuid4

from .backends.common import BackendError, read_profile
from .dispatcher import AccountBusy
from .execution_diagnostics import safe_code
from .health_checks import probe_revision
from .local_release_control import outbound_blocker
from .local_release_control import state as release_state
from .models import canonical
from .routing import route_for

PREFIX = "x_browser_check:"
ACCOUNT_ID = re.compile(r"acc-[a-f0-9]+")
CHANNELS = {"chromium", "msedge", "chrome", "tabbit"}
PENDING = {"queued", "running"}
QUEUE_SECONDS = 180
RESPONSE_SECONDS = 45


class LocalBrowserChecks:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.release = os.getenv("AP_MANAGED_RELEASE")

    @staticmethod
    def binding(account, database):
        if (
            account["platform"] != "x"
            or account["mode"] != "live"
            or not ACCOUNT_ID.fullmatch(account["id"])
            or os.getenv("AP_X_BACKEND") == "legacy"
        ):
            return None
        try:
            profile = read_profile("x", account["backend_label"])
        except BackendError:
            return None
        channel = profile.get("browser_channel", "chromium")
        if not isinstance(channel, str) or channel not in CHANNELS:
            return None
        if profile.get("connection_type") in {"x_api", "phone_fleet"}:
            return None
        return channel, probe_revision(account, database)

    @staticmethod
    def _read(db, account_id):
        row = db.execute("SELECT value FROM meta WHERE key=?", (PREFIX + account_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _save(db, record):
        db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PREFIX + record["account_id"], canonical(record)),
        )

    def view(self, record):
        if record is None or record["release"] != self.release:
            return None
        fields = (
            "request_id",
            "account_id",
            "state",
            "browser_channel",
            "mode",
            "requested_at",
            "started_at",
            "finished_at",
            "reason",
            "execution_step",
            "browser_diagnostic",
            "process_exit_code",
            "identity_verified",
            "probe_cached",
            "connection_state",
            "writable",
        )
        result = {k: record[k] for k in fields if k in record}
        result["source"] = "local_sender"
        if result["state"] in PENDING and record["expires_at"] <= self.engine.clock():
            result.update(state="expired", reason="LocalBrowserCheckExpired")
        return result

    def status(self, account_id):
        with self.store.connect() as db:
            return self.view(self._read(db, account_id))

    def request(self, account, binding, *, recovery, force):
        now = self.engine.clock()
        block = account.get("outbound_block") or {}
        record = {
            "request_id": uuid4().hex,
            "account_id": account["id"],
            "release": self.release,
            "mode": "block_recheck" if recovery else "health",
            "browser_channel": binding[0],
            "revision": binding[1],
            "block_generation": block.get("generation"),
            "force": bool(force),
            "requested_at": now,
            "expires_at": now + QUEUE_SECONDS,
            "state": "queued",
        }
        with self.store.connect(write=True) as db:
            if not release_state(db):
                return {**record, "state": "deferred", "reason": "LocalBrowserWorkerUnavailable"}
            if problem := outbound_blocker(db):
                return {**record, "state": "deferred", "reason": problem}
            current = self._read(db, account["id"])
            if (
                current
                and current["state"] in PENDING
                and current["expires_at"] > now
                and current["release"] == self.release
            ):
                if any(current[k] != record[k] for k in ("mode", "revision", "block_generation")):
                    return {**record, "state": "deferred", "reason": "LocalBrowserCheckInProgress"}
                return current
            self._save(db, record)
        return record

    def check(self, account, *, recovery=False, force=False):
        binding = self.binding(account, self.store.path)
        if not binding:
            return None
        record = self.request(account, binding, recovery=recovery, force=force)
        deadline = time.monotonic() + RESPONSE_SECONDS
        while record["state"] in PENDING and time.monotonic() < deadline:
            time.sleep(0.25)
            with self.store.connect() as db:
                current = self._read(db, account["id"])
            if not current or current["request_id"] != record["request_id"]:
                record = {**record, "state": "superseded", "reason": "LocalBrowserCheckSuperseded"}
                break
            record = current
        result = self.engine.account(account["id"])
        proof = self.view(record)
        if record["state"] == "finished":
            if record["writable"] is not True:
                result["writable"] = False
            if record["connection_state"] != "healthy":
                result["connection_state"] = record["connection_state"]
                result["health"] = {**result["health"], "reason": record["reason"]}
        else:
            reason = proof.get("reason", "LocalBrowserCheckPending")
            result.update(connection_state="temporary_unavailable", writable=False)
            result["health"] = {**result["health"], "reason": reason}
        return {**result, "local_browser_check": proof}

    @staticmethod
    def _health_result(account):
        health = account["health"]
        return {
            "reason": health.get("reason", "unverified"),
            "connection_state": account["connection_state"],
            "writable": account["writable"],
            **{
                key: health[key]
                for key in (
                    "execution_step",
                    "browser_diagnostic",
                    "process_exit_code",
                    "identity_verified",
                    "probe_cached",
                )
                if key in health
            },
        }

    def _finish(self, request, state, details):
        with self.store.connect(write=True) as db:
            record = self._read(db, request["account_id"])
            if record and record["request_id"] == request["request_id"]:
                self._save(
                    db, {**record, **details, "state": state, "finished_at": self.engine.clock()}
                )

    def _run(self, request):
        account_id = request["account_id"]
        account = self.engine.account(account_id)
        resource = route_for(account).resource
        # This exact account and browser lane is also used by the outbound worker.
        with self.engine.lanes.acquire(account_id, resource=resource):
            account = self.engine.account(account_id)
            binding = self.binding(account, self.store.path)
            current_block = account.get("outbound_block") or {}
            with self.store.connect(write=True) as db:
                record = self._read(db, account_id)
                now = self.engine.clock()
                if (
                    outbound_blocker(db)
                    or not record
                    or record["request_id"] != request["request_id"]
                    or record["state"] != "queued"
                    or record["expires_at"] <= now
                ):
                    return False
                if (
                    binding != (record["browser_channel"], record["revision"])
                    or current_block.get("generation") != record["block_generation"]
                ):
                    self._save(
                        db,
                        {
                            **record,
                            "state": "deferred",
                            "finished_at": now,
                            "reason": "AccountConfigurationChanged",
                        },
                    )
                    return True
                self._save(db, {**record, "state": "running", "started_at": now})
            if request["mode"] == "block_recheck":
                checked = self.engine.check_account_block(account_id)
            else:
                checked = self.engine.check_account(account_id, force=request["force"])
            self._finish(request, "finished", self._health_result(checked))
        return True

    def tick(self):
        if not self.release:
            return
        with self.store.connect() as db:
            if outbound_blocker(db):
                return
            rows = db.execute(
                "SELECT value FROM meta WHERE key GLOB ?",
                (PREFIX + "*",),
            ).fetchall()
        now = self.engine.clock()
        requests = [
            record
            for row in rows
            if (record := json.loads(row[0]))["release"] == self.release
            and record["state"] == "queued"
            and record["expires_at"] > now
        ]
        for request in sorted(requests, key=lambda record: record["requested_at"]):
            if not ACCOUNT_ID.fullmatch(request["account_id"]) or request["mode"] not in {
                "health",
                "block_recheck",
            }:
                continue
            try:
                if self._run(request):
                    return
            except AccountBusy:
                continue
            except Exception as error:
                self._finish(
                    request,
                    "failed",
                    {"reason": safe_code(getattr(error, "safe_code", type(error).__name__))},
                )
                return
