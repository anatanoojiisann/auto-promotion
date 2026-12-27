"""Resume read-only identity checks in an enrolled local browser."""

import hashlib
import hmac
import json
import math
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from . import desktop_site as site
from .backends.common import BackendError, read_profile
from .meta_browser import MAX_OBSERVATION_AGE, MetaBrowser, identity_matches
from .models import canonical, digest

API_PATH = "/api/meta-browser/local-identity"
POLL_SECONDS = 30
CHECK_SECONDS = 45
FAILURES = {"login_required", "platform_verification", "account_mismatch", "identity_unverified"}
# Only the opted-in Instagram Edge account refreshes identity while idle.
KEEP_FRESH_ACCOUNT = site.account("ig_primary") if site.REFRESH_IG else None
MANUAL_IDENTITY_FAILURES = {"login_required", "platform_verification", "account_mismatch"}
DIAGNOSTICS = {
    "profile_origin_changed",
    "profile_no_response",
    "profile_evidence_unstable",
    "instagram_owner_controls_missing",
    "facebook_owner_controls_missing",
    "facebook_edit_control_missing",
    "facebook_story_control_missing",
    "facebook_profile_address_changed",
    "x_identity_controls_missing",
    "x_identity_controls_disagree",
    "x_active_handle_mismatch",
    "x_profile_address_changed",
}
CONNECTORS = {
    "edge_browser_use": "edge",
    "chrome_browser_use": "chrome",
    "tabbit": "tabbit",
    "x_msedge": "edge",
    "x_chrome": "chrome",
    "x_tabbit": "tabbit",
}
X_CHANNELS = {"msedge": "x_msedge", "chrome": "x_chrome", "tabbit": "x_tabbit"}


def supported(connection):
    if CONNECTORS.get(connection["connector"]) != connection["browser"]:
        return False
    try:
        url = urlsplit(connection["profile_url"])
    except ValueError:
        return False
    if url.scheme != "https" or url.fragment:
        return False
    if connection["platform"] == "x":
        identity = connection["identity"]
        return (
            connection["connector"] in X_CHANNELS.values()
            and url.netloc == "x.com"
            and not url.query
            and re.fullmatch(r"[a-z0-9_]{1,15}", identity) is not None
            and url.path == "/" + identity
        )
    if connection["platform"] == "instagram":
        return (
            url.netloc == "www.instagram.com"
            and not url.query
            and re.fullmatch(r"[a-zA-Z0-9_.]{1,30}", connection["identity"]) is not None
            and url.path == "/" + connection["identity"] + "/"
        )
    return (
        connection["platform"] == "facebook"
        and url.netloc == "www.facebook.com"
        and bool(
            (
                url.path == "/profile.php"
                and url.query == "id=" + connection["identity"]
                and connection["identity"].isdecimal()
            )
            or (not url.query and re.fullmatch(r"/[a-zA-Z0-9.]{2,80}/?", url.path))
        )
    )


def registered_connection(db, account_id, accounts_dir):
    row = db.execute(
        "SELECT b.*, a.platform FROM meta_browser_accounts b JOIN accounts a "
        "ON a.id=b.account_id WHERE a.id=? AND a.mode='live' AND a.disabled=0",
        (account_id,),
    ).fetchone()
    if row:
        return row
    account = db.execute(
        "SELECT backend_label FROM accounts WHERE id=? AND platform='x' AND mode='live' AND disabled=0",
        (account_id,),
    ).fetchone()
    if not account:
        return None
    try:
        profile = read_profile("x", account["backend_label"], accounts_dir=accounts_dir)
    except BackendError:
        return None
    channel = profile.get("browser_channel")
    connector = X_CHANNELS.get(channel) if isinstance(channel, str) else None
    identity = profile["identity"]
    if (
        not connector
        or profile.get("connection_type") in {"x_api", "phone_fleet"}
        or not isinstance(identity, str)
        or not re.fullmatch(r"[a-zA-Z0-9_]{1,15}", identity)
    ):
        return None
    identity = identity.casefold()
    binding = [
        account["backend_label"],
        channel,
        profile.get("instance_id"),
        profile.get("tabbit_instance"),
    ]
    return {
        "account_id": account_id,
        "platform": "x",
        "identity": identity,
        "profile_url": "https://x.com/" + identity,
        "browser": CONNECTORS[connector],
        "connector": connector,
        "binding_revision": digest(binding),
    }


class DesktopIdentity:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock
        self.directory = Path(store.path).parent / "desktop-identity-observers"
        self.accounts_dir = Path(
            os.getenv("AP_ACCOUNTS_DIR") or Path(store.path).parent / "accounts"
        )

    def connection(self, db, account_id):
        return registered_connection(db, account_id, self.accounts_dir)

    def pairing(self, account_id, connection):
        if (
            not re.fullmatch(r"acc-[a-f0-9]+", account_id)
            or not connection
            or not supported(connection)
        ):
            return None
        try:
            data = json.loads((self.directory / (account_id + ".json")).read_text(encoding="utf-8"))
            if all(data[k] == connection[k] for k in ("profile_url", "connector", "identity")) and (
                "binding_revision" not in connection.keys()
                or data.get("binding_revision") == connection["binding_revision"]
            ):
                value = data["token_sha256"]
                if re.fullmatch(r"[a-f0-9]{64}", value):
                    return value
        except (OSError, TypeError, KeyError, ValueError):
            pass
        return None

    @staticmethod
    def key(account_id):
        return "desktop_identity:" + account_id

    def state(self, db, account_id, pairing):
        row = db.execute("SELECT value FROM meta WHERE key=?", (self.key(account_id),)).fetchone()
        state = json.loads(row[0]) if row else {}
        if state.get("pairing") != pairing:
            return {"pairing": pairing}
        return state

    def save(self, db, account_id, state):
        db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (self.key(account_id), canonical(state)),
        )

    @staticmethod
    def online(state, now):
        return 0 <= now - state.get("last_poll", float("-inf")) <= 2 * POLL_SECONDS + 10

    @staticmethod
    def observation(connection, state):
        if connection["platform"] == "x":
            return state.get("observation") or {}
        return json.loads(connection["observation"])

    def status(self, account_id):
        now = self.clock()
        with self.store.connect() as db:
            connection = self.connection(db, account_id)
            pairing = self.pairing(account_id, connection)
            if not connection:
                return {"state": "disabled", "paired": False}
            state = self.state(db, account_id, pairing) if pairing else {}
            observation = self.observation(connection, state)
            verified = identity_matches(connection, observation, now)
        online = bool(pairing and self.online(state, now))
        checked_at = observation.get("observed_at") or state.get("verified_at")
        if not pairing:
            label = "interactive_verified" if verified else "manual_check"
        elif not online:
            label = "browser_offline"
        elif verified:
            label = "connected"
        elif state.get("requested_until", 0) > now and state.get("retry_after", 0) <= now:
            label = "reconnecting"
        else:
            label = state.get("failure") or "awaiting_check"
        return {
            "state": label,
            "paired": bool(pairing),
            "observer_online": online,
            "last_verified_at": checked_at,
            "last_checked_at": state.get("completed_at"),
            **(
                {"refresh_requested_at": state["requested_at"]}
                if state.get("explicit_refresh") and state.get("requested_until", 0) > now
                else {}
            ),
            **({"diagnostic": state["diagnostic"]} if state.get("diagnostic") else {}),
            **(
                {"observed_identity": state["observed_identity"]}
                if connection["platform"] == "x" and state.get("observed_identity")
                else {}
            ),
            **(
                {"browser": connection["browser"], "evidence_scope": "identity_read_only"}
                if connection["platform"] == "x"
                else {}
            ),
        }

    def request(self, account_id, *, force=False):
        """Ask the enrolled observer to recheck; return the active request time."""
        now = self.clock()
        with self.store.connect(write=True) as db:
            connection = self.connection(db, account_id)
            pairing = self.pairing(account_id, connection)
            if not pairing:
                return None
            state = self.state(db, account_id, pairing)
            if not force and identity_matches(connection, self.observation(connection, state), now):
                return None
            if state.get("requested_until", 0) <= now:
                state["requested_at"] = now
                state["requested_until"] = now + 120
                state["explicit_refresh"] = force
                self.save(db, account_id, state)
            elif force and not state.get("explicit_refresh"):
                state["explicit_refresh"] = True
                self.save(db, account_id, state)
            return state["requested_at"]

    def wait_for_requests(self, account_ids):
        pending = {account_id for account_id in account_ids if self.request(account_id) is not None}
        deadline = time.monotonic() + CHECK_SECONDS
        while pending:
            pending = {
                aid
                for aid in pending
                if (status := self.status(aid))["state"] == "reconnecting"
                and status["observer_online"]
            }
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(0.4)

    @staticmethod
    def due(db, account_id, platform, now):
        # X keeps its native pre-send identity check. An observer is requested
        # explicitly for X and never participates in send-queue admission.
        if platform == "x":
            return None
        return db.execute(
            "SELECT 1 FROM execution_jobs j JOIN items i ON i.id=j.reference_id "
            "JOIN tasks t ON t.id=j.task_id WHERE j.account_id=? AND j.pool=? "
            "AND j.kind='send' AND j.state='pending' AND j.available_at<=? AND j.expires_at>? "
            "AND t.mode='live' AND t.state='active' AND t.phase='ready' AND t.manifest_hash IS NOT NULL "
            "AND json_extract(t.policy,'$.execution_channel')='local' "
            "AND COALESCE(json_extract(t.policy,'$.dispatch_policy'),'legacy')<>'phone_queue_v1' "
            "AND i.status='not_attempted' AND i.attempt_id IS NULL LIMIT 1",
            (account_id, platform + ".desktop", now + POLL_SECONDS, now),
        ).fetchone()

    def exchange(self, request, body):
        account_id = body.get("account_id")
        token = request.headers.get("authorization", "")
        origin = request.headers.get("origin")
        if (
            not isinstance(account_id, str)
            or not re.fullmatch(r"acc-[a-f0-9]+", account_id)
            or not request.client
            or request.client.host not in {"127.0.0.1", "::1"}
            or not re.fullmatch(r"Bearer [a-zA-Z0-9_-]{43}", token)
            or (origin and not re.fullmatch(r"chrome-extension://[a-p]{32}", origin))
        ):
            raise PermissionError("ObserverAuthenticationRequired")
        now = self.clock()
        with self.store.connect(write=True) as db:
            connection = self.connection(db, account_id)
            pairing = self.pairing(account_id, connection)
            if not pairing or not hmac.compare_digest(
                hashlib.sha256(token[7:].encode()).hexdigest(), pairing
            ):
                raise PermissionError("ObserverAuthenticationRequired")
            state = self.state(db, account_id, pairing)
            if (
                connection["platform"] == "x"
                and "ticket" not in body
                and not self.online(state, now)
            ):
                state["requested_until"] = now + 120
            state["last_poll"] = now
            if "ticket" in body:
                result = self.report(db, account_id, connection, state, body, now)
            else:
                result = {"check": self.poll(db, connection, state, now)}
            self.save(db, account_id, state)
            return result

    def poll(self, db, connection, state, now):
        observation = self.observation(connection, state)
        keep_fresh = (
            connection["account_id"] == KEEP_FRESH_ACCOUNT
            and connection["platform"] == "instagram"
            and connection["browser"] == "edge"
            and state.get("failure") not in MANUAL_IDENTITY_FAILURES
        )
        # Leave enough time for the next polling interval and a full profile
        # read before the previously verified observation reaches its deadline.
        refresh_margin = POLL_SECONDS + CHECK_SECONDS if keep_fresh else POLL_SECONDS
        if (
            state.get("ticket_until", 0) > now
            or state.get("retry_after", 0) > now
            or (
                not (state.get("explicit_refresh") and state.get("requested_until", 0) > now)
                and identity_matches(connection, observation, now)
                and observation["observed_at"] + MAX_OBSERVATION_AGE >= now + refresh_margin
            )
        ):
            return None
        if not (
            state.get("requested_until", 0) > now
            or not state.get("completed_at")
            or keep_fresh
            or self.due(db, connection["account_id"], connection["platform"], now)
        ):
            return None
        ticket = uuid4().hex
        state.update(ticket=ticket, ticket_at=now, ticket_until=now + CHECK_SECONDS)
        return {"id": ticket, "profile_url": connection["profile_url"]}

    def report(self, db, account_id, connection, state, body, now):
        status = body.get("status")
        observed = body.get("observed_at")
        if not (
            isinstance(status, str)
            and (status == "verified" or status in FAILURES)
            and type(observed) in (int, float)
            and math.isfinite(observed)
            and isinstance(body["ticket"], str)
            and body["ticket"] == state.get("ticket")
            and state["ticket_at"] <= observed <= now < state["ticket_until"]
        ):
            raise ValueError("InvalidOrExpiredDesktopObservation")
        if connection["platform"] == "x":
            if status == "verified":
                if body.get("observed_identity") != connection["identity"]:
                    raise ValueError("InvalidOrExpiredDesktopObservation")
                state["observation"] = {
                    **{k: connection[k] for k in ("identity", "profile_url", "browser")},
                    "observed_at": observed,
                    "identity_verified": True,
                }
                state["verified_at"] = observed
            else:
                state["observation"] = {}
        elif status == "verified":
            browser = MetaBrowser(store=self.store)
            browser.clock = self.clock
            browser.save_identity_observation(
                db,
                account_id,
                {
                    **{k: connection[k] for k in ("identity", "profile_url", "browser")},
                    "observed_at": observed,
                    "identity_verified": True,
                    "evidence": "Paired local browser observed the registered signed-in profile and owner controls.",
                },
            )
            state["verified_at"] = observed
        else:
            previous = json.loads(connection["observation"])
            if previous.get("observed_at", 0) <= observed:
                if previous.get("observed_at") and previous.get("identity_verified") is True:
                    state.setdefault("verified_at", previous["observed_at"])
                db.execute(
                    "UPDATE meta_browser_accounts SET observation='{}',updated_at=? WHERE account_id=?",
                    (now, account_id),
                )
                row = db.execute("SELECT health FROM accounts WHERE id=?", (account_id,)).fetchone()
                health = json.loads(row[0])
                health.update(healthy=False, identity_verified=False, next_check_at=0)
                db.execute(
                    "UPDATE accounts SET health=? WHERE id=?", (canonical(health), account_id)
                )
        diagnostic = body.get("diagnostic")
        observed_identity = body.get("observed_identity")
        state.update(
            diagnostic=(
                diagnostic
                if status != "verified"
                and isinstance(diagnostic, str)
                and diagnostic in DIAGNOSTICS
                else None
            ),
            observed_identity=(
                observed_identity
                if connection["platform"] == "x"
                and status == "account_mismatch"
                and isinstance(observed_identity, str)
                and re.fullmatch(r"[a-z0-9_]{1,15}", observed_identity)
                and observed_identity != connection["identity"]
                else None
            ),
            completed_at=now,
            failure=None if status == "verified" else status,
            failed_observed_at=0 if status == "verified" else observed,
            retry_after=now if status == "verified" else now + 90,
            requested_until=0,
            explicit_refresh=False,
            ticket_until=0,
            ticket=None,
        )
        return {"recorded": True}
