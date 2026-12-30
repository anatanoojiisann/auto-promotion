"""R73 read-only projections for a selected ledger and its original grant.

The caller supplies the scoped Queue and goal. Legacy ticket keys stay unchanged.
Nothing here reserves work, approves text, sends, or modifies a receipt.
"""

import json
import time
from collections import Counter

REMIND_AFTER = 300


def matches(batch, aid, goal):
    scope = goal["packet"]["scope"]
    return (
        scope.get("search_rounds") == 73
        and batch.get("version") == 73
        and batch.get("account") == aid
        and aid in scope["targets"]
        and batch.get("generation") == scope.get("generation")
        and batch.get("grant") == goal.get("digest")
        and bool(goal.get("digest"))
    )


def live(q, goal):
    row = q.db.execute("SELECT v FROM settings WHERE k='continuation:plan'").fetchone()
    plan = json.loads(row[0]) if row else {}
    return (
        goal.get("state") == "active"
        and plan.get("active") is True
        and plan.get("search_rounds") == 73
        and plan.get("generation") == goal["packet"]["scope"].get("generation")
    )


def batches(q, aid, goal):
    """The account pointer moves on rotation. Ticket records remain authoritative."""
    rows = []
    for key, raw in q.db.execute(
        "SELECT k,v FROM settings WHERE k GLOB 'continuation:round72_ticket:*'"
    ):
        b = json.loads(raw)
        if matches(b, aid, goal) and key == "continuation:round72_ticket:" + b["ticket"]:
            rows.append(b)
    return sorted(rows, key=lambda b: b["number"])


def waiting(q, aid, goal, now):
    """Keep a previous batch's unread remainder eligible after clock rollover."""
    queue = {
        b["ticket"]: b
        for b in batches(q, aid, goal)
        if b["state"] == "review" and len(b["selected"]) < b["limit"]
    }
    work = []
    for item in q.db.execute(
        """SELECT * FROM q WHERE reader=? AND bound=0 AND state IN ('waiting','retry')
           AND due<=? AND lease<=?""",
        (aid, now, now),
    ):
        b = queue.get(item["source"].partition("#")[0])
        if b and item["root"] in b["candidates"]:
            work.append((item["tries"], b["number"], item["idx"], item))
    return [item[-1] for item in sorted(work, key=lambda item: item[:3])]


def _outcome(b, counts, late):
    if b["state"] != "review":
        return {"empty": "empty_result", "unconfirmed": "source_unconfirmed"}.get(
            b["state"], b["state"]
        )
    if b["selected"]:
        return "selected"
    if late:
        return "editor_backlog"
    if counts["manual"]:
        return "awaiting_editor"
    if counts["waiting"] or counts["retry"]:
        return "pending_read"
    if b.get("allocation", {}).get("reserve"):
        return "reserve_available"
    if counts["held"]:
        return "evidence_or_permission_hold"
    if counts["rejected"]:
        return "review_rejected"
    if not b.get("allocation"):
        return "awaiting_allocation"
    return "filtered_or_unavailable"


def status(q, aid, goal, now=None):
    now = time.time() if now is None else now
    report, pending, alerts = [], [], []
    items = {}
    for r in q.db.execute(
        "SELECT root,source,url,state,reason,updated,bound FROM q WHERE reader=?", (aid,)
    ):
        items.setdefault(r["source"].partition("#")[0], []).append(r)
    failures = 0
    active = live(q, goal)
    for b in batches(q, aid, goal):
        counts, causes, late = Counter(), Counter(), 0
        for r in items.get(b["ticket"], ()):
            if r["root"] not in b["candidates"]:
                continue
            counts[r["state"]] += 1
            if r["state"] in ("held", "rejected", "retry"):
                causes[(r["reason"] or r["state"])[:100]] += 1
            if (
                r["state"] != "manual"
                or r["bound"]
                or b["state"] != "review"
                or len(b["selected"]) >= b["limit"]
            ):
                continue
            seconds = max(0, int(now - r["updated"]))
            row = dict(
                root=r["root"],
                url=r["url"],
                source=r["source"],
                since=r["updated"],
                age_seconds=seconds,
                ticket=b["ticket"],
                overdue=seconds >= REMIND_AFTER,
            )
            pending.append(row)
            if row["overdue"]:
                late += 1
                if active:
                    alerts.append(dict(kind="editor_backlog", **row))
        outcome = _outcome(b, counts, late)
        failures = failures + 1 if outcome in ("source_unconfirmed", "empty_result") else 0
        report.append(
            dict(
                ticket=b["ticket"],
                returned=b["returned"],
                selected=len(b["selected"]),
                reserve_reviews=b.get("reserve_reviews", [])[1:],
                limit=b["limit"],
                outcome=outcome,
                counts=dict(counts),
                reasons=dict(causes),
                allocation=b.get("allocation", {}),
            )
        )
    if failures >= 2 and active:
        alerts.append(
            dict(kind="source_failure", consecutive=failures, ticket=report[-1]["ticket"])
        )
    pending.sort(key=lambda r: (r["since"], r["source"]))
    return dict(batches=report, review_queue=pending, alerts=alerts)


def verified(rows):
    """Count only distinct independently confirmed original replies, never queue length."""
    links, discussions = set(), set()
    for row in rows:
        r = row["receipt"]
        if (
            row["authorization"] == "confirmed"
            and r.get("state") == "confirmed"
            and r.get("attempt")
            and r["verified"]
            and r["receipt"]
            and r["manifest"]
            and r["item"]
            and r["account"] == row["account"]
            and r["brand"] == row["brand"] == "aurax"
            and r["root"] == row["target"]
            and not {row["root"], row["target"]} & discussions
        ):
            links.add(r["receipt"])
            discussions.update((row["root"], row["target"]))
    return len(links)


def metrics(rows, parked, confirmed):
    # The native, manually observed and visible views overlap. Count unique discussions.
    seen, links = set(), set()
    for r in rows:
        rec = r["receipt"]
        if r["authorization"] == "confirmed" and rec.get("verified") and rec.get("receipt"):
            seen.update((r["root"], r["target"]))
            links.add(rec["receipt"])
    manual = set()
    for tid, e in parked.items():
        if e["state"] != "manual_verified" or {e["target"], e["discussion"]} & seen:
            continue
        if e.get("reference") and e["reference"] in links:
            continue
        manual.add(tid)
        seen.update((e["target"], e["discussion"]))
        if e.get("reference"):
            links.add(e["reference"])
    return dict(
        system_confirmed=confirmed,
        manual_confirmed=len(manual),
        completed_total=confirmed + len(manual),
        visible_unconfirmed=sorted(
            t for t, e in parked.items() if e["visible"] and t not in manual
        ),
        manual_review=sorted(t for t, e in parked.items() if e["state"] == "manual_required"),
        pending_idle_check=sorted(t for t, e in parked.items() if e["state"] == "pending"),
        receipt_reservations=len(parked),
        receipt_details={
            t: {
                k: e.get(k)
                for k in (
                    "item",
                    "attempt",
                    "discussion",
                    "target",
                    "at",
                    "reference",
                    "state",
                    "visible",
                    "checked",
                    "submission_reason",
                    "check_reason",
                    "receipt_api_issue",
                )
            }
            for t, e in parked.items()
        },
    )


def totals(rows, parked):
    """Report original attempts once. A visible reply can also be awaiting manual review."""
    unique = {}
    for row in rows:
        tid = row["task"]
        if tid and tid in unique and unique[tid] != row:
            raise ValueError("Ambiguous receipt binding")
        if tid:
            unique[tid] = row
    receipts = {k: r["receipt"] for k, r in unique.items()}
    bound = {
        t: e
        for t, e in parked.items()
        if t in receipts
        and receipts[t].get("state") == "unknown"
        and receipts[t].get("attempt")
        and receipts[t]["attempt"] == e.get("attempt")
    }
    result = metrics(unique.values(), bound, verified(unique.values()))
    pending = {t for t, r in receipts.items() if r.get("attempt") and r.get("state") == "unknown"}
    awaiting = {
        t for t, r in receipts.items() if r.get("state") == "paused" and not r.get("attempt")
    }
    return dict(
        system_confirmed=result["system_confirmed"],
        manual_confirmed=result["manual_confirmed"],
        completed_total=result["completed_total"],
        unknown=len(pending) - result["manual_confirmed"],
        paused_unattempted=len(awaiting),
        visible_unconfirmed=len(result["visible_unconfirmed"]),
        manual_required=len(result["manual_review"]),
        waiting_idle=len(result["pending_idle_check"]),
        attempted=len({r["attempt"] for r in receipts.values() if r.get("attempt")}),
    )
