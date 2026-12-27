"""Detect prior interaction in a visible discussion."""

import json
import re

BRAND = re.compile(
    r"\baura[\s_-]*x(?:ailab)?\b|aurax\.one|com\.insvideo\.app|6779545792",
    re.IGNORECASE,
)


def thread_issue(data):
    """A visible match is a reason to inspect, never an automatic negative assertion."""
    for d in (data, *(data.get("intermediate_reads") or []), data.get("parent_read")):
        if not d:
            continue
        if (
            d.get("comment_state") not in ("empty", "visible")
            or d.get("reason") == "context_replies_unobservable"
        ):
            return "discussion_unverified"
        replies = [
            d.get(k) for k in ("replies", "comments", "visible_replies", "articles", "threads")
        ]
        target = str(
            d.get("context_target")
            or str(d.get("url", "")).rstrip("/").split("/")[-1].split("?")[0]
        )
        replies.extend(c for c in d.get("candidates") or [] if str(c.get("id")) != target)
        if BRAND.search(json.dumps(replies, ensure_ascii=False)):
            return "possible_aurax_in_thread"
    return None
