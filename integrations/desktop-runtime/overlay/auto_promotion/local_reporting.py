"""Filtered local delivery reports with explicit feedback coverage."""

import json
from collections import Counter

from .channel_decisions import resolved


def report(engine, *, project_id="", platform="", account_id="", campaign_id="", experiment_id=""):
    rows = engine.store.rows(
        "SELECT i.*,t.policy,t.campaign_id,t.mode,a.platform,a.mode account_mode,e.experiment_id,"
        "l.event_id,f.status feedback_status,f.checked_through,p.published_at "
        "FROM items i JOIN tasks t ON t.id=i.task_id JOIN accounts a ON a.id=i.account_id "
        "LEFT JOIN promotion_evidence e ON e.item_id=i.id LEFT JOIN promotion_item_links l ON l.item_id=i.id "
        "LEFT JOIN feedback_checks f ON f.item_id=i.id LEFT JOIN publication_evidence p ON p.item_id=i.id "
        "WHERE t.mode='live' AND a.mode='live'"
    )
    selected = []
    for item in rows:
        policy = json.loads(item["policy"])
        if policy.get("execution_method") == "phone":
            continue
        if (
            (project_id and policy.get("project_id") != project_id)
            or (platform and item["platform"] != platform)
            or (account_id and item["account_id"] != account_id)
            or (campaign_id and item["campaign_id"] != campaign_id)
            or (experiment_id and item["experiment_id"] != experiment_id)
        ):
            continue
        if item["attempt_id"]:
            observed = engine.store.one(
                "SELECT json_extract(details,'$.channel') channel FROM audit WHERE task_id=? "
                "AND kind='execution.channel_result' AND json_extract(details,'$.item_id')=? ORDER BY id DESC LIMIT 1",
                (item["task_id"], item["id"]),
            )
            channel = observed["channel"] if observed else None
        else:
            channel = resolved(engine, policy, item["task_id"], item["account_id"])
        if channel == "local":
            selected.append(item)
    confirmed = [i for i in selected if i["status"] == "confirmed"]
    covered = [
        i
        for i in confirmed
        if i["feedback_status"] == "complete"
        and (i["checked_through"] or 0)
        >= min(engine.clock(), (i["published_at"] or i["claimed_at"] or engine.clock()) + 86400)
    ]
    replies = sum(
        engine.store.one("SELECT count(*) n FROM feedback_events WHERE item_id=?", (i["id"],))["n"]
        for i in confirmed
    )
    return {
        "scope": "local",
        "filters": {
            "project_id": project_id,
            "platform": platform,
            "account_id": account_id,
            "campaign_id": campaign_id,
            "experiment_id": experiment_id,
        },
        "items": len(selected),
        "unique_targets": len(
            {(i["platform"], i["event_id"] or json.loads(i["payload"])["target"]) for i in selected}
        ),
        "statuses": dict(Counter(i["status"] for i in selected)),
        "confirmed": len(confirmed),
        "feedback_covered": len(covered),
        "observed_replies": replies,
        "feedback_coverage": len(covered) / len(confirmed) if confirmed else None,
        "feedback_status": "complete"
        if confirmed and len(covered) == len(confirmed)
        else "partial",
    }
