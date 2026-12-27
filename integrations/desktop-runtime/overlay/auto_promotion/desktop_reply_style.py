"""Local checks for automatic desktop comments and replies."""

import json
import re
import unicodedata

from .routing import route_for

DESKTOP_TRANSPORTS = {"desktop", "edge", "playwright", "tabbit", "browser_use"}
REVIEWABLE = {"not_attempted", "executing"}
PROMOTION_SCRIPT = re.compile(
    r"\b(?:i|we)\s+(?:help\s+(?:to\s+)?promote|"
    r"(?:m|am|re|are)\s+(?:promoting|helping\s+(?:to\s+)?promote))\b"
    r"|(?:我们|我)(?:在|正在|负责|是来|帮忙)(?:做)?推广"
)


def pending_issues(db, task, entries=None):
    """Return reasons by item ID, or position for a batch that is being saved."""
    policy = json.loads(task["policy"])
    if policy.get("execution_method") == "phone" or task["mode"] != "live":
        return {}
    if entries is None:
        entries = (
            (
                row["id"],
                {"account_id": row["account_id"], **json.loads(row["payload"])},
                row["status"],
            )
            for row in db.execute(
                "SELECT id,payload,status,account_id FROM items WHERE task_id=? "
                "AND status IN ('not_attempted','executing','confirmed') ORDER BY position",
                (task["id"],),
            )
        )

    issues, transports, by_text = {}, {}, {}
    for key, payload, status in entries:
        if (
            payload["action"] not in {"comment", "reply"}
            or payload.get("execution_mode") == "manual"
        ):
            continue
        account_id = payload["account_id"]
        if account_id not in transports:
            account = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            transports[account_id] = route_for(dict(account)).transport if account else None
        if transports[account_id] not in DESKTOP_TRANSPORTS:
            continue

        if (
            status == "not_attempted"
            and payload.get("platform") == "facebook"
            and payload["action"] == "comment"
            and policy.get("execution_channel") == "local"
            and not (payload.get("recipient_id") or payload.get("source_author_id") or "").strip()
        ):
            issues[key] = "facebook_post_author_required"
            continue

        text = unicodedata.normalize("NFKC", payload["text"]).casefold()
        normalized = " ".join(re.findall(r"[^\W_]+", text))
        if status in REVIEWABLE and PROMOTION_SCRIPT.search(normalized):
            issues[key] = "desktop_reply_promotional_script"
        # Short acknowledgments are common across otherwise distinct conversations.
        if len(normalized) >= 32:
            target = (payload["target"], payload.get("reply_to"), payload.get("tiktok_comment_id"))
            by_text.setdefault(normalized, []).append((key, status, target))

    for copies in by_text.values():
        if len({target for _, _, target in copies}) > 1:
            for key, status, _ in copies:
                if status in REVIEWABLE:
                    issues.setdefault(key, "desktop_reply_repeated_text")
    return issues
