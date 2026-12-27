"""Resumable read-only discovery goals backed by the existing X query queue."""

import uuid

from . import x_discovery_batches as discovery
from .core import Conflict
from .local_release_control import outbound_blocker
from .store import Store


def configure(engine, batch_id, target_count=25, enabled=True):
    if type(target_count) is not int or not 1 <= target_count <= 10000 or type(enabled) is not bool:
        raise ValueError("DiscoveryGoalInvalid")
    discovery.get(engine, batch_id)
    with engine.store.connect(write=True) as db:
        db.execute(
            "INSERT INTO discovery_settings VALUES(?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
            "target_count=excluded.target_count,enabled=excluded.enabled,updated_at=excluded.updated_at",
            (batch_id, target_count, int(enabled), engine.clock()),
        )
        Store.audit(
            db,
            "discovery.goal_saved",
            {"batch_id": batch_id, "target_count": target_count, "enabled": enabled},
            now=engine.clock(),
        )
    return status(engine, batch_id)


def status(engine, batch_id):
    data = discovery.get(engine, batch_id)
    goal = engine.store.one("SELECT * FROM discovery_settings WHERE batch_id=?", (batch_id,))
    target = goal["target_count"] if goal else None
    candidates = data["candidates"]
    qualified = [
        c for c in candidates if c["review_state"] == "qualified" and c["assignment_ready"]
    ]
    shortlist = data.get("shortlist")
    remaining = None
    if target:
        remaining = (
            shortlist["high_priority_shortfall"] if shortlist else max(0, target - len(qualified))
        )
    queries = data["queries"]
    failures = [q for q in queries if q["state"] in {"retry", "blocked"}]
    next_step = shortlist["next_step"] if shortlist else None
    now = engine.clock()
    track = data["batch"].get("promotion_track")
    account_checks = discovery.account_checks(failures) if track else {}
    waiting = [
        q
        for q in queries
        if q["state"] == "running"
        or (q["state"] in {"queued", "retry"} and q["account_id"] not in account_checks)
    ]
    can_expand = (
        next_step == "continue_with_new_queries"
        and not account_checks
        and not any(q["state"] == "blocked" for q in failures)
    )
    cutoff = now - data["batch"].get("lookback_hours", 168) * 3600
    rechecks = [
        (
            c["context_evidence"]["context_retry_at"],
            c["post_id"],
            c["context_evidence"]["account_id"],
        )
        for c in candidates
        if c["review_state"] == "needs_context"
        and c["assigned_account_id"]
        and c["context_evidence"].get("context_retry_at")
        and cutoff <= (c["source"].get("source_event_at") or 0) <= now
        and not any(
            h["blocks_new_interaction"]
            or (
                h["status"] == "not_attempted" and h["task_state"] not in {"completed", "cancelled"}
            )
            for h in c["history"]
        )
    ]
    next_context = None
    if rechecks:
        retry_at, post_id, reader = min(rechecks)
        retry_at = discovery.discovery_opens_at(max(now, retry_at), track)
        next_context = {"retry_at": retry_at, "post_id": post_id, "account_id": reader}
    state = (
        "closed"
        if data["batch"].get("closed_at") is not None
        else "paused"
        if goal and not goal["enabled"]
        else "complete"
        if remaining == 0
        else "rechecking_context"
        if next_context and not waiting and not can_expand
        else "blocked"
        if failures and all(q["state"] == "retry" for q in waiting) and (waiting or not can_expand)
        else "needs_review"
        if not waiting and next_step == "review_candidates"
        else "exhausted"
        if not waiting and not can_expand
        else "searching"
    )
    recovery_at = (
        discovery.shortfall_check_at(data, goal, now)
        if state in {"exhausted", "needs_review", "rechecking_context"}
        else None
    )
    account_check_at = None
    if (
        account_checks
        and goal
        and goal["enabled"]
        and state not in {"complete", "closed", "paused"}
    ):
        account_check_at = discovery.discovery_opens_at(
            max(now, min(account_checks.values())), track
        )
    checks = [q["lease_until"] if q["state"] == "running" else q["retry_at"] for q in waiting]
    if next_context:
        checks.append(next_context["retry_at"])
    if recovery_at is not None:
        checks.append(recovery_at)
    if account_check_at is not None:
        checks.append(account_check_at)
    next_check = discovery.discovery_opens_at(max(now, min(checks)), track) if checks else None
    return {
        "batch_id": batch_id,
        "state": state,
        "target_count": target,
        "unique_found": len(candidates),
        "promotion_track": track,
        "remaining": remaining,
        "next_shortfall_check_at": recovery_at,
        "next_account_check_at": account_check_at,
        "enabled": bool(goal["enabled"]) if goal else None,
        "qualified": len(qualified),
        "needs_review": sum(c["review_state"] in {"pending", "needs_context"} for c in candidates),
        "query_count": len(queries),
        "queries_finished": sum(q["state"] == "finished" for q in queries),
        "next_check_at": next_check,
        "blockers": sorted({q["stop_reason"] for q in failures if q["stop_reason"]}),
        "pending_context_rechecks": len(rechecks),
        "next_context_recheck": next_context,
        "coverage_complete": False,
        "last_progress_at": max(
            [data["batch"]["created_at"], *[c["updated_at"] for c in candidates]]
        ),
    }


def tick(engine):
    results = []
    for goal in engine.store.rows(
        "SELECT * FROM discovery_settings WHERE enabled=1 ORDER BY updated_at"
    ):
        batch_id = goal["batch_id"]
        view = status(engine, batch_id)
        if view["state"] in {"complete", "closed", "paused"}:
            continue
        recheck = view["next_context_recheck"]
        now = engine.clock()
        if discovery.discovery_opens_at(now, view["promotion_track"]) > now:
            continue
        if recheck and recheck["retry_at"] <= now:
            token = uuid.uuid4().hex
            with engine.store.connect(write=True) as db:
                if outbound_blocker(db):
                    continue
                claimed = db.execute(
                    "UPDATE x_discovery_candidates SET context_evidence=json_set(context_evidence,"
                    "'$.context_retry_at',?,'$.recheck_token',?) WHERE batch_id=? AND post_id=? AND review_state='needs_context' "
                    "AND json_extract(context_evidence,'$.context_retry_at')<=? "
                    "AND EXISTS(SELECT 1 FROM discovery_settings WHERE batch_id=? AND enabled=1) "
                    "AND NOT EXISTS(SELECT 1 FROM x_discovery_closed WHERE batch_id=?)",
                    (now + 120, token, batch_id, recheck["post_id"], now, batch_id, batch_id),
                ).rowcount
            if claimed:
                try:
                    observed = discovery.read_context(
                        engine,
                        batch_id,
                        recheck["post_id"],
                        recheck["account_id"],
                        timeout_seconds=75,
                        _recheck_token=token,
                    )
                except Conflict as error:
                    if str(error) not in {
                        "DiscoveryCandidateChangedDuringRead",
                        "DiscoveryBatchClosed",
                    }:
                        raise
                else:
                    results.append(
                        {
                            "state": "context_rechecked",
                            "batch_id": batch_id,
                            "post_id": recheck["post_id"],
                            "target_visible": observed["target_visible"],
                            "read_state": observed["read_state"],
                        }
                    )
                break
        account_check = view["next_account_check_at"]
        shortfall_check = view["next_shortfall_check_at"]
        check_account = account_check is not None and account_check <= now
        check_shortfall = shortfall_check is not None and shortfall_check <= now
        if check_account or check_shortfall:
            result = discovery.step(
                engine, batch_id, recover_shortfall=check_shortfall, recover_account=check_account
            )
            results.append(result)
            if result["state"] in {"finished", "retry", "blocked", "superseded"}:
                break
            continue
        if (
            view["state"] in {"exhausted", "needs_review", "rechecking_context"}
            or (view["next_check_at"] or 0) > now
        ):
            continue
        if view["state"] == "blocked" and view["next_check_at"] is None:
            continue
        # step owns the durable query lease and respects per-account read cooldowns.
        result = discovery.step(engine, goal["batch_id"], background_only=True)
        results.append(result)
        if result.get("state") not in {"waiting", "idle", "closed", "ready", "paused"}:
            break
    return results
