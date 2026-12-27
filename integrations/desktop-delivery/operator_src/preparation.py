"""Rank reviewed drafts. All platforms use the same account rolling queue."""

import hashlib
import json
import time

import reach_strategy as strategy
from content_order import arrange, mention, phrases
from continuation import isolated, value
from delivery_time import iso, timing
from review_queue import POOL, epoch, key
from slot_inventory import draft_issue, inventory


def capacity(first, stop, n):
    intervals = max(0, n - 1)
    secs = stop - first
    return {
        str(minutes): dict(
            finish=iso(first + intervals * minutes * 60),
            fits=intervals * minutes * 60 < secs,
            capacity=min(n, 1 + int((secs - 1) // (minutes * 60))),
        )
        for minutes in (20, 45, 70)
    }


def prepare(q, *, starts_at=None, until=None, now=None, queue_drafts=False):
    """Rebuild from approved decisions, not from search summaries or the old export."""
    from publisher import proposal

    now = int(time.time() if now is None else now)
    plan = value(q, "plan", {})
    board = value(q, "board", {})
    saved = plan.get("preparation_window", {})
    if saved:
        if (starts_at and starts_at != saved.get("starts_at")) or (
            until and until != saved.get("until")
        ):
            raise ValueError("Time differs from the requested preparation window")
        starts_at, until = saved.get("starts_at"), saved.get("until")
    window = timing(q.day, now, starts_at, until)
    result = dict(
        day=q.day,
        generated=now,
        active=bool(plan.get("active")),
        snapshot_only=True,
        first_eligible=iso(window[0]) if window else None,
        open_until_exclusive=iso(window[1]) if window else None,
        accounts={},
        ordered=[],
        created_tasks=0,
        started=0,
        board_observed=board.get("observed"),
    )
    result["requested_window"] = saved or None
    seen, duplicate_text = set(), set()
    unresolved = {
        row[0]
        for row in q.db.execute(
            "SELECT root FROM task_receipts WHERE day=? AND state='unknown'", (q.day,)
        )
    }
    # Check the target and the whole discussion across days, brands and owners.
    seen.update(x[0] for x in q.db.execute("SELECT DISTINCT root FROM ops_bindings"))
    seen.update(unresolved)
    unresolved_accounts = {
        r[0]
        for r in q.db.execute(
            "SELECT DISTINCT account FROM task_receipts WHERE day=? AND state='unknown'", (q.day,)
        )
    }
    share = plan.get("aurax_share") if plan.get("brand", "both") == "both" else None
    blocked = isolated(q)
    for aid in plan.get("accounts", []):
        platform = next(k for k, group in POOL.items() if aid in group)
        slot = board.get("accounts", {}).get(aid, {})
        counts = {
            k: int(slot.get(k) or 0) for k in ("confirmed", "queued", "unknown", "paused", "draft")
        }
        stock = inventory(q, aid, slot, now)
        missing = stock["missing"]
        buffering = queue_drafts and stock["can_buffer_behind_active"]
        reason = next(
            (
                key
                for key in ("unknown", "paused", "queued")
                if counts[key] and not (key == "queued" and buffering)
            ),
            None,
        )
        if not reason and (
            (stock["pending_start"] and not buffering) or stock["unresolved_handoff"]
        ):
            reason = "unresolved_handoff"
        if not reason and stock["open_drafts"] and (not queue_drafts or stock["unnamed_drafts"]):
            reason = "draft"
        if not plan.get("active"):
            reason = "plan_paused"
        elif aid in blocked:
            reason = "reader_blocked"
        elif aid in unresolved_accounts:
            reason = "unknown"
        elif not window:
            reason = "window_closed"
        elif not missing:
            reason = reason or "covered"
        entries, holds = [], list(stock["held_tasks"])
        result["accounts"][aid] = dict(
            platform=platform,
            counts=counts,
            stock=stock,
            pending_review=q.db.execute(
                "SELECT count(*) FROM q WHERE reader=? AND bound=0 AND state='manual'", (aid,)
            ).fetchone()[0],
            missing=missing,
            blocked=reason,
            ready=entries,
            held=holds,
            estimate=capacity(*window, missing) if window and missing else {},
        )
        if reason:
            continue
        first, stop = window
        for row in q.db.execute(
            """SELECT * FROM q WHERE reader=? AND bound=0 AND state IN ('drafts','qualified')
                                  ORDER BY idx,root""",
            (aid,),
        ):
            if share is None and len(entries) >= missing:
                break
            root = row["root"]
            issue = draft_issue(q, row, now)
            if issue:
                holds.append(dict(root=root, reason=issue))
                continue
            ids = {root, key(row["url"])}
            if (
                ids & seen
                or q.db.execute("SELECT 1 FROM settings WHERE k=?", ("staged:" + root,)).fetchone()
            ):
                holds.append(dict(root=root, reason="existing_binding"))
                continue
            try:
                h = proposal(q, root)
                d = json.loads(row["decision"])
                text = " ".join(h["item"]["text"].casefold().split())
                if not text or text in duplicate_text:
                    raise ValueError("Duplicate or empty draft")
                check_time = first if share is not None else first + len(entries) * 2700
                if strategy.rank(strategy.signals(d), epoch(d["published_at"]), check_time)[
                    "window_issue"
                ]:
                    raise ValueError("Recheck freshness before estimated slot")
            except (ValueError, KeyError, TypeError) as exc:
                holds.append(dict(root=root, reason=str(exc)[:140]))
                continue
            seen.update(ids)
            duplicate_text.add(text)
            entry = dict(
                account=aid,
                root=root,
                project=row["brand"],
                mention=mention(text),
                _phrases=phrases(text),
                _signals=strategy.signals(d),
                _published=epoch(d["published_at"]),
                target=h["item"]["target"],
                action=h["item"]["action"],
                position=len(entries) + 1,
                starts_at=None,
                until=None,
                decision_hash=hashlib.sha256(row["decision"].encode()).hexdigest(),
                recheck_required=True,
                estimate_in_window=check_time < stop,
            )
            entries.append(entry)

    def valid_at(item, position):
        return not strategy.rank(item["_signals"], item["_published"], window[0] + position * 2700)[
            "window_issue"
        ]

    slots = result["accounts"]
    ready, result["ordered"], result["content_mix"] = arrange(
        {a: r["ready"] for a, r in slots.items()},
        {a: r["missing"] for a, r in slots.items()},
        board.get("accounts", {}),
        share=share,
        eligible=valid_at,
    )
    for aid, items in ready.items():
        slots[aid]["ready"] = items
        for item in items:
            item["estimate_in_window"] = window[0] + (item["position"] - 1) * 2700 < window[1]
    result["heads"] = [item for item in result["ordered"] if item["position"] == 1]
    result["ready_count"] = len(result["ordered"])
    return result


async def queue_reviewed(
    q,
    client,
):
    """Stage reviewed rolling drafts up to each account's available slots, without starting them."""
    from continuation import active, put
    from local_channel import call
    from ops_store import current
    from publisher import handle
    from review_queue import read_error
    from round_scope import board_args

    plan = value(q, "plan", {})
    if not plan.get("active"):
        raise ValueError("Expected the selected active rolling plan")
    board = await call(client, "daily_promotion_board", **board_args(q))
    with q.db:
        q.db.execute("BEGIN IMMEDIATE")
        if board.get("day") != q.day or current(q.db) != q.day or not active(q, plan["generation"]):
            raise ValueError("Round changed while refreshing the queue")
        put(
            q,
            "board",
            dict(
                accounts={row["account"]: row for row in board["accounts"]},
                observed=int(time.time()),
            ),
        )
    packet = prepare(q, queue_drafts=True)
    staged, errors = [], []
    blocked = set()
    for item in packet["ordered"]:
        aid = item["account"]
        if aid in blocked:
            continue
        try:
            result = await handle(
                q,
                client,
                "stage",
                root=item["root"],
                decision_hash=item["decision_hash"],
                draft_generation=plan["generation"],
                queue_draft=True,
            )
            staged.append(dict(account=aid, root=item["root"], task=result["task"]))
        except (ValueError, RuntimeError, OSError) as exc:
            reason = read_error(exc)
            # These stage failures occur before a task is created. The remaining
            # reviewed discussions on this account can still be checked.
            if isinstance(exc, ValueError) and str(exc) in (
                "Already bound",
                "MetaTargetNotVerified",
            ):
                errors.append(dict(account=aid, root=item["root"], reason=str(exc)))
                continue
            if reason == "ValueError" and str(exc) in (
                "Account not ready",
                "Account action not enabled",
                "Daily account goal already reserved",
                "Account handoff changed or already reserved",
                "Recheck existing task before preparing another first draft",
                "Check day or unresolved receipts",
            ):
                reason = str(exc)
            errors.append(dict(account=aid, root=item["root"], reason=reason))
            if reason in (
                "LocalReleaseMismatch",
                "ReaderAccountMismatch",
                "UnexpectedExternalInteraction",
            ):
                break
            blocked.add(aid)
    return dict(staged=staged, errors=errors, started=0)
