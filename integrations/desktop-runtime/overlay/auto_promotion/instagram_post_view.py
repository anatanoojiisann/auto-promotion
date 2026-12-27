"""Use the enrolled reader's exact comment view, preserving the frozen Reel."""

import json
import re


def post_url(payload):
    if payload.get("action") != "comment" or payload.get("media"):
        return None
    m = re.fullmatch(r"https://www\.instagram\.com/reel/([A-Za-z0-9_-]{1,64})/", payload["target"])
    return "https://www.instagram.com/p/" + m[1] + "/" if m else None


def reviewed_view(db, item, digest, payload, account, executor, now):
    """No synthetic observations. Require the exact signed-in reader and decision."""
    from .aurax_hours import rolling
    from .instagram_refresh import signature
    from .meta_browser import latest_reply_review

    view = post_url(payload)
    if not view or not executor or not digest or not payload.get("source_author_id"):
        return None
    row = db.execute(
        "SELECT m.value,t.policy,i.payload FROM items i JOIN tasks t ON t.id=i.task_id "
        "JOIN accounts a ON a.id=i.account_id JOIN meta m ON m.key='instagram_outbound_review:'||i.id "
        "WHERE i.id=? AND i.account_id=? AND a.platform='instagram' AND i.payload_hash=? "
        "AND t.state='active' AND i.status='not_attempted' AND i.attempt_id IS NULL",
        (item, account, digest),
    ).fetchone()
    if not row or not rolling(json.loads(row["policy"])) or json.loads(row["payload"]) != payload:
        return None
    evidence = json.loads(row["value"])
    decision = latest_reply_review(evidence, payload["target"], now)
    if (
        not decision
        or evidence.get("payload_hash") != digest
        or not 0 <= now - decision["observed_at"] <= 180
    ):
        return None
    read = db.execute(
        "SELECT result FROM instagram_read_jobs WHERE id=? AND account_id=? AND executor_id=? "
        "AND state='completed' AND url=?",
        (evidence.get("read_id"), account, executor, payload["target"]),
    ).fetchone()
    observation = json.loads(read["result"]) if read else {}
    if (
        observation.get("url") != view
        or observation.get("observed_at") != decision["observed_at"]
        or not signature(observation, payload["target"], account)
    ):
        return None
    lines = {s.strip().lower() for s in observation["body_excerpt"].splitlines()}
    if (
        payload["source_author_id"].lstrip("@").lower() not in lines
        or payload["text"] in observation["body_excerpt"]
    ):
        return None
    return view, decision, evidence["read_id"]


def claimed_parent(row, payload, parent, digest):
    if not row or not row["submission_started"] or not parent or post_url(payload) != parent:
        return False
    proof = json.loads(row["proof"])
    return bool(
        proof.get("instagram_view_read_id")
        and proof.get("target") == parent
        and proof.get("payload_hash") == digest
        and proof.get("latest_reply_review", {}).get("target") == payload["target"]
    )
