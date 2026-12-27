"""Authenticated coordinator loop heartbeat, separate from server availability."""

import json
import re
from importlib.util import find_spec

from .models import canonical


def _phone_workflow_migrated():
    """Recognize a desktop build whose phone workflow is owned elsewhere."""
    if find_spec(f"{__package__}.retired_phone") is None:
        return False
    from . import retired_phone

    return (
        retired_phone.REASON == "PhonePromotionMigrated"
        and find_spec(f"{__package__}.temporal_runtime") is None
    )


def heartbeat(engine, value):
    if not isinstance(value, dict) or set(value) != {"worker_id", "task_queue"}:
        raise ValueError("ExplicitWorkflowWorkerIdentityRequired")
    if any(
        not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", v)
        for v in value.values()
    ):
        raise ValueError("InvalidWorkflowWorkerIdentity")
    observed = {**value, "observed_at": engine.clock()}
    with engine.store.connect(write=True) as db:
        db.execute(
            "INSERT INTO meta(key,value) VALUES('workflow_worker_heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (canonical(observed),),
        )
    return {"recorded": True}


def status(engine):
    if _phone_workflow_migrated():
        # The legacy heartbeat belongs to the migrated phone coordinator.  It is
        # not an observation of the local desktop sender or its wake-up loop.
        return {
            "scope": "phone_promotion",
            "state": "migrated",
            "owner": "phone-agent-platform",
            "coordinator_loop_alive": None,
            "observed_at": None,
            "reason": "PhonePromotionMigrated",
            "publication_permission": False,
        }
    row = engine.store.one("SELECT value FROM meta WHERE key='workflow_worker_heartbeat'")
    value = json.loads(row["value"]) if row else {}
    observed = value.get("observed_at")
    fresh = type(observed) in (int, float) and 0 <= engine.clock() - observed <= 30
    return {
        "coordinator_loop_alive": fresh,
        "observed_at": observed,
        "reason": "workflow_worker_loop_observed" if fresh else "WorkflowWorkerHeartbeatMissing",
        "publication_permission": False,
    }
