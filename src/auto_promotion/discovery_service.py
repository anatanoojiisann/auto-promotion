"""Resumable read-only discovery goals backed by the existing X query queue."""


from .store import Store
from . import x_discovery_batches as discovery


def configure(engine, batch_id, target_count=25, enabled=True):
    if type(target_count) is not int or not 1 <= target_count <= 10000 or type(enabled) is not bool:
        raise ValueError("DiscoveryGoalInvalid")
    discovery.get(engine, batch_id)
    with engine.store.connect(write=True) as db:
        db.execute("INSERT INTO discovery_settings VALUES(?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
                   "target_count=excluded.target_count,enabled=excluded.enabled,updated_at=excluded.updated_at",
                   (batch_id, target_count, int(enabled), engine.clock()))
        Store.audit(db, "discovery.goal_saved", {"batch_id": batch_id, "target_count": target_count,
                                               "enabled": enabled}, now=engine.clock())
    return status(engine, batch_id)


def status(engine, batch_id):
    data = discovery.get(engine, batch_id)
    goal = engine.store.one("SELECT * FROM discovery_settings WHERE batch_id=?", (batch_id,))
    target = goal["target_count"] if goal else None
    candidates = data["candidates"]
    qualified = [c for c in candidates if c["review_state"] == "qualified" and c["assignment_ready"]]
    queries = data["queries"]
    failures = [q for q in queries if q["state"] == "retry"]
    waiting = [q for q in queries if q["state"] in {"queued", "retry", "running"}]
    state = ("complete" if target and len(qualified) >= target else
             "paused" if goal and not goal["enabled"] else
             "blocked" if failures and all(q["state"] == "retry" for q in waiting) else
             "exhausted" if not waiting else "searching")
    return {
        "batch_id": batch_id, "state": state, "target_count": target, "unique_found": len(candidates),
        "qualified": len(qualified), "needs_review": sum(c["review_state"] in {"pending", "needs_context"} for c in candidates),
        "query_count": len(queries), "queries_finished": sum(q["state"] == "finished" for q in queries),
        "next_check_at": min((q["retry_at"] for q in waiting), default=None),
        "blockers": sorted({q["stop_reason"] for q in failures if q["stop_reason"]}),
        "coverage_complete": False,
        "last_progress_at": max([data["batch"]["created_at"], *[c["updated_at"] for c in candidates]]),
    }


def tick(engine):
    results = []
    for goal in engine.store.rows("SELECT * FROM discovery_settings WHERE enabled=1 ORDER BY updated_at"):
        view = status(engine, goal["batch_id"])
        if view["state"] in {"complete", "exhausted"}:
            continue
        # step owns the durable query lease and respects per-account read cooldowns.
        results.append(discovery.step(engine, goal["batch_id"], timeout_seconds=30))
        break
    return results
