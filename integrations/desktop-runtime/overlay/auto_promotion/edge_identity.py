"""Request a fresh read of the enrolled Instagram profile in the local Edge session."""

import hashlib
import hmac
import json
import math
import re
import time
import uuid
from pathlib import Path

from .meta_browser import MAX_OBSERVATION_AGE, MetaBrowser, fresh
from .models import canonical

API_PATH = "/api/meta-browser/edge-identity"
CONFIG_NAME = "edge-identity-observer.json"
POLL_INTERVAL = 30
CHECK_WINDOW = 50


class EdgeIdentityObserver:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.browser = MetaBrowser(engine)

    def settings(self):
        try:
            value = json.loads(
                (Path(self.store.path).parent / CONFIG_NAME).read_text(encoding="utf-8")
            )
            if re.fullmatch(r"acc-[a-f0-9]+", value["account_id"]) and re.fullmatch(
                r"[a-f0-9]{64}", value["token_sha256"]
            ):
                return value
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def connection(self, account_id):
        row = self.store.one(
            "SELECT b.identity,b.profile_url,b.observation FROM meta_browser_accounts b "
            "JOIN accounts a ON a.id=b.account_id WHERE b.account_id=? AND a.platform='instagram' "
            "AND a.mode='live' AND a.disabled=0 AND b.browser='edge' AND b.connector='edge_browser_use'",
            (account_id,),
        )
        if (
            row
            and re.fullmatch(r"[a-zA-Z0-9_.]{1,30}", row["identity"])
            and row["profile_url"] == f"https://www.instagram.com/{row['identity']}/"
        ):
            return row
        return None

    def authenticate(self, request):
        settings = self.settings()
        header = request.headers.get("authorization", "")
        origin = request.headers.get("origin")
        if (
            not settings
            or not request.client
            or request.client.host not in {"127.0.0.1", "::1"}
            or (origin and not re.fullmatch(r"chrome-extension://[a-p]{32}", origin))
            or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", header)
        ):
            return None
        token_hash = hashlib.sha256(header[7:].encode("ascii")).hexdigest()
        if hmac.compare_digest(token_hash, settings["token_sha256"]):
            return settings["account_id"]
        return None

    @staticmethod
    def key(account_id):
        return "edge_identity_observer:" + account_id

    def state(self, db, account_id):
        row = db.execute("SELECT value FROM meta WHERE key=?", (self.key(account_id),)).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, db, account_id, state):
        db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (self.key(account_id), canonical(state)),
        )

    def needs_observation(self, connection, now, *, min_remaining=0):
        observation = json.loads(connection["observation"])
        return not (
            fresh(observation, now)
            and observation["observed_at"] + MAX_OBSERVATION_AGE >= now + min_remaining
            and observation.get("identity_verified") is True
            and observation.get("identity") == connection["identity"]
            and observation.get("browser") == "edge"
            and observation.get("profile_url") == connection["profile_url"]
        )

    def request(self, account_id, *, wait=False):
        settings = self.settings()
        if not settings or settings["account_id"] != account_id:
            return None
        connection = self.connection(account_id)
        now = self.engine.clock()
        if not connection or not self.needs_observation(connection, now):
            return None
        with self.store.connect(write=True) as db:
            state = self.state(db, account_id)
            state["requested_until"] = now + 120
            self.save(db, account_id, state)
        if wait and self.online(state, now) and state.get("retry_after", 0) <= now:
            deadline = time.monotonic() + CHECK_WINDOW
            while time.monotonic() < deadline:
                with self.store.connect() as db:
                    state = self.state(db, account_id)
                if state.get("completed_at", 0) >= now:
                    break
                time.sleep(0.5)
        return self.status(account_id)

    @staticmethod
    def online(state, now):
        return 0 <= now - state.get("last_poll", 0) <= 2 * POLL_INTERVAL + 5

    def status(self, account_id):
        with self.store.connect() as db:
            state = self.state(db, account_id)
        now = self.engine.clock()
        return {
            "online": self.online(state, now),
            "last_result": state.get("last_result"),
        }

    def poll(self, account_id):
        connection = self.connection(account_id)
        if not connection:
            return {"check": None}
        now = self.engine.clock()
        with self.store.connect(write=True) as db:
            state = self.state(db, account_id)
            state["last_poll"] = now
            ticket = None
            if (
                self.needs_observation(connection, now, min_remaining=POLL_INTERVAL + 20)
                and now >= state.get("retry_after", 0)
                and now >= state.get("ticket_until", 0)
                and (
                    state.get("requested_until", 0) > now
                    or self.has_due_job(db, account_id, now)
                    or not state.get("completed_at")
                )
            ):
                ticket = {
                    "id": uuid.uuid4().hex,
                    "profile_url": connection["profile_url"],
                }
                state.update(ticket=ticket["id"], ticket_at=now, ticket_until=now + CHECK_WINDOW)
            self.save(db, account_id, state)
        return {"check": ticket}

    @staticmethod
    def has_due_job(db, account_id, now):
        return db.execute(
            "SELECT 1 FROM execution_jobs j JOIN items i ON i.id=j.reference_id "
            "JOIN tasks t ON t.id=j.task_id WHERE j.account_id=? AND j.pool='instagram.desktop' "
            "AND j.kind='send' AND j.state='pending' AND j.available_at<=? AND j.expires_at>? "
            "AND t.state='active' AND t.phase='ready' AND t.manifest_hash IS NOT NULL "
            "AND i.status='not_attempted' AND i.attempt_id IS NULL LIMIT 1",
            (account_id, now + POLL_INTERVAL + 20, now),
        ).fetchone()

    def report(self, account_id, result):
        connection = self.connection(account_id)
        now = self.engine.clock()
        observed_at = result.get("observed_at")
        status = result.get("status")
        ticket = result.get("ticket")
        if (
            not connection
            or status not in ("verified", "unverified")
            or type(observed_at) not in (int, float)
            or not math.isfinite(observed_at)
            or not isinstance(ticket, str)
        ):
            raise ValueError("InvalidEdgeIdentityObservation")
        with self.store.connect(write=True) as db:
            state = self.state(db, account_id)
            if not (
                ticket == state.get("ticket")
                and state.get("ticket_at", now) <= observed_at <= now < state.get("ticket_until", 0)
            ):
                raise ValueError("ExpiredEdgeIdentityObservation")
            if status == "verified":
                self.browser.save_identity_observation(
                    db,
                    account_id,
                    {
                        "identity": connection["identity"],
                        "profile_url": connection["profile_url"],
                        "browser": "edge",
                        "identity_verified": True,
                        "observed_at": observed_at,
                        "evidence": "The local Edge observer saw the matching signed-in profile and its Edit profile and View archive links on a newly loaded page.",
                    },
                )
            state.update(
                completed_at=now,
                last_result=status,
                retry_after=now + (0 if status == "verified" else 90),
                requested_until=0,
                ticket_until=0,
                ticket=None,
            )
            self.save(db, account_id, state)
        return {"recorded": True}
