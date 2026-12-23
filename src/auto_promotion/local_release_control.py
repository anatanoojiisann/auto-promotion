"""SQLite contract shared by the fixed launcher and managed releases."""

import json
import os
import re
import time
from pathlib import Path

STATE_KEY = "local_release_control_v1"
MODES = {"idle", "draining", "starting", "reverting", "blocked"}


def valid_release(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", value) is not None


def state(db):
    row = db.execute("SELECT value FROM meta WHERE key=?", (STATE_KEY,)).fetchone()
    if row is None:
        return None
    value = json.loads(row[0])
    if (
        not isinstance(value, dict)
        or value.get("phase") not in MODES
        or not valid_release(value.get("active"))
        or any(
            value.get(k) is not None and not valid_release(value[k]) for k in ("previous", "target")
        )
    ):
        raise ValueError("InvalidLocalReleaseState")
    return value


def outbound_blocker(db):
    value = state(db)
    if value is None:
        return None
    if value["phase"] != "idle":
        return "LocalReleaseSwitchInProgress"
    if os.getenv("AP_MANAGED_RELEASE") != value["active"]:
        return "LocalReleaseReconnectRequired"
    return None


def preflight(db, database, target, *, now=None):
    value = state(db)
    sealed = (
        valid_release(target)
        and (
            Path(database).resolve().parent / "local-release" / "sealed" / (target + ".json")
        ).is_file()
    )
    return {
        "release": target,
        "sealed": sealed,
        "phase": value["phase"] if value else None,
        "drain_blockers": busy(db, time.time() if now is None else now),
    }


def busy(db, now):
    """Only existing in-flight work blocks draining; queued work keeps its original dates."""
    queries = {
        "leased_jobs": (
            "SELECT count(*) FROM execution_jobs WHERE state IN ('leased','claimed','executing')",
            (),
        ),
        "sending_items": (
            "SELECT count(*) FROM items WHERE status IN ('executing','claimed','submitting')",
            (),
        ),
        "open_attempts": ("SELECT count(*) FROM attempts WHERE finished_at IS NULL", ()),
        "open_joins": ("SELECT count(*) FROM join_attempts WHERE finished_at IS NULL", ()),
        "account_lanes": ("SELECT count(*) FROM account_lanes WHERE expires_at>?", (now,)),
        "desktop_claims": (
            "SELECT count(*) FROM meta_browser_claims c JOIN items i ON i.id=c.item_id "
            "WHERE c.expires_at>? AND i.status IN ('not_attempted','executing','claimed','submitting')",
            (now,),
        ),
        "account_connections": (
            "SELECT count(*) FROM connection_jobs WHERE stage IN ('connecting','awaiting_login','checking')",
            (),
        ),
    }
    return {
        name: count
        for name, (sql, args) in queries.items()
        if (count := db.execute(sql, args).fetchone()[0])
    }
