"""Separate research quality, unattempted tasks and durable start reservations."""

import json
import time

import reach_strategy as strategy
from delivery_state import ENGINE
from review_queue import dump, key
from round_scope import account_goal


def windows(q, decision, published, now):
    stamp = strategy.timestamp(decision.get("published_at")) or published
    signals = strategy.signals(decision)
    if (
        not decision.get("post_url")
        or decision.get("root") != key(decision["post_url"])
        or (signals.get("previous_observed_at") or 0)
        < (strategy.timestamp(decision.get("main_published_at") or stamp) or float("inf"))
    ):
        signals.pop("previous_views", None)
    hours = q.activity_required_after_hours()
    delivery_hours = q.delivery_activity_required_after_hours(now)

    def issue(limit):
        if not stamp:
            return "missing_timestamp"
        return strategy.rank(signals, stamp, now, activity_required_after_hours=limit)[
            "window_issue"
        ]

    return dict(
        research_hours=hours,
        delivery_hours=delivery_hours,
        research_issue=issue(hours),
        delivery_issue=issue(delivery_hours),
    )


def draft_issue(q, row, now):
    data = json.loads(row["evidence"] or "{}")
    proof = data.get("candidate_check")
    if proof and (
        not proof.get("control")
        or not proof.get("discussion")
        or proof.get("speaker") != row["reader"]
        or proof.get("target") != row["url"]
        or proof.get("root") != row["root"]
        or proof.get("public_reader") != data.get("account_id")
    ):
        return proof.get("reason") or "speaker_control_unverified"
    for obs in (data, *(data.get("intermediate_reads") or []), data.get("parent_read") or {}):
        if obs.get("review_only") or obs.get("read_observation_source") == "fxembed":
            return "research_only"
        if obs.get("error") or obs.get("evidence_issue"):
            return obs.get("error") or obs.get("evidence_issue")
        if (
            obs.get("interaction_skip")
            or obs.get("external_interactions")
            or obs.get("interaction_blocked")
        ):
            return "restricted"
        if obs.get("comment_state") in ("unverified", "nearby_only", "unavailable"):
            return "comments_unverified"
    if (
        data.get("read_observation_source")
        and data.get("account_id") != row["reader"]
        and not proof
    ):
        return "speaker_control_unverified"
    if q.reach_meta(row["root"]):
        decision = json.loads(row["decision"] or "{}")
        return windows(q, decision, row["published"], now)["delivery_issue"]
    return None


def note_failure(q, root, task, digest, reason):
    """A rejected preflight may park one exact draft. Never release a discussion."""
    from continuation import put, value

    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        saved = q.db.execute("SELECT v FROM settings WHERE k=?", ("staged:" + root,)).fetchone()
        if (
            not saved
            or json.loads(saved[0]).get("id") != task
            or q.db.execute(
                "SELECT 1 FROM authorizations WHERE day=? AND task=?", (q.day, task)
            ).fetchone()
        ):
            return
        hold = dict(root=root, task=task, digest=digest, reason=reason, at=time.time())
        put(q, "draft_hold:" + task, hold)
        proof = value(q, "preflight:" + task, {})
        if proof:
            put(q, "preflight:" + task, dict(proof, coordination_hold=reason, expires=0))
        q.log(root, "draft_hold", reason, dump(hold))


def inventory(q, aid, board, now=None):
    """Count the union of local intents and board reservations without summing duplicates."""
    from continuation import value

    now = time.time() if now is None else now
    started, pending, held, drafts = set(), set(), {}, set()
    skipped_tasks = []
    verified_queued = set()
    order = []
    uncertain = False
    for row in q.db.execute(
        """
            SELECT q.*,s.v AS staged,a.state AS authorization,a.manifest AS start_digest FROM q
            JOIN settings s ON s.k='staged:'||q.root
            LEFT JOIN authorizations a ON a.day=? AND a.task=json_extract(s.v,'$.id')
            WHERE q.reader=?""",
        (q.day, aid),
    ):
        staged = json.loads(row["staged"])
        task = staged.get("id")
        if not task:
            uncertain = True
            continue
        if row["authorization"] in (
            "retired_unattempted",
            "parked_unsubmitted",
            "completed_unsubmitted",
        ):
            proof_key, required_state = {
                "retired_unattempted": ("retired:", "cancelled"),
                "parked_unsubmitted": ("parked:", "paused"),
                "completed_unsubmitted": ("unsubmitted:", "failed_known"),
            }[row["authorization"]]
            proof = value(q, proof_key + task, {}) or {}
            attempt = None
            if required_state == "failed_known":
                attempt = proof.get("attempt")
                documented = (
                    bool(attempt)
                    and proof.get("task") == task
                    and proof.get("confirmed_not_submitted") is True
                )
            elif required_state == "paused":
                documented = (
                    proof.get("task") == task
                    and bool(proof.get("payload_hash"))
                    and bool(proof.get("reason"))
                )
            else:
                documented = (
                    proof.get("source") == "explicit_user_approval"
                    and proof.get("preserve_discussion") is True
                )
            receipts = q.db.execute(
                "SELECT * FROM task_receipts WHERE day=? AND task=?", (q.day, task)
            ).fetchall()
            receipt = receipts[0] if len(receipts) == 1 else None
            if (
                documented
                and row["bound"]
                and receipt
                and receipt["state"] == required_state
                and receipt["attempt"] == attempt
                and not receipt["receipt"]
                and not receipt["verified"]
                and receipt["account"] == aid
                and receipt["root"] == key(row["url"])
                and receipt["brand"] == row["brand"]
                and receipt["item"] == proof.get("item_id")
                and receipt["manifest"]
                and receipt["manifest"] == proof.get("manifest_hash")
                and proof.get("target") == row["url"]
            ):
                skipped_tasks.append(task)
                continue
            uncertain = True
            started.add(task)
            pending.add(task)
            continue
        rejected_start = row["authorization"] == "start_rejected_held"
        if row["authorization"] and not rejected_start:
            started.add(task)
            if row["authorization"] != "confirmed":
                pending.add(task)
            if row["authorization"] == "started" and row["bound"]:
                receipts = q.db.execute(
                    "SELECT * FROM task_receipts WHERE day=? AND task=?", (q.day, task)
                ).fetchall()
                if len(receipts) == 1:
                    r = receipts[0]
                    if (
                        r["state"] == "active"
                        and r["manifest"]
                        and r["item"]
                        and not r["attempt"]
                        and not r["receipt"]
                        and not r["verified"]
                        and r["account"] == aid
                        and r["brand"] == row["brand"]
                        and r["root"] == key(row["url"])
                    ):
                        verified_queued.add(task)
            continue
        receipts = q.db.execute(
            "SELECT * FROM task_receipts WHERE day=? AND task=?", (q.day, task)
        ).fetchall()
        receipt = receipts[0] if len(receipts) == 1 else None
        if (
            not row["bound"]
            or not receipt
            or receipt["state"] != "draft"
            or receipt["attempt"]
            or receipt["receipt"]
            or receipt["verified"]
            or receipt["account"] != aid
            or receipt["root"] != key(row["url"])
            or receipt["brand"] != row["brand"]
        ):
            uncertain = True
            continue
        if task in drafts:
            uncertain = True
        drafts.add(task)
        hold = value(q, "draft_hold:" + task, {}) or {}
        if rejected_start:
            if (
                hold.get("task") != task
                or hold.get("root") != row["root"]
                or hold.get("item_id") != receipt["item"]
                or hold.get("digest") != row["start_digest"]
                or hold.get("reason") != "start_rejected_before_dispatch"
            ):
                uncertain = True
                continue
            skipped_tasks.append(task)
        proof = value(q, "preflight:" + task, {}) or {}
        reason = proof.get("coordination_hold")
        until = staged.get("until")
        if until and (strategy.timestamp(until) or 0) <= now:
            reason = "delivery_window_elapsed"
        if hold.get("root") == row["root"] and hold.get("task") == task:
            reason = hold["reason"]
        if row["decision"]:
            decision = json.loads(row["decision"])
            reason = reason or windows(q, decision, row["published"], now)["delivery_issue"]
            if not proof.get("signature"):
                reason = reason or draft_issue(q, row, now)
        if staged.get("engine") != ENGINE or staged.get("starts_at") or staged.get("until"):
            reason = reason or "legacy_read_only"
        if reason:
            held[task] = dict(root=row["root"], task=task, reason=reason)
        else:
            order.append((row["updated"] or 0, task))
    counts = {
        k: int(board.get(k) or 0) for k in ("confirmed", "queued", "paused", "unknown", "draft")
    }
    count = max(counts["confirmed"], len(started - pending)) + max(
        counts["queued"] + counts["paused"] + counts["unknown"], len(pending)
    )
    # An unexplained board task, an interrupted create, or an uncertain start
    # must be reconciled before a different item can be prepared.
    # Legacy drafts still occupy inventory. They cannot become a new queue head or free a slot.
    released = sum(item["reason"] != "legacy_read_only" for item in held.values())
    outstanding = max(counts["draft"], len(drafts)) - released
    named = [tid for _, tid in sorted(order)]
    unnamed = max(0, counts["draft"] - len(drafts))
    goal = account_goal(value(q, "plan", {}), aid)
    limit = min(goal, int(board.get("target", goal)))
    return dict(
        limit=limit,
        start_requests=len(started) + len(skipped_tasks),
        reserved=min(limit, count),
        pending_start=len(pending),
        can_buffer_behind_active=(
            len(pending) == counts["queued"] == 1
            and pending == verified_queued
            and not (counts["unknown"] or counts["paused"] or board.get("held") or uncertain)
        ),
        unresolved_handoff=uncertain,
        held_tasks=list(held.values()),
        skipped_tasks=sorted(skipped_tasks),
        open_drafts=outstanding,
        draft_order=named,
        unnamed_drafts=unnamed,
        next_task=named[0]
        if named
        and not unnamed
        and not uncertain
        and not pending
        and not (counts["paused"] or counts["unknown"] or counts["queued"] or count >= limit)
        else None,
        missing=max(0, limit - count - outstanding),
    )


def can_prepare(stock):
    return not (stock["unresolved_handoff"] or stock["pending_start"] or stock["open_drafts"])


def check_start(q, aid, slot, task):
    stock = inventory(q, aid, slot)
    if (
        stock["reserved"] >= stock["limit"]
        or stock["pending_start"]
        or stock["unresolved_handoff"]
        or slot.get("paused")
        or slot.get("unknown")
        or slot.get("queued")
        or any(t["task"] == task for t in stock["held_tasks"])
    ):
        raise ValueError("Recheck account reservations and unresolved handoffs")
