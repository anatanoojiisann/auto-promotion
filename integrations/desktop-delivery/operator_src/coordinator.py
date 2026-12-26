"""Recover bindings and compare current evidence against the approved discussion."""

import json

from delivery_state import ENGINE
from draft_advice import thread_issue
from review_queue import key


def tracked(q):
    rows = q.db.execute("""
        SELECT q.root,q.reader,q.platform,q.url,q.brand,s.v FROM settings s JOIN q ON s.k='staged:'||q.root
        WHERE s.k LIKE 'staged:%'""")
    for root, account, platform, target, brand, raw in rows:
        ref = json.loads(raw)
        tid = ref.get("id")
        auth = q.db.execute(
            "SELECT state FROM authorizations WHERE day=? AND task=?", (q.day, tid)
        ).fetchone()
        receipts = q.db.execute(
            "SELECT * FROM task_receipts WHERE day=? AND task=?", (q.day, tid)
        ).fetchall()
        receipt = dict(receipts[0]) if len(receipts) == 1 else {}
        yield {
            "root": root,
            "account": account,
            "platform": platform,
            "task": tid,
            "target": key(target),
            "brand": brand,
            "legacy": ref.get("engine") != ENGINE or bool(ref.get("starts_at") or ref.get("until")),
            "authorization": auth[0] if auth else None,
            "receipt": receipt,
        }


def check_observation(q, root, proof):
    """Flag drift. Never use matching text as positive evidence of consent."""
    row = q.db.execute("SELECT platform,evidence FROM q WHERE root=?", (root,)).fetchone()
    old = json.loads(row["evidence"] or "{}")
    current = proof["observation"]
    if row["platform"] == "x" and (
        (old.get("x_thread") or {}).get("ids") != (current.get("x_thread") or {}).get("ids")
        or len(old.get("intermediate_reads", [])) != len(current.get("intermediate_reads", []))
    ):
        return "parent_changed"
    for original, fresh in (
        (old, current),
        *zip(old.get("intermediate_reads", []), current.get("intermediate_reads", [])),
        (old.get("parent_read"), proof.get("parent")),
    ):
        if not original and not fresh:
            continue
        if not original or not fresh:
            return "parent_changed"
        if (
            fresh.get("interaction_skip")
            or fresh.get("external_interactions") != 0
            or fresh.get("reply_allowed") is False
            or fresh.get("comments_disabled")
            or fresh.get("interaction_blocked")
            or fresh.get("account_block_reason")
            or fresh.get("brand_review_required")
        ):
            return "restricted"
        if (
            not fresh.get("url")
            or not original.get("url")
            or key(fresh["url"]) != key(original["url"])
        ):
            return "target_changed"
        for k in ("body", "author", "published"):
            x, y = ((d.get("exact_original") or {}).get(k) for d in (original, fresh))
            if k == "published" and row["platform"] == "facebook" and not x and not y:
                # Both native FB snapshots may have minute precision only. Never
                # substitute a relative label or compare different precisions.
                x, y = (
                    (d.get("exact_original") or {}).get("published_minute")
                    for d in (original, fresh)
                )
            if not x or not y or str(x).strip() != str(y).strip():
                return "check_" + k
        if row["platform"] == "x":
            issue = thread_issue(fresh)
            if issue:
                return issue
        if fresh.get("comment_state") != original.get("comment_state"):
            return "discussion_changed"
        if fresh.get("comment_state") == "visible":
            from editorial import discussion

            after, before = discussion(fresh), discussion(original)
            if not before or not after or after != before:
                return "discussion_changed"
    return None
